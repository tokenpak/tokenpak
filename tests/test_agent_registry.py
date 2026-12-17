"""
Tests for agent registry + capability matching.
"""

import pytest

pytest.importorskip("tokenpak.agentic.capabilities", reason="module not available in current build")
import json
import os
import tempfile
import time
from pathlib import Path

import pytest
from tokenpak.agentic.capabilities import (
    AgentCapabilities,
    CapabilityMatcher,
    TaskRequirements,
)
from tokenpak.agentic.registry import (
    AgentInfo,
    AgentRegistry,
)

# ─────────────────────────────────────────────────────────────────────────────
# Fixtures
# ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def temp_registry():
    """Create a registry with a temp file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "agents.json"
        yield AgentRegistry(path=path)


@pytest.fixture
def populated_registry(temp_registry):
    """Registry with 3 pre-registered agents.

    History (2026-05-08) — fixture name strings restored. The
    test assertions throughout this file use the agent NAMES "beta",
    "alpha", "gamma" (e.g. `assert agent.name == 'alpha'`); at some point
    the fixture's name strings were generalized to "agent-1/2/3" but
    the test assertions weren't updated to match. AgentRegistry.register's
    first positional argument is `name` (see
    tokenpak/orchestration/registry.py), so the agent's name is exactly
    what's passed here. Reverting the fixture to the original names
    makes the 14 assertion-mismatch failures clear with no test-body
    changes.

    Note: tests/ is not on the OSS surface; arbitrary test-fixture
    names are fine here (dynamic-enumeration rules govern production
    code, not test data).
    """
    temp_registry.register(
        "beta",
        "host-1",
        {
            "gpu": False,
            "memory_gb": 4,
            "specialties": ["code", "execution"],
            "provider_access": ["anthropic", "openai"],
            "max_concurrent": 1,
        },
    )
    temp_registry.register(
        "alpha",
        "host-2",
        {
            "gpu": False,
            "memory_gb": 8,
            "specialties": ["orchestration", "qa"],
            "provider_access": ["anthropic"],
            "max_concurrent": 2,
        },
    )
    temp_registry.register(
        "gamma",
        "host-3",
        {
            "gpu": True,
            "memory_gb": 16,
            "specialties": ["data", "analysis", "code"],
            "provider_access": ["anthropic", "openai", "google"],
            "max_concurrent": 1,
        },
    )
    return temp_registry


# ─────────────────────────────────────────────────────────────────────────────
# AgentInfo Tests
# ─────────────────────────────────────────────────────────────────────────────


class TestAgentInfo:
    def test_to_dict(self):
        info = AgentInfo(
            agent_id="abc123",
            name="beta",
            hostname="host-1",
            capabilities={"gpu": True},
        )
        d = info.to_dict()
        assert d["agent_id"] == "abc123"
        assert d["name"] == "beta"
        assert d["hostname"] == "host-1"
        assert d["capabilities"]["gpu"] is True

    def test_from_dict(self):
        d = {
            "agent_id": "xyz",
            "name": "alpha",
            "hostname": "host-2",
            "capabilities": {},
            "registered_at": 1000.0,
            "last_heartbeat": 1000.0,
            "status": "active",
            "current_task": None,
            "metadata": {},
        }
        info = AgentInfo.from_dict(d)
        assert info.agent_id == "xyz"
        assert info.name == "alpha"

    def test_is_stale(self):
        info = AgentInfo(
            agent_id="test",
            name="test",
            hostname="test",
            last_heartbeat=time.time() - 3600,  # 1 hour ago
        )
        assert info.is_stale(expire_seconds=1800)  # 30 min
        assert not info.is_stale(expire_seconds=7200)  # 2 hours

    def test_heartbeat_age_seconds(self):
        now = time.time()
        info = AgentInfo(
            agent_id="test",
            name="test",
            hostname="test",
            last_heartbeat=now - 120,
        )
        age = info.heartbeat_age_seconds()
        assert 119 < age < 122  # Allow some timing slack


# ─────────────────────────────────────────────────────────────────────────────
# AgentRegistry Tests
# ─────────────────────────────────────────────────────────────────────────────


class TestAgentRegistry:
    def test_register_new_agent(self, temp_registry):
        agent_id = temp_registry.register("agent-1", "host-1", {"gpu": False})
        assert agent_id is not None
        assert len(agent_id) == 8

    def test_register_returns_same_id_for_same_name_host(self, temp_registry):
        id1 = temp_registry.register("agent-1", "host-1")
        id2 = temp_registry.register("agent-1", "host-1")
        assert id1 == id2

    def test_register_different_id_for_different_host(self, temp_registry):
        id1 = temp_registry.register("agent-1", "host-1")
        id2 = temp_registry.register("agent-1", "otherhost")
        assert id1 != id2

    def test_get_agent(self, temp_registry):
        # Fixture name string aligned with assertion below.
        agent_id = temp_registry.register("alpha", "host-2", {"memory_gb": 8})
        agent = temp_registry.get(agent_id)
        assert agent is not None
        assert agent.name == "alpha"
        assert agent.hostname == "host-2"
        assert agent.capabilities["memory_gb"] == 8

    def test_get_nonexistent(self, temp_registry):
        assert temp_registry.get("nonexistent") is None

    def test_deregister(self, temp_registry):
        agent_id = temp_registry.register("test", "testhost")
        assert temp_registry.deregister(agent_id) is True
        assert temp_registry.get(agent_id) is None

    def test_deregister_nonexistent(self, temp_registry):
        assert temp_registry.deregister("nonexistent") is False

    def test_heartbeat_updates_timestamp(self, temp_registry):
        agent_id = temp_registry.register("test", "testhost")
        agent_before = temp_registry.get(agent_id)
        time.sleep(0.1)
        temp_registry.heartbeat(agent_id)
        agent_after = temp_registry.get(agent_id)
        assert agent_after.last_heartbeat > agent_before.last_heartbeat

    def test_heartbeat_updates_status(self, temp_registry):
        agent_id = temp_registry.register("test", "testhost")
        temp_registry.heartbeat(agent_id, status="busy", current_task="task-123")
        agent = temp_registry.get(agent_id)
        assert agent.status == "busy"
        assert agent.current_task == "task-123"

    def test_heartbeat_nonexistent(self, temp_registry):
        assert temp_registry.heartbeat("nonexistent") is False

    def test_list_all(self, populated_registry):
        agents = populated_registry.list_all()
        assert len(agents) == 3
        names = {a.name for a in agents}
        assert names == {"beta", "alpha", "gamma"}

    def test_list_active_excludes_stale(self, temp_registry):
        # Register with short expiry
        temp_registry.expire_seconds = 1
        temp_registry.register("fresh", "host1")
        time.sleep(1.5)
        temp_registry.register("new", "host2")

        all_agents = temp_registry.list_all()
        active = temp_registry.list_active()

        assert len(all_agents) == 2
        assert len(active) == 1
        assert active[0].name == "new"

    def test_prune_stale(self, temp_registry):
        temp_registry.expire_seconds = 1
        temp_registry.register("old1", "host1")
        temp_registry.register("old2", "host2")
        time.sleep(1.5)
        temp_registry.register("fresh", "host3")

        pruned = temp_registry.prune_stale()
        assert pruned == 2

        remaining = temp_registry.list_all()
        assert len(remaining) == 1
        assert remaining[0].name == "fresh"

    def test_find_by_name(self, populated_registry):
        found = populated_registry.find_by_name("beta")
        assert len(found) == 1
        assert found[0].hostname == "host-1"

    def test_find_by_hostname(self, populated_registry):
        found = populated_registry.find_by_hostname("host-3")
        assert len(found) == 1
        assert found[0].name == "gamma"

    def test_clear(self, populated_registry):
        count = populated_registry.clear()
        assert count == 3
        assert len(populated_registry.list_all()) == 0

    def test_file_permissions(self, temp_registry, monkeypatch):
        original = os.chmod
        modes = []

        def record_mode(path, mode):
            modes.append(mode)
            original(path, mode)

        monkeypatch.setattr(os, "chmod", record_mode)
        temp_registry.register("test", "testhost")
        assert modes[-1] == 0o600
        if os.name != "nt":  # Windows stat reports only the read-only attribute.
            assert os.stat(temp_registry.path).st_mode & 0o777 == 0o600

    def test_repeated_updates_keep_unrelated_staging_files(self, temp_registry):
        neighbor = temp_registry.path.with_suffix(".tmp")
        neighbor.write_text("unrelated", encoding="utf-8")
        first = temp_registry.register("α", "one")
        second = temp_registry.register("β", "two")
        assert temp_registry.heartbeat(first, status="busy")
        assert temp_registry.deregister(second)
        reopened = AgentRegistry(path=temp_registry.path)
        assert reopened.get(first).name == "α"
        assert reopened.get(first).status == "busy"
        assert reopened.get(second) is None
        assert neighbor.read_text(encoding="utf-8") == "unrelated"
        lock = neighbor.parent / ".agent-registry.lock"
        assert set(neighbor.parent.iterdir()) == {neighbor, temp_registry.path, lock}

    @pytest.mark.parametrize("damage", ["trailing", "encoding", "schema", "shape"])
    @pytest.mark.parametrize(
        "operation", ["register", "prune_stale", "clear", "heartbeat", "deregister"]
    )
    def test_damaged_snapshot_is_preserved(self, temp_registry, damage, operation):
        agent_id = temp_registry.register("alice", "machine")
        path = temp_registry.path
        damaged = {
            "trailing": path.read_bytes() + b",",
            "encoding": b"\xff\xfe\x80",
            "schema": b'{"alice": {"hostname": "machine"}}',
            "shape": b"[]",
        }[damage]
        path.write_bytes(damaged)
        args = {"register": ("bob", "machine"), "heartbeat": (agent_id,), "deregister": (agent_id,)}
        with pytest.raises(ValueError, match="registry"):
            getattr(temp_registry, operation)(*args.get(operation, ()))
        assert path.read_bytes() == damaged
        assert temp_registry.list_all() == []
        assert temp_registry.get(agent_id) is None
        assert not list(path.parent.glob("*.tmp"))

    def test_failed_replacement_keeps_previous_snapshot(self, temp_registry, monkeypatch):
        first = temp_registry.register("first", "one")
        before = temp_registry.path.read_bytes()

        def fail_replace(source, target):
            assert Path(source).parent == target.parent
            assert json.loads(Path(source).read_text(encoding="utf-8"))[first]["status"] == "busy"
            raise PermissionError("replacement failed")

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", fail_replace)
            with pytest.raises(PermissionError, match="replacement failed"):
                temp_registry.heartbeat(first, status="busy")
        assert temp_registry.path.read_bytes() == before
        lock = temp_registry.path.parent / ".agent-registry.lock"
        assert set(temp_registry.path.parent.iterdir()) == {temp_registry.path, lock}


# ─────────────────────────────────────────────────────────────────────────────
# AgentCapabilities Tests
# ─────────────────────────────────────────────────────────────────────────────


class TestAgentCapabilities:
    def test_default_values(self):
        caps = AgentCapabilities()
        assert caps.gpu is False
        assert caps.memory_gb == 4.0
        assert caps.specialties == []
        assert caps.max_concurrent == 1
        assert caps.provider_access == ["anthropic"]

    def test_to_dict(self):
        caps = AgentCapabilities(gpu=True, memory_gb=16, specialties=["code"])
        d = caps.to_dict()
        assert d["gpu"] is True
        assert d["memory_gb"] == 16
        assert d["specialties"] == ["code"]

    def test_from_dict(self):
        d = {"gpu": True, "memory_gb": 8, "specialties": ["data"], "provider_access": ["openai"]}
        caps = AgentCapabilities.from_dict(d)
        assert caps.gpu is True
        assert caps.memory_gb == 8
        assert "data" in caps.specialties


# ─────────────────────────────────────────────────────────────────────────────
# CapabilityMatcher Tests
# ─────────────────────────────────────────────────────────────────────────────


class TestCapabilityMatcher:
    def test_match_no_requirements(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements())
        assert len(matches) == 3

    def test_match_requires_gpu(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements(requires_gpu=True))
        assert len(matches) == 1
        assert matches[0].agent.name == "gamma"

    def test_match_min_memory(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements(min_memory_gb=8))
        assert len(matches) == 2
        names = {m.agent.name for m in matches}
        assert names == {"alpha", "gamma"}

    def test_match_required_specialty(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements(required_specialties=["code"]))
        assert len(matches) == 2
        names = {m.agent.name for m in matches}
        assert names == {"beta", "gamma"}

    def test_match_multiple_specialties(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements(required_specialties=["code", "data"]))
        # Only gamma has both
        assert len(matches) == 1
        assert matches[0].agent.name == "gamma"

    def test_match_required_provider(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements(required_providers=["google"]))
        assert len(matches) == 1
        assert matches[0].agent.name == "gamma"

    def test_match_sorted_by_score(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements())
        # Scores should be descending
        scores = [m.score for m in matches]
        assert scores == sorted(scores, reverse=True)

    def test_find_best(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        best = matcher.find_best(TaskRequirements(requires_gpu=True))
        assert best is not None
        assert best.name == "gamma"

    def test_find_best_no_match(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        best = matcher.find_best(TaskRequirements(min_memory_gb=100))
        assert best is None

    def test_find_by_specialty(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        agents = matcher.find_by_specialty("orchestration")
        assert len(agents) == 1
        assert agents[0].name == "alpha"

    def test_find_with_provider(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        agents = matcher.find_with_provider("openai")
        assert len(agents) == 2
        names = {a.name for a in agents}
        assert names == {"beta", "gamma"}

    def test_match_result_to_dict(self, populated_registry):
        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements())
        d = matches[0].to_dict()
        assert "agent_id" in d
        assert "name" in d
        assert "score" in d
        assert "reasons" in d

    def test_idle_preference(self, populated_registry):
        # Mark one agent as busy
        agents = populated_registry.list_all()
        beta = next(a for a in agents if a.name == "beta")
        populated_registry.heartbeat(beta.agent_id, status="busy", current_task="task-1")

        matcher = CapabilityMatcher(registry=populated_registry)
        matches = matcher.match(TaskRequirements(required_specialties=["code"]))

        # gamma (idle) should rank higher than beta (busy)
        names = [m.agent.name for m in matches]
        assert names.index("gamma") < names.index("beta")


# ─────────────────────────────────────────────────────────────────────────────
# CLI Integration Tests (smoke tests)
# ─────────────────────────────────────────────────────────────────────────────


class TestAgentCLI:
    def test_list_no_agents(self, temp_registry, capsys, monkeypatch):
        from types import SimpleNamespace

        from tokenpak.cli import cmd_agent_list

        # Patch the registry path
        monkeypatch.setattr("tokenpak.agentic.registry.REGISTRY_PATH", temp_registry.path)

        args = SimpleNamespace(all=False, json=False)
        cmd_agent_list(args)

        captured = capsys.readouterr()
        assert "No registered agents" in captured.out

    def test_register_and_list(self, temp_registry, capsys, monkeypatch):
        from types import SimpleNamespace

        from tokenpak.cli import cmd_agent_list, cmd_agent_register

        monkeypatch.setattr("tokenpak.agentic.registry.REGISTRY_PATH", temp_registry.path)

        # Register
        args = SimpleNamespace(
            name="test",
            hostname="testhost",
            gpu=True,
            memory=8.0,
            specialties=["code"],
            providers=["anthropic"],
            json=False,
        )
        cmd_agent_register(args)

        captured = capsys.readouterr()
        assert "Registered" in captured.out

        # List
        args = SimpleNamespace(all=False, json=False)
        cmd_agent_list(args)

        captured = capsys.readouterr()
        assert "test" in captured.out
        assert "testhost" in captured.out

    def test_match_json_output(self, populated_registry, capsys, monkeypatch):
        from types import SimpleNamespace

        from tokenpak.cli import cmd_agent_match

        monkeypatch.setattr("tokenpak.agentic.registry.REGISTRY_PATH", populated_registry.path)

        args = SimpleNamespace(gpu=True, memory=None, specialty=[], provider=[], json=True)
        cmd_agent_match(args)

        captured = capsys.readouterr()
        data = json.loads(captured.out)
        assert len(data) == 1
        assert data[0]["name"] == "gamma"


# ─────────────────────────────────────────────────────────────────────────────
# Persistence: locking, validation, durability and path forms
# ─────────────────────────────────────────────────────────────────────────────

import subprocess
import sys
import textwrap
import threading
from types import SimpleNamespace

import tokenpak.orchestration.registry as registry_module

VALID = {
    "agent_id": "a1",
    "name": "alice",
    "hostname": "machine",
    "capabilities": {},
    "registered_at": 1000.0,
    "last_heartbeat": 1000.0,
    "status": "active",
    "current_task": None,
    "metadata": {},
}
MUTATIONS = {
    "register": ("bob", "machine"),
    "heartbeat": ("a1",),
    "deregister": ("a1",),
    "prune_stale": (),
    "clear": (),
}


def _record_text(**changes):
    """One stored record as JSON text; a value of ... removes the field."""
    fields_text = []
    for key, value in {**VALID, **changes}.items():
        if value is ...:
            continue
        text = value if isinstance(value, _Raw) else json.dumps(value)
        fields_text.append(f'"{key}": {text}')
    return "{" + ", ".join(fields_text) + "}"


class _Raw(str):
    """JSON text written as is, for values json.dumps cannot produce."""


def _snapshot(**changes):
    return ('{"a1": ' + _record_text(**changes) + "}").encode()


MALFORMED = {
    **{
        f"{field}={label}": _snapshot(**{field: value})
        for field in ("registered_at", "last_heartbeat")
        for label, value in {
            "false": False,
            "true": True,
            "null": None,
            "text": "1000",
            "list": [],
            "object": {},
            "NaN": _Raw("NaN"),
            "Infinity": _Raw("Infinity"),
            "-Infinity": _Raw("-Infinity"),
            "1e400": _Raw("1e400"),
            "10**400": _Raw(str(10**400)),
            "negative": -1,
            "negative fraction": -0.5,
            "missing": ...,
        }.items()
    },
    **{
        f"{field}={label}": _snapshot(**{field: value})
        for field in ("agent_id", "name", "hostname", "status")
        for label, value in {
            "null": None,
            "number": 7,
            "bool": False,
            "list": [],
            "missing": ...,
        }.items()
    },
    "agent_id=other key": _snapshot(agent_id="a2"),
    "current_task=number": _snapshot(current_task=3),
    "current_task=list": _snapshot(current_task=[]),
    "current_task=missing": _snapshot(current_task=...),
    "capabilities=list": _snapshot(capabilities=[]),
    "capabilities=null": _snapshot(capabilities=None),
    "capabilities=missing": _snapshot(capabilities=...),
    "metadata=text": _snapshot(metadata="x"),
    "metadata=missing": _snapshot(metadata=...),
    "unknown field": _snapshot(extra=1),
    "record=list": b'{"a1": []}',
    "record=null": b'{"a1": null}',
    "record=number": b'{"a1": 1}',
    "root=text": b'"agents"',
    "root=null": b"null",
    "duplicate agent": b'{"a1": '
    + _record_text().encode()
    + b', "a1": '
    + _record_text(name="mallory").encode()
    + b"}",
    "duplicate field": b'{"a1": ' + _record_text()[:-1].encode() + b', "name": "mallory"}}',
    "duplicate capability": _snapshot(capabilities=_Raw('{"gpu": true, "gpu": false}')),
}


@pytest.fixture
def registry_path(tmp_path):
    return tmp_path / "agents.json"


def _staging_files(directory):
    return sorted(p.name for p in directory.iterdir() if p.suffix == ".tmp")


class TestStoredRecordValidation:
    @pytest.mark.parametrize("damage", sorted(MALFORMED))
    @pytest.mark.parametrize("operation", sorted(MUTATIONS))
    def test_updates_refuse_and_keep_malformed_snapshot(self, registry_path, damage, operation):
        registry_path.write_bytes(MALFORMED[damage])
        registry = AgentRegistry(path=registry_path)
        with pytest.raises(ValueError, match="Cannot update unreadable agent registry"):
            getattr(registry, operation)(*MUTATIONS[operation])
        assert registry_path.read_bytes() == MALFORMED[damage]
        assert _staging_files(registry_path.parent) == []

    @pytest.mark.parametrize("damage", sorted(MALFORMED))
    def test_reads_treat_malformed_snapshot_as_damaged(self, registry_path, damage):
        registry_path.write_bytes(MALFORMED[damage])
        registry = AgentRegistry(path=registry_path)
        assert registry.get("a1") is None
        assert registry.list_all() == []
        assert registry.list_active() == []
        assert registry.find_by_name("alice") == []
        assert registry.find_by_hostname("machine") == []
        for strict_read in (registry.list_all, registry.list_active):
            with pytest.raises(ValueError, match="Agent registry is damaged"):
                strict_read(strict=True)

    def test_prune_keeps_a_record_whose_heartbeat_is_false(
        self, registry_path, capsys, monkeypatch
    ):
        from tokenpak.cli import cmd_agent_prune

        damaged = _snapshot(last_heartbeat=False)
        registry_path.write_bytes(damaged)
        monkeypatch.setattr(registry_module, "REGISTRY_PATH", registry_path)
        with pytest.raises(ValueError, match="last_heartbeat must be a number"):
            cmd_agent_prune(SimpleNamespace())
        assert registry_path.read_bytes() == damaged

    def test_heartbeat_keeps_an_earlier_duplicate_record(self, registry_path):
        damaged = MALFORMED["duplicate agent"]
        registry_path.write_bytes(damaged)
        with pytest.raises(ValueError, match="duplicate key 'a1'"):
            AgentRegistry(path=registry_path).heartbeat("a1")
        assert registry_path.read_bytes() == damaged

    @pytest.mark.parametrize(
        "changes",
        [
            {},
            {"registered_at": 0, "last_heartbeat": 0},
            {"registered_at": 1, "last_heartbeat": 1.5},
            {"last_heartbeat": 10**300},
            {"last_heartbeat": 1e300},
            {"status": "paused"},
            {"status": ""},
            {"current_task": "task-1"},
            {"capabilities": {"gpu": True}, "metadata": {"k": [1]}},
            {"name": "\ud800", "hostname": "h\udcff"},
        ],
    )
    def test_accepted_records_flow_through_every_update(self, registry_path, changes):
        registry_path.write_bytes(_snapshot(**changes))
        registry = AgentRegistry(path=registry_path, expire_seconds=60)
        stored = registry.get("a1")
        assert stored is not None
        assert stored.name == changes.get("name", "alice")
        assert registry.list_active(strict=True) == [
            a for a in registry.list_all(strict=True) if not a.is_stale(60)
        ]
        assert registry.heartbeat("a1", status="busy")
        assert registry.get("a1").status == "busy"
        assert registry.prune_stale() == 0
        new_id = registry.register("bob", "machine")
        assert {a.agent_id for a in registry.list_all(strict=True)} == {"a1", new_id}
        registry_path.read_bytes().decode("ascii")
        assert registry.deregister("a1")
        assert registry.clear() == 1

    def test_stale_integer_heartbeat_is_pruned(self, registry_path):
        registry_path.write_bytes(_snapshot(last_heartbeat=0))
        registry = AgentRegistry(path=registry_path)
        assert registry.list_active() == []
        assert registry.prune_stale() == 1
        assert registry.list_all(strict=True) == []

    @pytest.mark.parametrize(
        "call, message",
        [
            (lambda r: r.register(7, "machine"), "name must be text"),
            (lambda r: r.register("alice", None), "hostname must be text"),
            (lambda r: r.register("carol", "machine", agent_id=5), "agent_id must be text"),
            (lambda r: r.register("alice", "machine", capabilities=[1]), "capabilities"),
            (lambda r: r.heartbeat("a1", status=5), "status must be text"),
            (lambda r: r.heartbeat("a1", current_task=5), "current_task must be text"),
        ],
    )
    def test_updates_refuse_values_the_loader_would_refuse(self, registry_path, call, message):
        registry_path.write_bytes(_snapshot())
        before = registry_path.read_bytes()
        with pytest.raises(ValueError, match=message):
            call(AgentRegistry(path=registry_path))
        assert registry_path.read_bytes() == before
        assert _staging_files(registry_path.parent) == []

    @pytest.mark.parametrize("field", ["capabilities", "metadata"])
    @pytest.mark.parametrize(
        "value, key",
        [
            ({1: "new", "1": "old"}, "1"),
            ({1.5: "new", "1.5": "old"}, "1.5"),
            ({True: "new", "true": "old"}, "true"),
            ({None: "new", "null": "old"}, "null"),
            ({"nested": {2: "new", "2": "old"}}, "2"),
        ],
        ids=["int", "float", "bool", "none", "nested"],
    )
    def test_register_refuses_keys_that_serialize_to_the_same_text(
        self, registry_path, field, value, key
    ):
        # origin/main stored the merged keys and stayed readable; here the
        # update is refused and the previous snapshot stays readable.
        registry_path.write_bytes(_snapshot())
        before = registry_path.read_bytes()
        registry = AgentRegistry(path=registry_path)
        with pytest.raises(ValueError, match=f"duplicate key {key!r}"):
            registry.register("carol", "machine", **{field: value})
        assert registry_path.read_bytes() == before
        assert _staging_files(registry_path.parent) == []
        assert [a.agent_id for a in registry.list_all()] == ["a1"]


BLANK = {
    "empty": b"",
    "space": b" ",
    "newline": b"\n",
    "mixed": b" \r\n\t\x0b\x0c ",
    # Set-Content -Encoding UTF8 in Windows PowerShell 5.1 writes these for an empty string.
    "bom": b"\xef\xbb\xbf",
    "bom-newline": b"\xef\xbb\xbf\r\n",
}
BLANK_RESULTS = {"heartbeat": False, "deregister": False, "prune_stale": 0, "clear": 0}


class TestBlankRegistryFile:
    """A crash after main's unflushed save could leave a blank file; main read it as empty."""

    @pytest.mark.parametrize("blank", sorted(BLANK))
    @pytest.mark.parametrize("operation", sorted(MUTATIONS))
    def test_updates_treat_a_blank_file_as_empty(self, registry_path, blank, operation):
        registry_path.write_bytes(BLANK[blank])
        registry = AgentRegistry(path=registry_path)
        result = getattr(registry, operation)(*MUTATIONS[operation])
        if operation == "register":
            assert [(a.agent_id, a.name) for a in registry.list_all()] == [(result, "bob")]
        else:
            assert result == BLANK_RESULTS[operation]
            assert registry.list_all() == []

    @pytest.mark.parametrize("blank", sorted(BLANK))
    def test_reads_treat_a_blank_file_as_empty(self, registry_path, blank):
        registry_path.write_bytes(BLANK[blank])
        registry = AgentRegistry(path=registry_path)
        assert registry.get("a1") is None
        assert registry.list_all(strict=True) == []
        assert registry.list_active(strict=True) == []
        assert registry_path.read_bytes() == BLANK[blank]


class TestDamagedRegistryCli:
    @pytest.mark.parametrize("show_all", [False, True])
    @pytest.mark.parametrize("as_json", [False, True])
    def test_list_reports_damage_instead_of_no_agents(
        self, registry_path, monkeypatch, capsys, show_all, as_json
    ):
        from tokenpak.cli import cmd_agent_list

        registry_path.write_bytes(b'{"a1": {},}')
        monkeypatch.setattr(registry_module, "REGISTRY_PATH", registry_path)
        with pytest.raises(SystemExit) as error:
            cmd_agent_list(SimpleNamespace(all=show_all, json=as_json))
        assert error.value.code == 1
        output = capsys.readouterr()
        assert "No registered agents" not in output.out and output.out == ""
        assert "Agent registry is damaged" in output.err and str(registry_path) in output.err
        assert registry_path.read_bytes() == b'{"a1": {},}'

    def test_match_reports_damage_instead_of_no_matches(self, registry_path, monkeypatch, capsys):
        from tokenpak.cli import cmd_agent_match

        registry_path.write_bytes(MALFORMED["duplicate agent"])
        monkeypatch.setattr(registry_module, "_default_registry", AgentRegistry(registry_path))
        args = SimpleNamespace(gpu=False, memory=None, specialty=[], provider=[], json=False)
        with pytest.raises(SystemExit) as error:
            cmd_agent_match(args)
        assert error.value.code == 1
        output = capsys.readouterr()
        assert "No matching agents" not in output.out
        assert "duplicate key" in output.err

    def test_missing_registry_still_lists_no_agents(self, registry_path, monkeypatch, capsys):
        from tokenpak.cli import cmd_agent_list

        monkeypatch.setattr(registry_module, "REGISTRY_PATH", registry_path)
        cmd_agent_list(SimpleNamespace(all=True, json=False))
        assert "No registered agents." in capsys.readouterr().out
        assert not registry_path.exists()


class TestConcurrentUpdates:
    def test_overlapping_writers_keep_both_registrations(self, registry_path, monkeypatch):
        first = AgentRegistry(path=registry_path)
        second = AgentRegistry(path=registry_path)
        first.register("seed", "machine")
        loaded = threading.Event()
        release = threading.Event()
        original_save = AgentRegistry._save

        def paused_save(self, *args, **kwargs):
            if threading.current_thread().name == "first-writer":
                loaded.set()
                release.wait(10)
            return original_save(self, *args, **kwargs)

        monkeypatch.setattr(AgentRegistry, "_save", paused_save)
        errors = []

        def run(registry, name):
            try:
                registry.register(name, "machine")
            except BaseException as exc:  # reported below
                errors.append(exc)

        writer_a = threading.Thread(target=run, args=(first, "a"), name="first-writer")
        writer_b = threading.Thread(target=run, args=(second, "b"), name="second-writer")
        writer_a.start()
        try:
            assert loaded.wait(10)
            writer_b.start()
            writer_b.join(0.5)
            finished_while_first_held_snapshot = not writer_b.is_alive()
        finally:
            release.set()
            writer_a.join(10)
            if writer_b.ident is not None:
                writer_b.join(10)
        assert not errors
        assert not writer_a.is_alive() and not writer_b.is_alive()
        names = {a.name for a in AgentRegistry(path=registry_path).list_all()}
        assert names == {"seed", "a", "b"}
        # The second writer waited for the first one's whole update.
        assert not finished_while_first_held_snapshot

    def test_lock_timeout_leaves_snapshot_unchanged(self, registry_path, monkeypatch):
        registry = AgentRegistry(path=registry_path)
        agent_id = registry.register("alice", "machine")
        before = registry_path.read_bytes()
        monkeypatch.setattr(registry_module, "_LOCK_TIMEOUT_SECONDS", 0.2)
        holding = threading.Event()
        release = threading.Event()

        def hold():
            with registry_module._directory_lock(registry_path.parent):
                holding.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert holding.wait(10)
            started = time.monotonic()
            with pytest.raises(TimeoutError, match="agent registry lock"):
                registry.heartbeat(agent_id, status="busy")
            assert time.monotonic() - started < 5
            # Queries do not wait for the lock.
            assert registry.get(agent_id).status == "active"
        finally:
            release.set()
            holder.join(10)
        assert registry_path.read_bytes() == before
        assert registry.heartbeat(agent_id, status="busy")

    def test_queries_do_not_create_the_lock(self, registry_path):
        registry = AgentRegistry(path=registry_path)
        assert registry.list_all() == [] and registry.get("x") is None
        assert list(registry_path.parent.iterdir()) == []

    @pytest.mark.skipif(os.name == "nt", reason="POSIX directory permissions")
    def test_read_only_directory_fails_like_base_and_reads_still_work(self, registry_path):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            pytest.skip("root ignores directory permissions")
        registry = AgentRegistry(path=registry_path)
        agent_id = registry.register("alice", "machine")
        lock = registry_path.parent / ".agent-registry.lock"
        lock.unlink()
        before = registry_path.read_bytes()
        registry_path.parent.chmod(0o500)
        try:
            with pytest.raises(PermissionError):
                registry.heartbeat(agent_id)
            assert registry.get(agent_id).name == "alice"
        finally:
            registry_path.parent.chmod(0o700)
        assert registry_path.read_bytes() == before

    @pytest.mark.timeout(180)
    def test_processes_keep_every_update(self, registry_path):
        import tokenpak

        source = str(Path(tokenpak.__file__).resolve().parents[1])
        writer = textwrap.dedent(
            """
            import sys
            from pathlib import Path
            from tokenpak.orchestration.registry import AgentRegistry

            registry = AgentRegistry(path=Path(sys.argv[1]))
            for i in range(int(sys.argv[3])):
                agent_id = registry.register(f"{sys.argv[2]}-{i}", "host")
                assert registry.heartbeat(agent_id, status="busy")
            """
        )
        reader = textwrap.dedent(
            """
            import sys, time
            from pathlib import Path
            from tokenpak.orchestration.registry import AgentRegistry

            registry = AgentRegistry(path=Path(sys.argv[1]))
            stop = Path(sys.argv[2])
            while not stop.exists():
                registry.list_all()
                registry.get("missing")
            """
        )
        env = {**os.environ, "PYTHONPATH": source}
        stop = registry_path.parent / "stop"
        writers, readers = 4, 2
        per_writer = 25
        processes = []
        try:
            for i in range(readers):
                processes.append(
                    subprocess.Popen(
                        [sys.executable, "-c", reader, str(registry_path), str(stop)],
                        env=env,
                        cwd=registry_path.parent,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                )
            started = time.monotonic()
            writer_processes = [
                subprocess.Popen(
                    [sys.executable, "-c", writer, str(registry_path), f"w{i}", str(per_writer)],
                    env=env,
                    cwd=registry_path.parent,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                for i in range(writers)
            ]
            processes.extend(writer_processes)
            outputs = [
                p.communicate(timeout=150)[0].decode(errors="replace") for p in writer_processes
            ]
            elapsed = time.monotonic() - started
            stop.write_text("stop", encoding="utf-8")
            outputs += [
                p.communicate(timeout=30)[0].decode(errors="replace") for p in processes[:readers]
            ]
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                    process.wait()
        failures = [
            output.strip().splitlines()[-1]
            for process, output in zip(processes[readers:] + processes[:readers], outputs)
            if process.returncode != 0
        ]
        assert failures == []
        agents = AgentRegistry(path=registry_path).list_all()
        assert len(agents) == writers * per_writer, elapsed
        assert {a.status for a in agents} == {"busy"}
        assert _staging_files(registry_path.parent) == []


class TestDurabilityAndPaths:
    def test_snapshot_is_flushed_to_disk_before_replace(self, registry_path, monkeypatch):
        events = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            events.append("fsync")
            return real_fsync(fd)

        def replace(source, target):
            events.append("replace")
            return real_replace(source, target)

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "replace", replace)
        AgentRegistry(path=registry_path).register("alice", "machine")
        assert "replace" in events
        assert "fsync" in events[: events.index("replace")]

    def test_longest_file_name_still_updates(self, tmp_path):
        path = tmp_path / ("a" * 250 + ".json")
        try:
            path.write_text("{}", encoding="utf-8")
        except OSError as exc:
            pytest.skip(f"this file system cannot hold a 255-character name here: {exc}")
        registry = AgentRegistry(path=path)
        agent_id = registry.register("alice", "machine")
        assert registry.heartbeat(agent_id, status="busy")
        assert registry.deregister(agent_id)
        assert registry.list_all(strict=True) == []
        assert _staging_files(tmp_path) == []

    @pytest.mark.parametrize("dangling", [False, True])
    def test_symlinked_registry_is_written_through(self, tmp_path, dangling):
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        target = real_dir / "agents.json"
        if not dangling:
            AgentRegistry(path=target).register("seed", "machine")
        link_dir = tmp_path / "links"
        link_dir.mkdir()
        link = link_dir / "agents.json"
        try:
            link.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"cannot create a symlink here (Windows needs a privilege): {exc}")
        via_link = AgentRegistry(path=link)
        agent_id = via_link.register("alice", "machine")
        assert via_link.heartbeat(agent_id, status="busy")
        assert link.is_symlink()
        assert os.path.realpath(link) == os.path.realpath(target)
        names = {a.name for a in AgentRegistry(path=target).list_all(strict=True)}
        assert names == ({"alice"} if dangling else {"seed", "alice"})
        assert _staging_files(link_dir) == [] and _staging_files(real_dir) == []

    def test_link_and_target_share_one_lock(self, tmp_path, monkeypatch):
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        target = real_dir / "agents.json"
        link = tmp_path / "agents.json"
        try:
            link.symlink_to(target)
        except OSError as exc:
            pytest.skip(f"cannot create a symlink here (Windows needs a privilege): {exc}")
        monkeypatch.setattr(registry_module, "_LOCK_TIMEOUT_SECONDS", 0.2)
        with registry_module._directory_lock(real_dir):
            with pytest.raises(TimeoutError):
                AgentRegistry(path=link).register("alice", "machine")
        assert not target.exists()


class TestWindowsSharingRetries:
    class _Sharing(PermissionError):
        winerror = 32

    class _Denied(PermissionError):
        winerror = 5

    class _Locked(PermissionError):
        winerror = 33

    def test_sharing_violations_are_retried_on_windows(self, monkeypatch):
        monkeypatch.setattr(registry_module.sys, "platform", "win32")
        attempts = []

        def flaky():
            attempts.append(1)
            if len(attempts) < 3:
                raise (self._Sharing if len(attempts) == 1 else self._Denied)("busy")
            return "done"

        assert registry_module._retry_sharing(flaky) == "done"
        assert len(attempts) == 3

    def test_retries_are_bounded(self, monkeypatch):
        monkeypatch.setattr(registry_module.sys, "platform", "win32")
        monkeypatch.setattr(registry_module, "_SHARING_RETRY_SECONDS", 0.05)

        def always_busy():
            raise self._Sharing("busy")

        started = time.monotonic()
        with pytest.raises(PermissionError):
            registry_module._retry_sharing(always_busy)
        assert time.monotonic() - started < 2

    @pytest.mark.parametrize("platform", ["linux", "darwin"])
    def test_other_platforms_and_errors_are_not_retried(self, monkeypatch, platform):
        attempts = []

        def denied(error):
            attempts.append(1)
            raise error

        monkeypatch.setattr(registry_module.sys, "platform", platform)
        with pytest.raises(PermissionError):
            registry_module._retry_sharing(lambda: denied(self._Sharing("busy")))
        monkeypatch.setattr(registry_module.sys, "platform", "win32")
        with pytest.raises(PermissionError):
            registry_module._retry_sharing(lambda: denied(self._Locked("locked region")))
        assert len(attempts) == 2

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing modes")
    def test_update_waits_for_a_reader_holding_the_file(self, registry_path):
        registry = AgentRegistry(path=registry_path)
        agent_id = registry.register("alice", "machine")
        handle = open(registry_path, "rb")
        timer = threading.Timer(0.3, handle.close)
        started = time.monotonic()
        timer.start()
        try:
            assert registry.heartbeat(agent_id, status="busy")
            # The replace could only succeed once the reader closed the file.
            assert time.monotonic() - started >= 0.25
        finally:
            timer.cancel()
            timer.join(5)
            handle.close()
        assert registry.get(agent_id).status == "busy"

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows sharing modes")
    def test_read_waits_for_an_exclusive_handle(self, registry_path):
        import ctypes
        from ctypes import wintypes

        registry = AgentRegistry(path=registry_path)
        agent_id = registry.register("alice", "machine")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        generic_read, open_existing, no_sharing = 0x80000000, 3, 0
        handle = kernel32.CreateFileW(
            str(registry_path), generic_read, no_sharing, None, open_existing, 0, None
        )
        assert handle not in (None, wintypes.HANDLE(-1).value), ctypes.get_last_error()
        closed = threading.Event()

        def close():
            if not closed.is_set():
                closed.set()
                kernel32.CloseHandle(handle)

        timer = threading.Timer(0.3, close)
        started = time.monotonic()
        timer.start()
        try:
            assert registry.get(agent_id).name == "alice"
            # The open could only succeed once the exclusive handle closed.
            assert time.monotonic() - started >= 0.25
            assert registry.heartbeat(agent_id)
        finally:
            timer.cancel()
            timer.join(5)
            close()
