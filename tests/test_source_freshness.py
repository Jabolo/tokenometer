from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest

from tokenometer.aggregate import summarize
from tokenometer.models import UsageEvent, digest
from tokenometer.public import public_snapshot
from tokenometer.source_freshness import check_candidate, main


NOW = "2026-12-26T18:04:19.123456Z"
LIMIT = "2026-12-25T06:04:19.123456Z"
STALE = "2026-12-25T06:04:19.123455Z"
FUTURE = "2026-12-26T18:04:19.123457Z"


def read(cutoff, completed=NOW):
    return {"latest_cutoff": cutoff, "last_successful_cutoff": cutoff,
            "latest_capture_completed_at": completed}


def candidate():
    event = UsageEvent("codex:" + digest("old"), "codex", digest("session"),
                       "2026-10-01T12:00:00Z", 5, 0, 0, 0, 0)
    data = public_snapshot({
        "summary": summarize([event], "UTC"),
        "quality": {"coverage_status": "partial", "conflicted_events": 0},
        "providers": {
            name: {**read("2026-12-26T17:00:00Z", "2026-12-26T17:01:00Z"),
                   "execution_status": "complete", "coverage_status": "partial", "errors": 0}
            for name in ("codex", "antigravity")
        },
    })
    data["generated_at"] = NOW
    return data


class SourceFreshnessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "PRIVATE_CANARY.json"
        self.data = candidate()

    def check(self, **options):
        self.path.write_text(json.dumps(self.data), encoding="utf-8")
        return check_candidate(self.path, now=NOW, **options)

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        return code, json.loads(out.getvalue())

    def test_partial_history_is_separate_from_successful_reads(self):
        self.data["history_audit"] = {
            "codex": {"retained_events_not_in_latest": 1, "retained_tokens_not_in_latest": 5},
            "antigravity": {"retained_events_not_in_latest": 0, "retained_tokens_not_in_latest": 0},
        }
        self.assertEqual(self.check(), {
            "status": "ready", "providers": {"codex": "ready", "antigravity": "ready"},
            "coverage_status": "partial", "historical_account_completeness": "unknown",
            "conflicted_events": 0,
        })

    def test_fresh_export_and_one_fresh_provider_cannot_hide_stale_cutoffs(self):
        for stale in ({"codex"}, {"antigravity"}, {"codex", "antigravity"}):
            with self.subTest(stale=stale):
                for name, provider in self.data["providers"].items():
                    provider.update(read(STALE if name in stale else NOW))
                result = self.check()
                self.assertEqual(result["status"], "blocked")
                self.assertEqual({k for k, v in result["providers"].items() if v == "stale"}, stale)

    def test_inclusive_microsecond_boundaries_and_completion_order(self):
        for cutoff, end, expected in (
            (LIMIT, LIMIT, "ready"), (NOW, NOW, "ready"), (STALE, NOW, "stale"),
            (NOW, FUTURE, "future"), (FUTURE, FUTURE, "future"), (LIMIT, STALE, "invalid_order"),
        ):
            with self.subTest(cutoff=cutoff, end=end):
                self.data["providers"]["codex"].update(read(cutoff, end))
                result = self.check()
                self.assertEqual(result["providers"]["codex"], expected)
                self.assertEqual(result["status"], "ready" if expected == "ready" else "blocked")

    def test_export_cannot_precede_either_completion_or_follow_now(self):
        for name in ("codex", "antigravity"):
            with self.subTest(name=name):
                self.data = candidate()
                self.data["providers"][name].update(read(LIMIT, NOW))
                self.assertEqual(self.check()["status"], "ready")
                self.data["generated_at"] = "2026-12-26T18:04:19.123455Z"
                result = self.check()
                self.assertEqual(result["status"], "blocked")
                self.assertEqual(result["providers"][name], "invalid_order")
        self.data = candidate()
        self.data["generated_at"] = FUTURE
        self.path.write_text(json.dumps(self.data), encoding="utf-8")
        self.assertEqual(self.cli(str(self.path), "--now", NOW), (2, {"status": "invalid"}))

    def test_missing_evidence_and_newer_attempts_never_fall_back_to_success(self):
        for change in (
            {"last_successful_cutoff": None}, {"latest_cutoff": None},
            {"latest_capture_completed_at": None}, {"latest_cutoff": NOW},
            {"last_successful_cutoff": NOW}, {"execution_status": "partial"},
            {"execution_status": "partial", "latest_cutoff": NOW, "latest_capture_completed_at": NOW},
            {"execution_status": "unknown"}, {"execution_status": "unobserved"},
        ):
            with self.subTest(change=change):
                self.data = candidate()
                self.data["providers"]["antigravity"].update(change)
                self.assertEqual(self.check()["status"], "blocked")

    def test_reconciled_source_errors_and_conflicts_independently_block(self):
        self.data["quality"]["conflicted_events"] = 1
        self.assertEqual(self.check()["status"], "blocked")
        self.data["quality"].update(conflicted_events=0, source_errors=1)
        self.data["providers"]["codex"]["source_errors"] = 1
        self.assertEqual(self.check()["status"], "blocked")

    def test_cli_default_override_and_read_only(self):
        self.data["providers"]["antigravity"].update(read(LIMIT))
        expected = self.check()
        before = self.path.read_bytes()
        args = (str(self.path), "--now", NOW.replace("Z", "+00:00"))
        self.assertEqual(self.cli(*args), (0, expected))
        code, result = self.cli(*args, "--max-age-hours", "35")
        self.assertEqual((code, result["status"]), (1, "blocked"))
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_files_and_arguments_do_not_echo_inputs(self):
        path = str(self.path)
        self.assertEqual(self.cli(path, "--now", NOW), (2, {"status": "invalid"}))
        self.check()
        for args in ((), (path,), ("--now", NOW),
                     (path, "--now", NOW, "--PRIVATE_CANARY"),
                     (path, "--now", "PRIVATE_CANARY"), (path, "--now", NOW[:-1]),
                     (path, "--now", NOW[:-1] + "+01:00"), (path, "--now", NOW[:-1] + "1Z")):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args), (2, {"status": "invalid"}))
        for age in ("0", "-1", "1.5", "PRIVATE_CANARY", "9" * 100):
            with self.subTest(age=age):
                self.assertEqual(self.cli(path, "--now", NOW, "--max-age-hours", age),
                                 (2, {"status": "invalid"}))
        valid = json.dumps(self.data)
        for raw in ('{"schema_version":1,' + valid[1:], '{"PRIVATE_CANARY":0,' + valid[1:],
                    "PRIVATE_CANARY", "[" * 2000, json.dumps({**self.data, "events": 2})):
            self.path.write_text(raw, encoding="utf-8")
            self.assertEqual(self.cli(path, "--now", NOW), (2, {"status": "invalid"}))
