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
    try:
        first_failure = f"on {(updated + timedelta(days=PR_MAX_AGE_DAYS + 1)).isoformat()}"
    except OverflowError:
        first_failure = "beyond 9999-12-31"

    message = (
        f"Seed pricing catalog age: {age} days. "
        f"PR freshness CI first fails at age {PR_MAX_AGE_DAYS + 1} {first_failure}."
    )
    if age < 0 or age >= WARNING_AGE_DAYS:
        reason = "The update date is in the future." if age < 0 else "Refresh is due."
        print(f"{message} {reason} Refresh {CATALOG_PATH.as_posix()}.", file=sys.stderr)
        return 1
    print(f"{message} Catalog to refresh: {CATALOG_PATH.as_posix()}.")
    return 0


def main(today: date) -> int:
    try:
        with (ROOT / CATALOG_PATH).open(encoding="utf-8") as catalog:
            updated = date.fromisoformat(json.load(catalog)["_meta"]["updated"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(
            f"Cannot read _meta.updated as an ISO date in {CATALOG_PATH.as_posix()}: {error}",
            file=sys.stderr,
        )
        return 1
    return check_age(updated, today)


if __name__ == "__main__":
    sys.exit(main(datetime.now(timezone.utc).date()))
