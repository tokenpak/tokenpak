"""Check rendered JSON validation responses across the served FastAPI apps."""

import ast
import inspect
import json
import textwrap
from collections import ChainMap, Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path

from fastapi import Request
from fastapi import routing as fastapi_routing
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from tests.json_strict import loads_strict

PACKAGE = Path(__file__).resolve().parents[2] / "tokenpak"
SURROGATE = "\ud800"
NAN = float("nan")
MANUAL_BODIES = {
    ("PUT", "/v1/settings/alerts"): (
        rb'{"channels":{"email":{"address":"\ud800"}}}',
        rb'{"cost_spike":"\ud800"}',
        b'{"cost_spike":NaN}',
        b'{"cost_spike":{"threshold_abs":NaN}}',
    ),
}
# This stub stores nothing and cannot echo the input.
IGNORES_BODY = {("POST", "/dashboard/settings/save")}


class _AppCalls(ast.NodeVisitor):
    def __init__(self):
        self.scope = []
        self.calls = defaultdict(list)
        self.bindings = ChainMap()

    def _visit_scope(self, node, names=()):
        for field, value in ast.iter_fields(node):
            if field == "body":
                continue
            for part in value if isinstance(value, list) else [value]:
                if isinstance(part, ast.AST):
                    self.visit(part)
        self.scope.append(node.name)
        self.bindings = self.bindings.new_child(dict.fromkeys(names))
        for statement in node.body:
            self.visit(statement)
        self.bindings = self.bindings.parents
        self.scope.pop()
        self.bindings[node.name] = None

    def visit_FunctionDef(self, node):
        args = node.args
        parameters = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        self._visit_scope(node, (arg.arg for arg in parameters if arg is not None))

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        self._visit_scope(node)

    def visit_Import(self, node):
        for imported in node.names:
            name = imported.asname or imported.name.split(".")[0]
            self.bindings[name] = "fastapi" if imported.name == "fastapi" else None

    def visit_ImportFrom(self, node):
        for imported in node.names:
            is_constructor = (
                node.level == 0 and node.module == "fastapi" and imported.name == "FastAPI"
            )
            self.bindings[imported.asname or imported.name] = "FastAPI" if is_constructor else None

    def _resolve(self, value):
        if isinstance(value, ast.Name):
            return self.bindings.get(value.id)
        if isinstance(value, ast.Attribute):
            if value.attr == "FastAPI" and self._resolve(value.value) == "fastapi":
                return "FastAPI"
            if value.attr == "include_router":
                return value
        return None

    def visit_Assign(self, node):
        self.generic_visit(node)
        value = self._resolve(node.value)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.bindings[target.id] = value

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if node.value is not None and isinstance(node.target, ast.Name):
            self.bindings[node.target.id] = self._resolve(node.value)

    def visit_Call(self, node):
        callee = self._resolve(node.func)
        if callee == "FastAPI":
            self.calls[(".".join(self.scope), "FastAPI")].append(node.lineno)
        elif isinstance(callee, ast.Attribute):
            call = ast.Call(func=callee, args=node.args, keywords=node.keywords)
            self.calls[(".".join(self.scope), ast.unparse(call))].append(node.lineno)
        self.generic_visit(node)


def _check_app_calls(expected):
    failures = []
    for path in sorted(PACKAGE.rglob("*.py")):
        relative = path.relative_to(PACKAGE)
        if relative.parts[0] == "tests":
            continue
        visitor = _AppCalls()
        visitor.visit(ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path)))
        for (scope, call), lines in visitor.calls.items():
            key = (relative.as_posix(), scope, call)
            if len(lines) > expected.pop(key, 0):
                locations = ", ".join(f"tokenpak/{relative.as_posix()}:{line}" for line in lines)
                failures.append(f"{locations}: unaccounted app or router call in {scope}: {call}")
    for path, scope, call in sorted(expected):
        failures.append(f"tokenpak/{path}: expected {call} in {scope}")
    assert not failures, "\n".join(failures)


def _schemas(schema, definitions):
    """Yield concrete alternatives for a body schema or one of its fields."""
    if "$ref" in schema:
        yield definitions[schema["$ref"].rsplit("/", 1)[-1]]
    elif "anyOf" in schema:
        for choice in schema["anyOf"]:
            yield from _schemas(choice, definitions)
    else:
        yield schema


def _required_fields(shape, definitions, skip=None):
    properties = shape.get("properties", {})
    return {
        key: _example(properties[key], definitions)
        for key in shape.get("required", ())
        if key != skip
    }


def _example(schema, definitions):
    shape = next(iter(_schemas(schema, definitions)))
    kind = shape.get("type")
    if "const" in shape:
        return shape["const"]
    if "enum" in shape:
        return shape["enum"][0]
    if "default" in shape:
        return shape["default"]
    if kind == "object":
        return _required_fields(shape, definitions)
    if kind == "array":
        return [_example(shape["items"], definitions) for _ in range(shape.get("minItems", 0))]
    if kind == "string":
        return "2026-01-01".ljust(shape.get("minLength", 1), "x")[: shape.get("maxLength")]
    if kind in ("integer", "number"):
        return shape.get("minimum", shape.get("exclusiveMinimum", 0) + 1)
    if kind == "boolean":
        return False
    return None


def _invalid_value(schema, definitions, types, replacement, ancestors=()):
    for shape in _schemas(schema, definitions):
        if any(shape is parent for parent in ancestors):
            continue
        parents = (*ancestors, shape)
        if shape.get("type") in types:
            yield replacement
        for key, field in shape.get("properties", {}).items():
            for value in _invalid_value(field, definitions, types, replacement, parents):
                yield {**_required_fields(shape, definitions, skip=key), key: value}
        if isinstance(shape.get("items"), dict):
            for value in _invalid_value(shape["items"], definitions, types, replacement, parents):
                yield [value] + [
                    _example(shape["items"], definitions)
                    for _ in range(shape.get("minItems", 1) - 1)
                ]


def _declared_bodies(field):
    schema = TypeAdapter(field.field_info.annotation).json_schema()
    definitions = schema.get("$defs", {})
    for replacement, types in ((SURROGATE, {"string"}), (NAN, {"integer", "number"})):
        body = next(_invalid_value(schema, definitions, types, replacement), replacement)
        yield replacement, json.dumps(body).encode("ascii")


def _reads_body(route):
    source = ast.parse(textwrap.dedent(inspect.getsource(route.endpoint)))
    dependant = getattr(route, "dependant", None)
    if dependant is None:
        signature = inspect.signature(route.endpoint, eval_str=True)
        names = {
            name for name, param in signature.parameters.items() if param.annotation is Request
        }
    else:
        names = {dependant.request_param_name}
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"json", "body"}
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in names
        for node in ast.walk(source)
    )


def _probe_app(name, app, failures, counts, manual_routes):
    # Newer FastAPI releases expose effective paths for lazily included routers.
    route_contexts = getattr(fastapi_routing, "iter_route_contexts", iter)
    headers = {"Content-Type": "application/json"}
    if name == "intelligence":
        headers["X-TokenPak-Key"] = "local-validation"
    with TestClient(app, raise_server_exceptions=False, headers=headers) as client:
        for route in route_contexts(app.routes):
            methods = getattr(route, "methods", None)
            if not methods:
                continue
            label = f"{name} {','.join(sorted(methods))} {route.path}"
            try:
                manual = _reads_body(route)
                field = getattr(route, "body_field", None)
                media = getattr(field.field_info, "media_type", "") if field else ""
                declared = media == "application/json" or media.endswith("+json")
                if declared:
                    bodies = tuple(_declared_bodies(field))
            except (OSError, TypeError, ValueError, SyntaxError, KeyError, RecursionError) as exc:
                failures.append(f"{label}: cannot inspect request body: {exc}")
                continue
            if not (declared or manual):
                continue

            for method in sorted(methods):
                key = method, route.path
                if manual:
                    manual_routes.add(key)
                stub = manual and not declared and key in IGNORES_BODY
                if declared:
                    counts["declared"] += 1
                else:
                    counts["stub" if stub else "manual"] += 1
                    bodies = ((SURROGATE, rb'"\ud800"'), (NAN, b"NaN")) + tuple(
                        (None, body) for body in MANUAL_BODIES.get(key, ())
                    )

                path = route.path_format
                for param, convertor in getattr(route, "param_convertors", {}).items():
                    value = (
                        "00000000-0000-0000-0000-000000000001"
                        if convertor.__class__.__name__ == "UUIDConvertor"
                        else "1"
                    )
                    path = path.replace(f"{{{param}}}", value)
                label = f"{name} {method} {route.path}"
                for replacement, body in bodies:
                    try:
                        response = client.request(method, path, content=body)
                    except (TypeError, ValueError) as exc:
                        failures.append(f"{label} {body!r}: request raised {exc!r}")
                        continue
                    try:
                        media_type = response.headers.get("content-type", "").split(";", 1)[0]
                        if media_type != "application/json" and not media_type.endswith("+json"):
                            raise ValueError(f"content type {media_type!r}")
                        loads_strict(response.content)
                    except (AssertionError, TypeError, ValueError) as exc:
                        failures.append(
                            f"{label} {body!r}: HTTP {response.status_code}, invalid JSON: {exc}"
                        )
                        continue

                    # Date parsing returns a JSON 400 for the surrogate on all query mounts.
                    expected = (
                        400
                        if key == ("POST", "/query/export") and replacement == SURROGATE
                        else 422
                    )
                    accepted = (
                        response.status_code < 500 if stub else response.status_code == expected
                    )
                    if not accepted:
                        failures.append(f"{label} {body!r}: HTTP {response.status_code}")


def test_served_apps_render_json_validation_errors(tmp_path, monkeypatch, record_property):
    entries = tmp_path / "entries"
    for variable, path in {
        "TOKENPAK_HOME": tmp_path,
        "TOKENPAK_ENTRIES_DIR": entries,
        "TOKENPAK_VAULT_INDEX": tmp_path / "index.json",
        "TOKENPAK_VAULT_INDEX_PATH": tmp_path / "index.json",
        "TOKENPAK_COMPANION_JOURNAL_DIR": tmp_path / "journal",
    }.items():
        monkeypatch.setenv(variable, str(path))
    monkeypatch.delenv("TOKENPAK_COMPANION_MEMORY_DIRS", raising=False)
    monkeypatch.setenv("TOKENPAK_ALLOWED_KEYS", "local-validation:free")
    monkeypatch.setenv("TOKENPAK_DISABLE_DOCS", "0")

    from tokenpak.dashboard.app import create_combined_app, create_dashboard_app
    from tokenpak.proxy.intelligence.server import create_app as create_intelligence
    from tokenpak.telemetry.api import create_app as create_telemetry_api
    from tokenpak.telemetry.query import api as query
    from tokenpak.telemetry.server import create_app as create_telemetry
    from tokenpak.vault.ingest import api as vault

    # These paths can be captured during collection by other tests.
    monkeypatch.setattr(vault, "VAULT_ENTRIES_DIR", entries)
    monkeypatch.setattr(query._store, "entries_dir", entries)

    factories = {
        "telemetry API": (
            create_telemetry_api,
            ('app.include_router(router, prefix="/api/v1/telemetry")',),
        ),
        "telemetry": (create_telemetry, ("app.include_router(dashboard_router)",)),
        "dashboard": (create_dashboard_app, ("app.include_router(router)",)),
        "combined dashboard": (
            create_combined_app,
            (
                "app.include_router(ingest_router)",
                "app.include_router(query_router)",
                "app.include_router(router)",
            ),
        ),
        "query": (query.create_query_app, ("app.include_router(router, prefix=prefix)",)),
        "vault ingest": (
            vault.create_ingest_app,
            (
                "app.include_router(router, prefix=prefix)",
                "app.include_router(query_router, prefix=prefix)",
            ),
        ),
        "intelligence": (create_intelligence, ()),
    }
    expected = Counter({("_cli_core.py", "cmd_serve", "app.include_router(ingest_router)"): 1})
    for factory, includes in factories.values():
        path = Path(inspect.getsourcefile(factory)).relative_to(PACKAGE).as_posix()
        for call in ("FastAPI", *includes):
            normalized = call if call == "FastAPI" else ast.unparse(ast.parse(call, mode="eval"))
            expected[(path, factory.__name__, normalized)] += 1
    _check_app_calls(expected)

    failures = []
    counts = Counter()
    manual_routes = set()
    with ExitStack() as stack:
        apps = {name: factory() for name, (factory, _) in factories.items()}
        stack.callback(apps["telemetry"].state.storage.close)
        # Mirror the telemetry branch of the CLI, which includes the vault router.
        serve_app = create_telemetry()
        stack.callback(serve_app.state.storage.close)
        serve_app.include_router(vault.router)
        apps["serve --telemetry"] = serve_app
        for name, app in apps.items():
            _probe_app(name, app, failures, counts, manual_routes)

    for method, path in sorted((MANUAL_BODIES.keys() | IGNORES_BODY) - manual_routes):
        failures.append(f"{method} {path}: manual body table entry has no matching route")
    record_property("app_configurations", len(apps))
    for kind, count in sorted(counts.items()):
        record_property(f"{kind}_route_pairs", count)
    assert not failures, "\n".join(failures)
