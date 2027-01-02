"""Warn before the seed pricing catalog reaches the PR freshness limit."""

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CATALOG_PATH = Path("tokenpak/models/data/seed_catalog.json")
ROOT = Path(__file__).resolve().parents[2]
# Kept in sync with telemetry pricing by the threshold test.
PR_MAX_AGE_DAYS = 90
WARNING_AGE_DAYS = PR_MAX_AGE_DAYS - 14


def check_age(updated: date, today: date) -> int:
    age = (today - updated).days
    if age < 0:
        print(
            f"Seed pricing catalog age: {age} days. PR freshness CI already fails because "
            f"the update date ({updated.isoformat()}) is in the future. "
            f"Correct _meta.updated in {CATALOG_PATH.as_posix()} to the actual update date.",
            file=sys.stderr,
        )
        return 1

    try:
        first_failure = f"on {(updated + timedelta(days=PR_MAX_AGE_DAYS + 1)).isoformat()}"
    except OverflowError:
        first_failure = "beyond 9999-12-31"

    message = (
        f"Seed pricing catalog age: {age} days. "
        f"PR freshness CI first fails at age {PR_MAX_AGE_DAYS + 1} {first_failure}."
    )
    if age >= WARNING_AGE_DAYS:
        print(f"{message} Refresh is due. Refresh {CATALOG_PATH.as_posix()}.", file=sys.stderr)
        return 1
    print(f"{message} Catalog to refresh: {CATALOG_PATH.as_posix()}.")
    return 0


def main(today: date) -> int:
    try:
        with (ROOT / CATALOG_PATH).open(encoding="utf-8") as catalog:
            updated = date.fromisoformat(json.load(catalog)["_meta"]["updated"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            "Cannot read _meta.updated as an ISO date in "
            f"{CATALOG_PATH.as_posix()}: {type(error).__name__}",
            file=sys.stderr,
        )
        return 1
    return check_age(updated, today)


if __name__ == "__main__":
    sys.exit(main(datetime.now(timezone.utc).date()))
