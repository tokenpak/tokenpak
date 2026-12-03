# TokenPak contribution instructions

Before every push, run `python scripts/ci_ruff.py` from the repository root and resolve any failures. This command runs CI’s Ruff formatting and lint checks with the version pinned by CI. Use `python3` if that is how Python is installed. On systems with Make, `make pre-push-ruff` runs the same checks.
