# SPDX-License-Identifier: Apache-2.0
"""`tokenpak cleanup --policy` names each file and folder that the code puts into the home.

If this test fails for a new name, give it a line in ``managed_stores``: what it holds, for
how long, and how to remove it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, suppress
from importlib.util import find_spec
from pathlib import Path

import pytest

from tokenpak import _paths
from tokenpak.security import retention_policy

ROOT = Path(_paths.__file__).parent
GUIDE = Path(__file__).parents[2] / "docs" / "guides" / "enterprise" / "compliance-mapping.md"

_FOLDER = (
    r"(?<!Path\.)\b(?:write_home|canonical_home|home|_home|companion_write_dir|_companion_dir)\(\)"
)
# ``write_home() / "name"``, ``home().joinpath("name"`` and ``write_under("name"``.
_PUT_THERE = re.compile(
    rf"(?:{_FOLDER}\s*(?:/|\.joinpath\()\s*|\b(?:write_under|under|resolve_existing)\(\s*)"
    r"""f?["']([^"'/\\{]+)["']"""
)

NO_STORE = {
    "compaion",  # Two examples in docstrings.
    "file",
}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for name in [name for name in os.environ if name.startswith("TOKENPAK_")]:
        monkeypatch.delenv(name)  # Another test file sets some for the whole run.
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def names_in(source: str) -> set[str]:
    return set(_PUT_THERE.findall(source))


def shown_policy() -> str:
    policy = retention_policy.build_retention_redaction_policy()
    # The location starts with the temporary home, whose path could contain a name.
    shown = retention_policy.format_retention_redaction_policy(policy)
    return shown.replace(str(_paths.write_home()), "<home>")


def is_named(name: str, shown: str) -> bool:
    # A folder with a common word as its name is written with its slash.
    end = r"(?![\w-])" if re.search("[._]", name) else "/"
    return re.search(rf"(?<![\w./-])(?:companion/)?{re.escape(name)}{end}", shown) is not None


def test_the_policy_names_each_entry_of_the_home() -> None:
    found = set(_paths.product_state_names())
    for file in ROOT.rglob("*.py"):
        if "tests" not in file.relative_to(ROOT).parts:
            found |= names_in(file.read_text(encoding="utf-8"))
    # The scan works: these come from different spellings.
    assert {"credentials.toml", "execution_ledger.db", "prove", "recall.db"} <= found
    shown = shown_policy()
    assert sorted(name for name in found - NO_STORE if not is_named(name, shown)) == []


def test_a_new_store_without_a_line_is_found() -> None:
    source = 'DB = _paths.write_home() / "new_store.db"\nLOG = _paths.write_under("newlog", "a")'
    assert names_in(source) == {"new_store.db", "newlog"}
    assert not any(is_named(name, shown_policy()) for name in names_in(source))


def test_the_policy_gives_the_real_places(home, tmp_path, monkeypatch) -> None:
    """The place of each store with text is the one that its writer uses."""
    from tokenpak.companion import _titles
    from tokenpak.proxy import execution_ledger, reroute

    def places() -> dict[str, Path]:
        return {store.store_id: Path(store.location) for store in retention_policy.managed_stores()}

    companion = _paths.companion_write_dir()
    expected = {
        "handoffs": home / "paks" / "handoffs" / "checked",
        "agent_handoffs": home / "handoffs",
        "handoff_notes": companion / "run" / "handoff",
        "session_titles": companion / "titles",
        "prove_logs": home / "prove" / "logs",
        "test_logs": home / "test" / "logs",
        "dispatch_runs": home / "dispatch" / "runs.db",
        "start_log": home / "proxy-startup.log",
        "execution_ledger": home / "execution_ledger.db",
    }
    assert {name: places()[name] for name in expected} == expected
    assert reroute.load_reroute_config().resolved_handoff_dir() == expected["handoffs"]
    assert _titles.title_state_path(companion, "a").parent == expected["session_titles"]
    if find_spec("pydantic"):  # the dispatch extra
        from tokenpak.orchestration.dispatch.ledger import db as dispatch_db

        assert home.joinpath(*dispatch_db._LEDGER_DB_PARTS) == expected["dispatch_runs"]
    assert execution_ledger._db_path() == expected["execution_ledger"]

    # A setting moves the store and the line.
    monkeypatch.setenv("TOKENPAK_REROUTE_HANDOFF_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(tmp_path / "ledger.db"))
    assert reroute.load_reroute_config().resolved_handoff_dir() == places()["handoffs"]
    assert execution_ledger._db_path() == places()["execution_ledger"]
    monkeypatch.delenv("TOKENPAK_REROUTE_HANDOFF_DIR")
    (home / "config.yaml").write_text(f"reroute:\n  handoff_dir: '{tmp_path / 'saved'}'\n")
    assert reroute.load_reroute_config().resolved_handoff_dir() == places()["handoffs"]
    assert places()["handoffs"] == tmp_path / "saved" / "checked"


@pytest.mark.parametrize("command", ["prove", "test"])
def test_the_logs_of_each_command_are_found(tmp_path: Path, monkeypatch, command) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    (tmp_path / command / "logs").mkdir(parents=True)
    stores = {store.store_id: store.exists for store in retention_policy.managed_stores()}
    assert {name for name in ("prove_logs", "test_logs") if stores[name]} == {f"{command}_logs"}


def test_the_limits_of_a_note_are_the_real_ones(tmp_path: Path, monkeypatch) -> None:
    from tokenpak.proxy import app_endpoints

    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "companion"))
    lines = {"HANDOFF_MARKER": "next step " * 600, "SECRET_DECISION": "keep it " * 700}
    content = "word " * 1200 + "".join(f"\n{name}: {text}" for name, text in lines.items())
    app_endpoints._record_handoff("one", content)
    handoff = tmp_path / "companion" / "run" / "handoff"
    capsule = (tmp_path / "companion" / "capsules" / "one.md").read_text("utf-8")
    files = [*((handoff / name).read_text("utf-8") for name in ("current.json", "events.jsonl"))]
    [store] = [s for s in retention_policy.managed_stores() if s.store_id == "handoff_notes"]
    for limit, texts in ((2000, files), (4000, [capsule])):
        assert all(content[:limit] in text for text in texts)
        assert not any(content[: limit + 1] in text for text in texts)
        assert f"up to {limit:,} characters" in store.purpose
    for name, text in lines.items():
        assert all(text.strip() in stored for stored in [*files, capsule])
        assert name in store.purpose and name in GUIDE.read_text("utf-8")


def test_the_policy_gives_the_real_periods() -> None:
    from tokenpak.proxy import execution_ledger
    from tokenpak.proxy.tokenpak_guard import orchestrator

    stores = {store.store_id: store for store in retention_policy.managed_stores()}
    seconds = int(orchestrator._EXPIRE_SWEEP_INTERVAL_SEC)
    assert f"at most every {seconds} seconds" in stores["tokenpak_guard_db"].retention
    days = int(execution_ledger._DEFAULT_RETENTION_SECONDS / 86400)
    assert f"more than {days} days ago" in stores["execution_ledger"].retention


@pytest.fixture(scope="module")
def written(tmp_path_factory):
    """The home after ``_policy_flows.py``: each function that stores something ran in it."""
    root = tmp_path_factory.mktemp("flows")
    home, script = root / "home", Path(__file__).with_name("_policy_flows.py")
    env = {name: value for name, value in os.environ.items() if not name.startswith("TOKENPAK_")}
    env |= {"PYTHONPATH": str(ROOT.parent), "PYTHONIOENCODING": "utf-8", "SOME_KEY": "test"}
    env |= {"TOKENPAK_HOME": str(home), "TOKENPAK_CREDS_ROUTER_ENABLED": "0"}
    (root / "user").mkdir()
    env |= dict.fromkeys(("HOME", "USERPROFILE"), str(root / "user"))
    command = [sys.executable, str(script), str(home)]
    done = subprocess.run(command, env=env, cwd=root, capture_output=True, timeout=300)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")[-2000:]
    return home


def entry_of(file: Path, home: Path):
    """The entry of the policy for *file*: of the file, of the nearest folder, or of the name."""
    stores = [store for store in retention_policy.managed_stores() if store.location]
    places = {Path(store.location): store for store in stores if Path(store.location) != home}
    for place in (file, *file.parents):
        if place == home:
            break
        if place in places:
            inside = file.relative_to(place).parts
            # A folder in the folder needs its name in the text, and so does each file in
            # ``companion/``, where each one is something else.
            if len(inside) > 1 or (inside and place.name == "companion"):
                return places[place] if is_named(inside[0], places[place].purpose) else None
            return places[place]
    name = file.relative_to(home).parts[0]
    general = [store for store in stores if Path(store.location) == home]
    return next((store for store in general if is_named(name, store.purpose)), None)


def without_an_entry(home: Path) -> dict[str, str]:
    """Each file that the policy does not name, or whose text it does not name."""
    from tests.security._policy_flows import MARK

    found = {}
    for file in sorted(home.rglob("*")):
        if not file.is_file():
            continue
        main = file.with_name(re.sub(r"(\.db)(-wal|-shm|\.nonempty)$", r"\1", file.name))
        store, name = entry_of(main, home), file.relative_to(home).as_posix()
        if store is None:
            found[name] = "no entry"
        elif store.stores_prompt_content.startswith("no") and (
            MARK.encode() in file.read_bytes().lower()
        ):
            found[name] = f"{store.store_id} says that it has no text"
    return found


def test_each_file_that_tokenpak_writes_has_an_entry(written, monkeypatch) -> None:
    """If this test fails for a new file, give it an entry: what it holds, how long, removal."""
    monkeypatch.setenv("TOKENPAK_HOME", str(written))
    files = {file.relative_to(written).as_posix() for file in written.rglob("*") if file.is_file()}
    # The functions ran: a hold, a transfer, a failure, runs, notes, an index and events.
    for name in (
        r"spend_guard\.db",
        r"paks/handoffs/checked/reroute_\w+\.pak\.json",
        r"paks/handoffs/checked/transfers/transfer_\w+\.json",
        r"recovery/upstream/[\w-]+\.json",
        r"(prove|test)/logs/prf_\w+\.log",
        r"companion/(journal|budget|recall)\.db",
        r"companion/(titles/one|capsules/one\.md|run/handoff/events\.jsonl)",
        r"debug/one\.enc",
        r"logs/(proxy|errors)-[\d-]+\.(log|jsonl)",
        r"(monitor|registry|telemetry|routing_ledger|ctx_store|estimate_pairs)\.db",
    ):
        assert any(re.fullmatch(name, file) for file in files), name
    assert without_an_entry(written) == {}
    # Uninstall knows the names that the functions gave to their logs and records.
    from tokenpak.cli.commands.uninstall import _OWN_FILES

    for file in files:
        folder, _, name = file.rpartition("/")
        assert folder not in _OWN_FILES or _OWN_FILES[folder].fullmatch(name), file


def test_a_file_without_an_entry_is_found(written, tmp_path, monkeypatch) -> None:
    from tests.security._policy_flows import MARK

    home = tmp_path / "copy"
    shutil.copytree(written, home)
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    new = ["new.db", "companion/new.json", "paks/handoffs/checked/new/a.json", "companion/run2/a"]
    for name in new:
        (home / name).parent.mkdir(exist_ok=True)
        (home / name).write_text("a")
    (home / "monitor.db").write_text(MARK)
    assert set(without_an_entry(home)) == {*new, "monitor.db"}


def usage_ledger(path: Path) -> Path:
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE requests (timestamp TEXT)")
        connection.commit()
    return path


def usage_place() -> Path:
    """The place in the policy. It must be the one that the proxy uses."""
    (store,) = (s for s in retention_policy.managed_stores() if s.store_id == "monitor_ledger")
    place = Path(store.location)
    assert store.in_active_home is (place.parent == _paths.write_home())
    assert place == _paths._resolve_monitor_db_for_write()[0]
    return place


@pytest.mark.parametrize("setting", ["TOKENPAK_DB", "TOKENPAK_MONITOR_DB"])
def test_the_usage_ledger_is_the_one_of_the_proxy(home, tmp_path, monkeypatch, setting) -> None:
    """The proxy passes over a setting that names no good ledger, so its place is not the one."""
    chosen, own = tmp_path / "chosen.db", home / "monitor.db"
    monkeypatch.setenv(setting, str(chosen))
    assert usage_place() == own  # No file has it yet.
    usage_ledger(own)
    assert usage_place() == own
    chosen.mkdir()
    assert usage_place() == own
    chosen.rmdir()
    for wrong in (b"", b"x", b"no database " * 500, b"SQLite format 3\0" + b"x" * 8000):
        chosen.write_bytes(wrong)
        assert usage_place() == own, wrong[:20]
    chosen.unlink()
    usage_ledger(chosen)
    assert usage_place() == chosen
    damaged = chosen.read_bytes()[:4096] + b"x" * 4096
    chosen.write_bytes(damaged)
    assert usage_place() == own
    chosen.unlink()
    usage_ledger(chosen)
    journal = Path(f"{chosen}-journal")
    journal.write_bytes(b"x" * 600)
    assert usage_place() == own
    journal.unlink()
    assert usage_place() == chosen


def test_a_damaged_usage_ledger_in_use(home, tmp_path, monkeypatch) -> None:
    usage_ledger(home / "monitor.db")
    chosen, good = tmp_path / "chosen.db", usage_ledger(tmp_path / "good.db")
    with closing(sqlite3.connect(good)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("INSERT INTO requests VALUES ('2026-12-30')")
        connection.commit()
        for end in ("", "-wal", "-shm"):
            shutil.copyfile(f"{good}{end}", f"{chosen}{end}")
    monkeypatch.setenv("TOKENPAK_DB", str(chosen))
    assert usage_place() == chosen
    chosen.write_bytes(b"x" * chosen.stat().st_size)
    Path(f"{chosen}-wal").write_bytes(b"x" * 9000)
    assert usage_place() == home / "monitor.db"


@pytest.mark.parametrize(
    "reason",
    [OSError("No space left on device"), sqlite3.OperationalError("database or disk is full")],
    ids=["file", "database"],
)
def test_the_usage_ledger_that_the_policy_cannot_copy(home, tmp_path, monkeypatch, reason) -> None:
    """The proxy opens a large ledger in use. The policy may not, so it trusts the setting."""
    usage_ledger(home / "monitor.db")
    chosen = usage_ledger(tmp_path / "chosen.db")
    monkeypatch.setenv("TOKENPAK_DB", str(chosen))
    with closing(sqlite3.connect(chosen)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("INSERT INTO requests VALUES ('2026-12-30')")
        connection.commit()
        files = [chosen, Path(f"{chosen}-wal"), Path(f"{chosen}-shm")]
        assert all(file.stat().st_size for file in files)
        assert usage_place() == chosen
        with monkeypatch.context() as patch:
            patch.setattr(_paths, "_MAX_STAGED_PROBE_BYTES", 1)
            assert usage_place() == chosen
            assert _paths._probe_monitor_candidate(chosen, immutable=True) == "unreadable"

        def no_space(*args, **kwargs):
            raise reason

        monkeypatch.setattr(_paths, "_copy_database_file", no_space)
        (store,) = (s for s in retention_policy.managed_stores() if s.store_id == "monitor_ledger")
        assert Path(store.location) == chosen


def test_a_database_of_a_project_is_the_one_that_is_read(tmp_path, monkeypatch) -> None:
    """``BlockRegistry`` and ``RoutingLedger`` use the file of a project if the home has none."""
    from tokenpak.core.registry import _default_registry_db_path
    from tokenpak.routing.routing_ledger import _default_ledger_db_path

    def places() -> dict[str, Path]:
        stores = {store.store_id: store for store in retention_policy.managed_stores()}
        return {
            "registry.db": Path(stores["vault_registry"].location),
            "routing_ledger.db": Path(stores["routing_ledger"].location),
        }

    user, project = tmp_path / "user", tmp_path / "project"
    (project / ".tokenpak").mkdir(parents=True)
    monkeypatch.delenv("TOKENPAK_HOME")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(user))
    monkeypatch.chdir(project)
    home = user / ".tpk"
    assert places() == {name: home / name for name in places()}
    assert not user.exists()  # Only a look makes no home.
    for name in places():
        (project / ".tokenpak" / name).touch()
    assert places() == {name: project / ".tokenpak" / name for name in places()}
    for store in retention_policy.managed_stores():
        if store.store_id in ("vault_registry", "routing_ledger"):
            assert store.in_active_home is False and store.exists
            assert "outside the TokenPak home, so delete it yourself" in store.removal
    home.mkdir(parents=True)
    for has_one in (False, True):
        for name in places() if has_one else ():
            (home / name).touch()
        used = {
            "registry.db": Path(_default_registry_db_path(create_home=False)).absolute(),
            "routing_ledger.db": Path(_default_ledger_db_path()).absolute(),
        }
        assert places() == used
        assert {place.parent for place in used.values()} == {
            home if has_one else project / ".tokenpak"
        }


def row_of(name: str) -> str:
    """The row of the guide for the file or folder *name*."""
    [row] = [
        r for r in GUIDE.read_text("utf-8").splitlines() if r.startswith("|") and name in r[:60]
    ]
    return row


def test_the_texts_say_when_a_note_is_not_checked(monkeypatch) -> None:
    from tokenpak.proxy import app_endpoints

    [store] = [s for s in retention_policy.managed_stores() if s.store_id == "handoff_notes"]
    key = "sk-" + "ant-" + "api03-" + "A1b2" * 24
    for setting, value in (("TOKENPAK_DLP_MODE", "warn"), ("TOKENPAK_DLP_ENABLED", "0")):
        with monkeypatch.context() as patch:
            patch.setenv(setting, value)
            assert key in app_endpoints._checked_note(key, {}, [], handoff=True)[0]
        for text in (store.redaction, row_of("`companion/run/handoff/`")):
            assert f"{setting}={value}" in text


def test_the_ledger_keeps_one_row_for_each_plan(home) -> None:
    from tokenpak.proxy import execution_ledger

    for request in ("one", "two"):
        execution_ledger.begin_plan("plan", request_id=request)
    with closing(sqlite3.connect(home / "execution_ledger.db")) as conn:
        assert conn.execute("SELECT request_id FROM execution_plans").fetchall() == [("two",)]
    [store] = [s for s in retention_policy.managed_stores() if s.store_id == "execution_ledger"]
    assert "newest request of each plan ID" in store.purpose
    assert "newest request of each plan ID" in row_of("`execution_ledger.db`")
    for text in (store.retention, row_of("`execution_ledger.db`")):
        assert "new request with the same plan ID replaces the row" in text


def test_a_later_handoff_of_a_session_replaces_the_file(home) -> None:
    from tokenpak.proxy import reroute

    config = reroute.load_reroute_config()
    seen = []
    for text in ("first", "second", "sk-" + "ant-" + "api03-" + "A1b2" * 24):
        with suppress(reroute.HandoffOmitted, ValueError):
            reroute.persist_handoff_pak({"title": text}, text, config, "session")
        [file] = config.resolved_handoff_dir().iterdir()
        seen.append(json.loads(file.read_text("utf-8")))
    assert [saved["seed_prompt"] for saved in seen] == ["first", "second", ""]
    assert "omitted" in seen[2]["pak"]
    [store] = [s for s in retention_policy.managed_stores() if s.store_id == "handoffs"]
    for text in (store.retention, row_of("`paks/`, `paks/handoffs/checked/`")):
        assert "of the same session replaces" in text
        assert "a record without text replaces the file, or the file goes" in text


def test_an_event_of_a_program_is_stored_whole(tmp_path: Path) -> None:
    from tokenpak.telemetry.pipeline import TelemetryPipeline
    from tokenpak.telemetry.storage import TelemetryDB

    TelemetryPipeline(storage=TelemetryDB(tmp_path / "telemetry.db")).process(
        {"provider": "anthropic", "messages": [{"role": "user", "content": "my question"}]}
    )
    with closing(sqlite3.connect(tmp_path / "telemetry.db")) as conn:
        assert "my question" in conn.execute("SELECT payload FROM tp_events").fetchone()[0]
    [store] = [s for s in retention_policy.managed_stores() if s.store_id == "telemetry_db"]
    for text in (store.redaction, row_of("`telemetry.db`")):
        assert "is stored whole, also with messages and an answer" in text
