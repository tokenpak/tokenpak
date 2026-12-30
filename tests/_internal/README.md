# `tests/_internal/` — tests outside a default run

A default run (`pytest`, `pytest tests/`) does not collect this folder: `pyproject.toml` names it in `[tool.pytest.ini_options].norecursedirs`. A run that names the folder or its files collects them, for example a run over a list of all test files:

```bash
pytest tests/_internal/ -q
```

The tests need no package beyond the open-source one. They were written for `tokenpak._internal.config`, which is gone. Its switches are in `tokenpak.core.config`, and the tests use that module.

| File | Purpose |
|---|---|
| `test_stats_footer.py` | Text of the stats footer, and its switch |
| `test_metrics_reporter.py` | Anonymous metrics: record, store, upload, and the opt-in switch |
| `cli/test_metrics_mode_fields.py` | The profile and the consumption mode in the anonymous metrics |

Do not import `tokenpak._internal` here: the open-source package does not have it.
