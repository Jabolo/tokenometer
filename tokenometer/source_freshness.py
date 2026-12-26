"""Offline token-source readiness. Exit 0 ready, 1 blocked, 2 invalid input."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta
import json
from pathlib import Path
import re

from .release_guard import validate_aggregate_file

DEFAULT_MAX_AGE_HOURS = 36


def _utc_now(value: str) -> datetime:
    # Reject precision beyond datetime's resolution instead of truncating it.
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|\+00:00)", value, re.ASCII):
        raise ValueError("Expected a UTC timestamp")
    fmt = "%Y-%m-%dT%H:%M:%S" + (".%f" if "." in value else "")
    return datetime.strptime(value, fmt + "%z")


def _read_status(provider: dict, now: datetime, max_age: timedelta, generated: datetime) -> str:
    if provider["source_errors"]:
        return "source_errors"
    if provider["execution_status"] != "complete":
        return "incomplete"
    success = provider["last_successful_cutoff"]
    latest = provider["latest_cutoff"]
    completed = provider["latest_capture_completed_at"]
    if not success or not latest or not completed:
        return "missing_read"
    if latest != success:  # The release guard requires canonical UTC strings.
        return "cutoff_mismatch"
    cutoff = datetime.fromisoformat(success.replace("Z", "+00:00"))
    end = datetime.fromisoformat(completed.replace("Z", "+00:00"))
    if cutoff > now or end > now:
        return "future"
    if end < cutoff or end > generated:
        return "invalid_order"
    if now - cutoff > max_age:
        return "stale"
    return "ready"


def check_candidate(path: str | Path, *, now: str, max_age_hours: int = DEFAULT_MAX_AGE_HOURS) -> dict:
    """Require both latest successful reads, from cutoff through completion, in the closed window."""
    instant = _utc_now(now)
    if type(max_age_hours) is not int or max_age_hours <= 0:
        raise ValueError("Expected a positive integer age")
    max_age = timedelta(hours=max_age_hours)
    candidate = validate_aggregate_file(path)
    generated = datetime.fromisoformat(candidate["generated_at"].replace("Z", "+00:00"))
    if generated > instant:
        raise ValueError("Report generated in the future")
    providers = {name: _read_status(provider, instant, max_age, generated)
                 for name, provider in candidate["providers"].items()}
    quality = candidate["quality"]
    ready = not quality["conflicted_events"] and all(s == "ready" for s in providers.values())
    return {
        "status": "ready" if ready else "blocked",
        "providers": providers,
        "conflicted_events": quality["conflicted_events"],
        "coverage_status": quality["coverage_status"],
        "historical_account_completeness": quality["historical_account_completeness"],
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # argparse's default diagnostics can echo private paths or values.
        raise ValueError("Invalid arguments")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("candidate", help="public aggregate JSON file")
    parser.add_argument("--now", required=True, help="UTC instant, e.g. 2026-12-26T18:04:19Z")
    parser.add_argument("--max-age-hours", type=int, default=DEFAULT_MAX_AGE_HOURS,
                        help="positive whole hours (default: %(default)s)")
    try:
        args = parser.parse_args(argv)
        result = check_candidate(args.candidate, now=args.now, max_age_hours=args.max_age_hours)
    except (ValueError, OSError, OverflowError, RecursionError):
        print('{"status":"invalid"}')
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
