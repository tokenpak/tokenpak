# SPDX-License-Identifier: Apache-2.0
"""Fail when a required protocol validator case does not run and pass.

The cases in ``test_protocol_validation.py`` were once skipped as a whole by a
module-level ``importorskip``, and the run still looked green. This gate runs
``tests/protocol`` the way CI selects tests and requires a passed call phase for
each case below. A skip, a deselection, a rename, an ignored file, a body that
never runs or a failure hidden by xfail leaves a case without one. The gate
lives outside ``tests/protocol`` so that ignoring that folder, or a
``collect_ignore`` in it, does not remove the gate too.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CASES_FILE = "tests/protocol/test_protocol_validation.py"
CI_MARKERS = "not integration and not chaos and not slow and not needs_fast_host"
NESTED_TIMEOUT = 180  # The whole folder takes more than a minute on a busy computer.
# Longer than the nested run, so that its own limit is the one that reports.
pytestmark = pytest.mark.timeout(NESTED_TIMEOUT + 30)

# Runs pytest and records each test whose body ran and passed.
RECORD_PASSED_CALLS = """
import sys, pytest

class Record:
    def pytest_runtest_logreport(self, report):
        if report.when == "call" and report.passed:
            with open(sys.argv[1], "a", encoding="utf-8") as out:
                out.write(report.nodeid + "\\n")

sys.exit(pytest.main(sys.argv[2:], plugins=[Record()]))
"""

# The 55 protocol validator cases that must pass on every run.
REQUIRED_CASES: tuple[str, ...] = (
    # TestValidPacks (11)
    "TestValidPacks::test_minimal_pack_is_valid",
    "TestValidPacks::test_minimal_pack_has_no_errors",
    "TestValidPacks::test_version_1_0_accepted",
    "TestValidPacks::test_all_block_types_accepted",
    "TestValidPacks::test_all_priority_values_accepted",
    "TestValidPacks::test_all_trust_levels_accepted",
    "TestValidPacks::test_optional_sections_can_be_omitted",
    "TestValidPacks::test_full_pack_with_all_sections_is_valid",
    "TestValidPacks::test_block_id_with_hyphens_and_dots_accepted",
    "TestValidPacks::test_quality_score_zero_accepted",
    "TestValidPacks::test_quality_score_one_accepted",
    # TestInvalidPacks (19)
    "TestInvalidPacks::test_missing_header_is_invalid",
    "TestInvalidPacks::test_bad_major_version_is_invalid",
    "TestInvalidPacks::test_empty_blocks_is_invalid",
    "TestInvalidPacks::test_unknown_block_type_is_invalid",
    "TestInvalidPacks::test_duplicate_block_ids_is_invalid",
    "TestInvalidPacks::test_missing_metadata_is_invalid",
    "TestInvalidPacks::test_missing_task_in_metadata_is_invalid",
    "TestInvalidPacks::test_missing_source_in_metadata_is_invalid",
    "TestInvalidPacks::test_missing_header_id_is_invalid",
    "TestInvalidPacks::test_missing_header_created_is_invalid",
    "TestInvalidPacks::test_block_missing_content_is_invalid",
    "TestInvalidPacks::test_block_missing_id_is_invalid",
    "TestInvalidPacks::test_invalid_priority_is_invalid",
    "TestInvalidPacks::test_quality_out_of_range_is_invalid",
    "TestInvalidPacks::test_invalid_created_timestamp_is_invalid",
    "TestInvalidPacks::test_invalid_compaction_mode_is_invalid",
    "TestInvalidPacks::test_unknown_trust_level_is_invalid",
    "TestInvalidPacks::test_nonexistent_file_returns_error",
    "TestInvalidPacks::test_invalid_json_file_returns_error",
    # TestWarnings (4)
    "TestWarnings::test_past_expires_generates_warning",
    "TestWarnings::test_per_block_max_exceeds_total_generates_warning",
    "TestWarnings::test_unknown_minor_version_generates_warning",
    "TestWarnings::test_duplicate_tags_generate_warning",
    # TestVerboseHints (3)
    "TestVerboseHints::test_verbose_flags_missing_target",
    "TestVerboseHints::test_verbose_flags_missing_instructions_block",
    "TestVerboseHints::test_verbose_does_not_introduce_errors",
    # TestExampleFiles (15 = 3 checks x 5 required examples)
    "TestExampleFiles::test_example_file_is_valid[minimal.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid[full.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid[agent_handoff.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid[mcp_enabled.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid[rag_retrieval.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid_json[minimal.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid_json[full.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid_json[agent_handoff.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid_json[mcp_enabled.tokenpak.json]",
    "TestExampleFiles::test_example_file_is_valid_json[rag_retrieval.tokenpak.json]",
    "TestExampleFiles::test_example_file_has_required_sections[minimal.tokenpak.json]",
    "TestExampleFiles::test_example_file_has_required_sections[full.tokenpak.json]",
    "TestExampleFiles::test_example_file_has_required_sections[agent_handoff.tokenpak.json]",
    "TestExampleFiles::test_example_file_has_required_sections[mcp_enabled.tokenpak.json]",
    "TestExampleFiles::test_example_file_has_required_sections[rag_retrieval.tokenpak.json]",
    # TestSchemaFile (3)
    "TestSchemaFile::test_schema_file_exists",
    "TestSchemaFile::test_schema_file_is_valid_json",
    "TestSchemaFile::test_schema_has_required_fields",
)

assert len(REQUIRED_CASES) == 55
assert len(set(REQUIRED_CASES)) == 55


def _without_basetemp(addopts: str) -> str:
    """Drop ``--basetemp``: pytest rejects one that is a parent of the tree it runs in."""
    kept: list[str] = []
    args = iter(shlex.split(addopts))
    for arg in args:
        if arg == "--basetemp":
            next(args, None)
        elif not arg.startswith("--basetemp="):
            kept.append(arg)
    return shlex.join(kept)


# Limit: a collection hook in tests/protocol/conftest.py can drop this gate from a broad
# run such as ci.yml's; a run of tests/ci alone still catches it.
def assert_required_cases_pass(root: Path, work: Path, addopts: str | None = None) -> None:
    """Run ``root``'s protocol tests and require a pass for every case above."""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    if addopts is not None:
        env["PYTEST_ADDOPTS"] = addopts
    env["PYTEST_ADDOPTS"] = _without_basetemp(env.get("PYTEST_ADDOPTS", ""))
    work.mkdir(parents=True, exist_ok=True)
    record = work / "passed.txt"
    # The directory, not the file: naming the file would bypass ``collect_ignore``.
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            RECORD_PASSED_CALLS,
            str(record),
            "tests/protocol",
            "-q",
            "--runxfail",  # an xfail marker must not hide a failing case
            # Its own folder: a basetemp inherited from the outer run would be cleared.
            f"--basetemp={work / 'basetemp'}",
            "-m",
            CI_MARKERS,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=NESTED_TIMEOUT,
    )
    passed = set(record.read_text(encoding="utf-8").splitlines()) if record.is_file() else set()
    missing = [case for case in REQUIRED_CASES if f"{CASES_FILE}::{case}" not in passed]
    assert not missing, (
        f"{len(missing)} required case(s) did not pass: {missing[:5]}\n{proc.stdout[-3000:]}"
    )
    assert proc.returncode == 0, f"protocol tests failed:\n{proc.stdout[-3000:]}"


def test_every_required_validator_case_passes(tmp_path: Path) -> None:
    assert len(set(REQUIRED_CASES)) == 55
    assert_required_cases_pass(REPO_ROOT, tmp_path / "run")


def test_public_validator_names_are_the_core_objects() -> None:
    import tokenpak.core.validator as core
    import tokenpak.validator as public

    defined_in_core = {
        name
        for name, value in vars(core).items()
        if not name.startswith("_")
        and (name.isupper() or getattr(value, "__module__", None) == core.__name__)
    }
    assert set(public.__all__) == defined_in_core
    for name in public.__all__:
        assert getattr(public, name) is getattr(core, name)


# Each way of losing coverage, applied to a copy of the tests. The gate must fail.


def _copy_protocol_tests(root: Path) -> Path:
    (root / "tests" / "protocol").mkdir(parents=True)
    shutil.copy(REPO_ROOT / CASES_FILE, root / CASES_FILE)
    shutil.copytree(
        REPO_ROOT / "examples", root / "examples", ignore=shutil.ignore_patterns("*.py")
    )
    shutil.copytree(REPO_ROOT / "schemas", root / "schemas")
    (root / "pytest.ini").write_text("[pytest]\nmarkers =\n    slow: slow\n", encoding="utf-8")
    return root


def _edit(root: Path, old: str, new: str) -> None:
    path = root / CASES_FILE
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


_FIRST_CASE = "    def test_minimal_pack_is_valid("
_IMPORT = "import pytest\n"

DEFEATS = {
    "module-importorskip": lambda r: _edit(
        r, _IMPORT, _IMPORT + 'pytest.importorskip("tokenpak._absent_module")\n'
    ),
    "skip-marker": lambda r: _edit(r, _FIRST_CASE, "    @pytest.mark.skip\n" + _FIRST_CASE),
    "xfail-hiding-a-failure": lambda r: (
        _edit(r, _FIRST_CASE, "    @pytest.mark.xfail\n" + _FIRST_CASE),
        _edit(r, "assert result.valid", "assert not result.valid"),
    ),
    "deselected-by-marker": lambda r: _edit(
        r, _FIRST_CASE, "    @pytest.mark.slow\n" + _FIRST_CASE
    ),
    "renamed-case": lambda r: _edit(r, _FIRST_CASE, "    def unused_minimal_pack("),
    "conftest-collect-ignore": lambda r: (r / "tests/protocol/conftest.py").write_text(
        'collect_ignore = ["test_protocol_validation.py", "test_validator_coverage_gate.py"]\n',
        encoding="utf-8",
    ),
    "missing-example": lambda r: (r / "examples/full.tokenpak.json").unlink(),
    "missing-schema": lambda r: (r / "schemas/tokenpak-v1.0.json").unlink(),
}


def test_gate_passes_on_an_unchanged_copy(tmp_path: Path) -> None:
    root = _copy_protocol_tests(tmp_path / "repo")
    assert_required_cases_pass(root, tmp_path / "run")


@pytest.mark.parametrize("defeat", DEFEATS)
def test_gate_fails_when_coverage_is_lost(tmp_path: Path, defeat: str) -> None:
    root = _copy_protocol_tests(tmp_path / "repo")
    DEFEATS[defeat](root)
    with pytest.raises(AssertionError, match="did not pass"):
        assert_required_cases_pass(root, tmp_path / "run")


@pytest.mark.parametrize(
    "addopts", ["-k 'not test_minimal_pack_is_valid'", "--setup-only", "--setup-plan"]
)
def test_gate_fails_when_addopts_stops_a_case(tmp_path: Path, addopts: str) -> None:
    root = _copy_protocol_tests(tmp_path / "repo")
    with pytest.raises(AssertionError, match="did not pass"):
        assert_required_cases_pass(root, tmp_path / "run", addopts=addopts)


@pytest.mark.parametrize("option", ["--basetemp={}", "--basetemp {}"])
def test_gate_leaves_an_inherited_basetemp_alone(tmp_path: Path, option: str) -> None:
    # A parent of the copied tree, as when the outer run sets the option.
    outer = tmp_path / "outer"
    root = _copy_protocol_tests(outer / "repo")
    (outer / "kept").touch()
    addopts = option.format(shlex.quote(outer.as_posix()))
    assert_required_cases_pass(root, outer / "run", addopts=addopts)
    assert (outer / "kept").is_file()
