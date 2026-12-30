import os
import shutil
import subprocess
import sys
from pathlib import Path


def test_config_isolation_between_tests(tmp_path):
    tests_dir = Path(__file__).resolve().parents[1]
    shutil.copyfile(tests_dir / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_config.py").write_text(
        """
import os
import sys

import pytest

_INHERITED_OVERRIDE_AT_COLLECTION = "TOKENPAK_CONFIG" in os.environ


@pytest.fixture
def config_loader():
    from tokenpak.core import config_loader

    return config_loader


def test_no_inherited_override():
    assert not _INHERITED_OVERRIDE_AT_COLLECTION
    assert "TOKENPAK_CONFIG" not in os.environ


def test_loader_is_not_imported():
    assert "tokenpak.core.config_loader" not in sys.modules


def test_load_first_config(tmp_path, config_loader):
    path = tmp_path / "config.yaml"
    path.write_text("value: first", encoding="utf-8")
    os.environ["TOKENPAK_CONFIG"] = str(path)
    assert config_loader.load_config() == {"value": "first"}


def test_no_leaked_override():
    assert "TOKENPAK_CONFIG" not in os.environ


def test_load_second_config(tmp_path, monkeypatch, config_loader):
    path = tmp_path / "config.yaml"
    path.write_text("value: second", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    assert config_loader.load_config() == {"value": "second"}
    assert config_loader.config_load_error() is None


def test_load_invalid_config(tmp_path, config_loader):
    path = tmp_path / "config.yaml"
    path.write_text("value: [", encoding="utf-8")
    assert config_loader.load_config(str(path)) == {}
    assert config_loader.config_load_error()[0] == path


def test_no_stale_error(config_loader):
    assert config_loader.config_load_error() is None


def test_leave_variables(monkeypatch):
    monkeypatch.delenv("TOKENPAK_PROFILE", raising=False)
    os.environ["TOKENPAK_PROFILE"] = "aggressive"  # As `tokenpak serve --profile` does.


def test_no_leaked_variables():
    assert "TOKENPAK_PROFILE" not in os.environ


@pytest.fixture(scope="class")
def config_override(tmp_path_factory):
    path = tmp_path_factory.mktemp("override") / "config.yaml"
    path.write_text("value: shared", encoding="utf-8")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TOKENPAK_CONFIG", str(path))
        yield str(path)


class TestSharedOverride:
    def test_can_change_override(self, config_override, config_loader):
        assert os.environ["TOKENPAK_CONFIG"] == config_override
        assert config_loader.load_config() == {"value": "shared"}
        os.environ.pop("TOKENPAK_CONFIG")

    def test_override_restored(self, config_override, config_loader):
        assert os.environ["TOKENPAK_CONFIG"] == config_override
        assert config_loader.load_config() == {"value": "shared"}
""",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(tests_dir.parent),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "TOKENPAK_CONFIG": str(tmp_path / "inherited.yaml"),
    }
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    # Explicit node IDs fix the order of the producer and consumer tests.
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "test_config.py::test_no_inherited_override",
            "test_config.py::test_loader_is_not_imported",
            "test_config.py::test_load_first_config",
            "test_config.py::test_no_leaked_override",
            "test_config.py::test_load_second_config",
            "test_config.py::test_load_invalid_config",
            "test_config.py::test_no_stale_error",
            "test_config.py::test_leave_variables",
            "test_config.py::test_no_leaked_variables",
            "test_config.py::TestSharedOverride::test_can_change_override",
            "test_config.py::TestSharedOverride::test_override_restored",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
