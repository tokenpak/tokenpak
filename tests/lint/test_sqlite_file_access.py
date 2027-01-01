# SPDX-License-Identifier: Apache-2.0
"""The proxy reads a database through SQLite only, never as a plain file.

On POSIX, closing any descriptor of a file drops all locks of the process on it. SQLite
loses its locks without an error, another program deletes the ``-wal`` file, and the proxy
writes its rows into a deleted file. See the note in ``tokenpak/_paths.py``.

Each function here that opens, copies or creates a file by its name is on a list, with the
number of its calls. For a new one: if the file can be a database, use the functions of
``tokenpak/_paths.py``. If it cannot, add it to ``_OTHER_FILES``.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

import tokenpak

ROOT = Path(tokenpak.__file__).resolve().parent
CHECKED = (
    "proxy",
    "_paths.py",
    "core/_guard_path.py",
    "core/_guard_schema.py",
    "core/runtime/_cleanup_plan.py",
    "security/retention_policy.py",
)
_METHODS = {"open", "read_bytes", "read_text", "write_bytes", "write_text", "touch"}
_METHODS |= {"FileIO", "truncate"}
_MODULES = {"builtins", "io", "os", "shutil"}
_SHUTIL = {"copy", "copy2", "copyfile", "copytree", "move"}

#: These can open a database, its ``-wal`` or its ``-journal`` as a file.
_DATABASES = {
    # Creates the file under another name, and only without hard links under its own.
    "_paths.py:_create_private_file": 2,
    # Windows only, where the locks belong to the handle.
    "_paths.py:_copy_database_file": 1,
    "_paths.py:_is_rollback_mode_header": 1,
    # SQLite has no locks on the journal and on the -wal file.
    "_paths.py:_is_cold_persist_journal": 1,
    "_paths.py:_staged_sqlite_readonly": 2,  # The -wal file, and the private copy of it.
    # Private copies in a temporary folder.
    "_paths.py:_wipe_staged_dir_files": 1,
    # Creates a new ledger. No one can use it before its name is given to the caller.
    "proxy/_operation_ledger.py:_transaction": 1,
    # Only `tokenpak cleanup`, one thread, which has no connection open at that time.
    "core/runtime/_cleanup_plan.py:_pages": 1,
}
#: These open files that are never a database.
_OTHER_FILES = {
    "_paths.py:_holds_configuration": 1,
    "_paths.py:read_migration_receipt": 1,
    "core/runtime/_cleanup_plan.py:remove_folder": 2,
    "core/runtime/_cleanup_plan.py:running_programs": 1,
    "proxy/_dashboard_summary.py:_failed_since": 1,
    "proxy/_handoff_check.py:saved_bytes": 1,
    "proxy/_handoff_check.py:write_private_text": 1,
    "proxy/_handoff_transfer.py:_read_delivery_status_strict": 1,
    "proxy/_recovery_upgrade.py:_record": 1,
    "proxy/app_endpoints.py:_handle_pak_promote_forward": 1,
    "proxy/app_endpoints.py:_handle_vault_block": 1,
    "proxy/app_endpoints.py:_record_handoff": 3,
    "proxy/app_endpoints.py:_vault_info_lightweight": 1,
    "proxy/capture_intake.py:forward_to_daemon": 1,
    "proxy/config.py:_load_tokenpak_upstream_overrides": 1,
    "proxy/example_selector.py:_load_config": 1,
    "proxy/example_selector.py:select": 1,
    "proxy/failover.py:write_default_config": 1,
    "proxy/intelligence/deep_health.py:check_memory": 1,
    "proxy/memory_guard.py:_read_proc_kib": 1,
    "proxy/proxy_watchdog.py:_load": 1,
    "proxy/proxy_watchdog.py:_save": 1,
    "proxy/proxy_watchdog.py:check_auth_profiles": 2,
    "proxy/token_cache.py:_copy_on_disk": 1,
    "proxy/routes.py:_serve_dashboard": 1,
    "proxy/routes.py:_serve_openapi_yaml": 1,
    "proxy/server.py:_limit_exit_time": 1,  # The null device.
    "proxy/server.py:_load_codex_credentials": 1,
    "proxy/server.py:_stop_in_background": 1,
    "proxy/server.py:_write_proxy_pid_file": 1,
    "proxy/shadow_reader.py:<module>": 1,
    "proxy/shadow_reader.py:_write_observations": 1,
    "proxy/tokenpak_guard/pending.py:_is_request_of_hash": 1,
    "proxy/upstream_retry.py:_is_windows_recovery_record": 1,
    "proxy/vault_bridge.py:_load": 1,
    "proxy/vault_bridge.py:_read_pinned_prefix": 1,
    "proxy/vault_bridge.py:_scan_content_file": 1,
}


def _calls(path: Path) -> Counter[str]:
    found: Counter[str] = Counter()
    name = path.relative_to(ROOT).as_posix()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"open": "open", **{function: function for function in _SHUTIL}}
    modules = {"shutil": "shutil"}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _MODULES:
            names.update({alias.asname or alias.name: alias.name for alias in node.names})
        elif isinstance(node, ast.Import):
            modules.update({alias.asname or alias.name: alias.name for alias in node.names})
        elif isinstance(node, ast.Assign) and isinstance(node.value, (ast.Name, ast.Attribute)):
            value = node.value
            function = value.id if isinstance(value, ast.Name) else value.attr
            if function in _METHODS | _SHUTIL:
                names.update({to.id: function for to in node.targets if isinstance(to, ast.Name)})

    def visit(node: ast.AST, function: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if isinstance(node, ast.Call):
            called = node.func
            if isinstance(called, ast.Name):
                hit = names.get(called.id) in _METHODS | _SHUTIL
            elif isinstance(called, ast.Attribute):
                owner = called.value.id if isinstance(called.value, ast.Name) else ""
                hit = called.attr in (_SHUTIL if modules.get(owner) == "shutil" else _METHODS)
            else:
                hit = False
            if hit:
                found[f"{name}:{function}"] += 1
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, "<module>")
    return found


def test_no_new_code_opens_a_database_as_a_plain_file():
    found: Counter[str] = Counter()
    for place in CHECKED:
        path = ROOT / place
        for file in sorted(path.rglob("*.py")) if path.is_dir() else [path]:
            found += _calls(file)
    assert dict(found) == {**_DATABASES, **_OTHER_FILES}, __doc__


def test_the_check_sees_each_way_to_open_a_file(tmp_path, monkeypatch):
    monkeypatch.setattr(f"{__name__}.ROOT", tmp_path)
    code = tmp_path / "x.py"
    code.write_text(
        "def f(db):\n"
        "    open(db); os.open(db, 0); io.open(db); db.open('rb'); Path(db).read_bytes()\n"
        "    shutil.copyfile(db, 'x'); copyfile(db, 'x'); db.touch(); {}.copy()\n"
        "import shutil as s\n"
        "from io import open as a, FileIO as b\n"
        "from shutil import copy2 as c\n"
        "def g(db):\n"
        "    a(db); b(db); c(db, 'x'); s.move(db, 'x'); io.FileIO(db); os.truncate(db, 0)\n"
        "from builtins import open as d\n"
        "def h(db):\n"
        "    e = open; f = os.open\n"
        "    d(db); e(db); f(db, 0)\n",
        encoding="utf-8",
    )
    assert _calls(code) == {"x.py:f": 8, "x.py:g": 6, "x.py:h": 3}
