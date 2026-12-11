"""Check rendered JSON validation responses across the served FastAPI apps."""

import ast
import inspect
import json
import textwrap
from collections import Counter, defaultdict
from contextlib import ExitStack
from pathlib import Path

import pytest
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


# Each source site names the app built below that accounts for it.
APP_SITES = {
    ("_cli_core.py", "cmd_serve", "app.include_router(ingest_router)"): "serve --telemetry",
    (
        "dashboard/app.py",
        "create_dashboard_app",
        'FastAPI(title="TokenPak Dashboard", version="5.0.0")',
    ): "dashboard",
    ("dashboard/app.py", "create_dashboard_app", "app.include_router(router)"): "dashboard",
    (
        "dashboard/app.py",
        "create_combined_app",
        'FastAPI(title="TokenPak API + Dashboard", version="5.3.0")',
    ): "combined dashboard",
    (
        "dashboard/app.py",
        "create_combined_app",
        "app.include_router(ingest_router)",
    ): "combined dashboard",
    (
        "dashboard/app.py",
        "create_combined_app",
        "app.include_router(query_router)",
    ): "combined dashboard",
    ("dashboard/app.py", "create_combined_app", "app.include_router(router)"): "combined dashboard",
    (
        "proxy/intelligence/server.py",
        "create_app",
        'FastAPI(\n        title="TokenPak Intelligence Server",\n        version=_VERSION,\n        description="Compression, budgeting, and license validation API.",\n        docs_url=None if _disable_docs else "/docs",\n        redoc_url=None if _disable_docs else "/redoc",\n    )',
    ): "intelligence",
    (
        "telemetry/api.py",
        "create_app",
        'FastAPI(title="TokenPak Telemetry API", version="0.1.0")',
    ): "telemetry API",
    (
        "telemetry/api.py",
        "create_app",
        'app.include_router(router, prefix="/api/v1/telemetry")',
    ): "telemetry API",
    (
        "telemetry/query/api.py",
        "create_query_app",
        'FastAPI(\n        title="TokenPak Query API",\n        version="5.0.0",\n        description="Phase 5B: Agent usage data query and analysis",\n    )',
    ): "query",
    (
        "telemetry/query/api.py",
        "create_query_app",
        "app.include_router(router, prefix=prefix)",
    ): "query",
    (
        "telemetry/server.py",
        "create_app",
        'FastAPI(title="TokenPak Telemetry", version="1.1.0")',
    ): "telemetry",
    ("telemetry/server.py", "create_app", "app.include_router(dashboard_router)"): "telemetry",
    (
        "vault/ingest/api.py",
        "create_ingest_app",
        'FastAPI(\n        title="TokenPak API",\n        version="5.0.0",\n        description="Phase 5A+5B: Agent usage data ingest and query",\n    )',
    ): "vault ingest",
    (
        "vault/ingest/api.py",
        "create_ingest_app",
        "app.include_router(router, prefix=prefix)",
    ): "vault ingest",
    (
        "vault/ingest/api.py",
        "create_ingest_app",
        "app.include_router(query_router, prefix=prefix)",
    ): "vault ingest",
}


class _AppCalls(ast.NodeVisitor):
    def __init__(self, source):
        self.source = source
        self.scope = []
        self.calls = defaultdict(list)

    def _report(self, node):
        self.calls[(".".join(self.scope), ast.get_source_segment(self.source, node))].append(
            node.lineno
        )

    def _visit_scope(self, node):
        self.scope.append(node.name)
        for field, value in ast.iter_fields(node):
            if field == "returns":
                continue
            for part in value if isinstance(value, list) else [value]:
                if isinstance(part, ast.AST):
                    self.visit(part)
        self.scope.pop()

    visit_FunctionDef = _visit_scope
    visit_AsyncFunctionDef = _visit_scope
    visit_ClassDef = _visit_scope

    def visit_arg(self, node):
        pass

    def visit_AnnAssign(self, node):
        self.visit(node.target)
        if node.value is not None:
            self.visit(node.value)

    @staticmethod
    def _reference(node):
        return (
            isinstance(node, ast.Name)
            and node.id == "FastAPI"
            or isinstance(node, ast.Attribute)
            and node.attr in {"FastAPI", "include_router"}
            or isinstance(node, ast.Constant)
            and node.value in ("FastAPI", "include_router")
        )

    def visit_Call(self, node):
        if self._reference(node.func):
            self._report(node)
            # The callee is accounted for by this call; inspect its children too.
            self.generic_visit(node.func)
        else:
            self.visit(node.func)
        for arg in [*node.args, *node.keywords]:
            self.visit(arg)

    def visit_Name(self, node):
        if self._reference(node):
            self._report(node)

    def visit_Attribute(self, node):
        if self._reference(node):
            self._report(node)
        self.generic_visit(node)

    visit_Constant = visit_Name

    def visit_Import(self, node):
        if any(item.name == "fastapi.applications" for item in node.names):
            self._report(node)

    def visit_ImportFrom(self, node):
        if node.level == 0 and (
            node.module in {"fastapi", "fastapi.applications"}
            and any(item.name == "FastAPI" and item.asname is not None for item in node.names)
            or node.module == "fastapi"
            and any(item.name == "applications" for item in node.names)
        ):
            self._report(node)


def _check_app_calls(app_names, package=PACKAGE, inventory=APP_SITES):
    # Computed names (string joining, eval, exec or importlib) are out of reach.
    failures = []
    remaining = dict(inventory)
    for path in sorted(package.rglob("*.py")):
        relative = path.relative_to(package)
        if relative.parts[0] == "tests":
            continue
        source = path.read_text(encoding="utf-8-sig")
        visitor = _AppCalls(source)
        visitor.visit(ast.parse(source, filename=str(path)))
        for (scope, segment), lines in visitor.calls.items():
            key = (relative.as_posix(), scope, segment)
            owner = remaining.pop(key, None)
            if owner not in app_names or len(lines) != 1:
                locations = ", ".join(f"tokenpak/{relative.as_posix()}:{line}" for line in lines)
                failures.append(
                    f"{locations}: unaccounted app or router site in {scope or '<module>'}: "
                    f"{segment} (inventory app: {owner!r})"
                )
    for path, scope, segment in sorted(remaining):
        failures.append(f"tokenpak/{path}: stale site in {scope or '<module>'}: {segment}")
    assert not failures, "\n".join(failures)


def _check_discovery_examples(tmp_path):
    sources = (
        "from fastapi import FastAPI\napp = FastAPI()",
        "from fastapi.applications import FastAPI\napp = FastAPI()",
        "import fastapi\napp = fastapi.FastAPI()",
        "import fastapi.applications",
        "import fastapi.applications as fa",
        "from fastapi import applications",
        "from fastapi import applications as fa",
        "import fastapi as fa\napp = fa.FastAPI()",
        "from fastapi import FastAPI as App",
        "from fastapi.applications import FastAPI as App",
        "app = fastapi.applications.FastAPI()",
        "try:\n    from fastapi import FastAPI as App\nexcept ImportError:\n    App = None",
        "App, _ = FastAPI, None",
        "[App, _] = [FastAPI, None]",
        "include, _ = app.include_router, None",
        "[include, _] = [app.include_router, None]",
        "(App := FastAPI)",
        "(include := app.include_router)",
        'getattr(app, "include_router")',
        'getattr(module, "FastAPI")',
        'operator.methodcaller("include_router", router)',
        "for App in [FastAPI]:\n    App()",
        "for include in [app.include_router]:\n    include(router)",
        "self.include = app.include_router",
        "self.factory = FastAPI",
        "App = FastAPI if fast else None",
        "functools.partial(FastAPI, title='extra')",
        "functools.partial(app.include_router, router)",
        "def f(factory=FastAPI):\n    return factory()",
        "def f(*, include=app.include_router):\n    include(router)",
        "try:\n    App = FastAPI\nexcept ImportError:\n    App = None",
        "from fastapi import FastAPI\nif False:\n    FastAPI = None\nFastAPI()",
        "class C:\n    App = FastAPI\n    def make(self):\n        return self.App()",
        "class App(FastAPI):\n    pass",
        "def f():\n    return FastAPI",
        "def f():\n    yield app.include_router",
        "factories = {'app': FastAPI}",
        "app.include_router(router)",
        'marker = "FastAPI"',
        'marker = "include_router"',
        "factory: object = FastAPI",
    )
    for source in sources:
        visitor = _AppCalls(source)
        visitor.visit(ast.parse(source))
        assert visitor.calls, f"unreported app or router reference: {source}"
    for source in (
        "FastAPIConfig(); include_routers(); my_include_router_helper()",
        "# FastAPI() and app.include_router(router)",
        '"""FastAPI( and include_router("""',
        "app: FastAPI",
        'app: "FastAPI"',
        'def f(app: FastAPI, other: "include_router") -> FastAPI:\n    pass',
        "from fastapi import FastAPI",
        "from fastapi.applications import FastAPI",
    ):
        visitor = _AppCalls(source)
        visitor.visit(ast.parse(source))
        assert not visitor.calls, f"unexpected app or router reference: {source}"

    package = tmp_path / "source"
    package.mkdir()
    path = package / "app.py"
    source = 'class C:\n    def make(self):\n        return FastAPI(title="test")\n'
    inventory = {("app.py", "C.make", 'FastAPI(title="test")'): "example"}
    path.write_text(source, encoding="utf-8")
    _check_app_calls({"example"}, package, inventory)
    path.write_text("\n\n" + source, encoding="utf-8")
    _check_app_calls({"example"}, package, inventory)
    with pytest.raises(AssertionError, match="app.py:5"):
        _check_app_calls(set(), package, inventory)
    with pytest.raises(AssertionError, match="app.py:5"):
        _check_app_calls({"example"}, package, {})
    for changed, message in (
        (source.replace('title="test"', 'title="new"'), "unaccounted"),
        (source.replace("make", "other"), "unaccounted"),
        (source + source, "unaccounted"),
        ("pass\n", "stale"),
    ):
        path.write_text(changed, encoding="utf-8")
        with pytest.raises(AssertionError, match=message):
            _check_app_calls({"example"}, package, inventory)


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
    _check_discovery_examples(tmp_path)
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
        "telemetry API": create_telemetry_api,
        "telemetry": create_telemetry,
        "dashboard": create_dashboard_app,
        "combined dashboard": create_combined_app,
        "query": query.create_query_app,
        "vault ingest": vault.create_ingest_app,
        "intelligence": create_intelligence,
    }
    _check_app_calls({*factories, "serve --telemetry"})

    failures = []
    counts = Counter()
    manual_routes = set()
    with ExitStack() as stack:
        apps = {name: factory() for name, factory in factories.items()}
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
