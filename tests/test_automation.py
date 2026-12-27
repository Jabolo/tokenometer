from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timezone
import os
from pathlib import Path
import plistlib
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from tokenometer import automation


def aggregate(generated_at="2026-10-22T09:15:00Z", total=1):
    totals = {"fresh_input": total, "cache_read": 0, "cache_write": 0,
              "output": 0, "total": total}
    zero_totals = {"fresh_input": 0, "cache_read": 0, "cache_write": 0,
                   "output": 0, "total": 0}
    return {
        "schema_version": 1,
        "artifact": "tokenometer.public.aggregate.v1",
        "title": "AI mileage",
        "generated_at": generated_at,
        "timezone": "Europe/Warsaw",
        "totals": totals,
        "events": 1,
        "first_recorded_date": "2026-10-22",
        "last_recorded_date": "2026-10-22",
        "recorded_active_days": 1,
        "providers": {
            "codex": {
                "label": "Codex", "totals": totals, "events": 1,
                "undated_events": 0,
                "latest_cutoff": "2026-10-22T09:15:00Z",
                "latest_capture_completed_at": "2026-10-22T09:16:00Z",
                "last_successful_cutoff": "2026-10-22T09:15:00Z",
                "execution_status": "complete", "coverage_status": "qualified",
                "source_errors": 0,
            },
            "antigravity": {
                "label": "Antigravity", "totals": zero_totals, "events": 0,
                "undated_events": 0, "latest_cutoff": None,
                "latest_capture_completed_at": None, "last_successful_cutoff": None,
                "execution_status": "unobserved", "coverage_status": "unobserved",
                "source_errors": 0,
            },
        },
        "daily": [{"date": "2026-10-22", "platform": "codex", "events": 1, **totals}],
        "quality": {
            "coverage_status": "partial", "historical_account_completeness": "unknown",
            "conflicted_events": 0, "undated_events": 0,
            "undated_totals": zero_totals, "dated_totals": totals,
            "source_errors": 0,
            "note": "Recorded local history. Some history may be missing. Reused context is included; reasoning is part of output.",
        },
    }


def empty_aggregate(*, failed=False):
    value = aggregate(total=0)
    zero_totals = {"fresh_input": 0, "cache_read": 0, "cache_write": 0,
                   "output": 0, "total": 0}
    value["events"] = 0
    value["first_recorded_date"] = None
    value["last_recorded_date"] = None
    value["recorded_active_days"] = 0
    value["totals"] = dict(zero_totals)
    value["daily"] = []
    for provider in value["providers"].values():
        provider["totals"] = dict(zero_totals)
        provider["events"] = 0
    value["providers"]["codex"]["execution_status"] = "complete"
    value["providers"]["codex"]["coverage_status"] = "qualified"
    value["quality"].update({
        "coverage_status": "partial", "conflicted_events": 0, "undated_events": 0,
        "undated_totals": dict(zero_totals), "dated_totals": dict(zero_totals),
        "source_errors": 0,
    })
    if failed:
        value["providers"]["codex"]["execution_status"] = "partial"
        value["providers"]["codex"]["coverage_status"] = "partial"
        value["providers"]["codex"]["source_errors"] = 1
        value["quality"]["source_errors"] = 1
    return value


def committed_git(args, root):
    """Simulate the immutable index blob and the exact revision sent to origin."""
    if args[:2] == ["rev-parse", "--verify"]:
        return "a" * 40 if args[2] == "HEAD" else "b" * 40
    if args[:1] == ["cat-file"]:
        data = (root / "web/data.json").read_bytes()
        return str(len(data)) if args[1] == "-s" else data.decode()
    return ""


class AutomationTests(unittest.TestCase):
    def _private_config(self, root: Path) -> tuple[Path, dict]:
        project = root / "tokenometer"
        local = project / ".local"
        local.mkdir(parents=True, mode=0o700)
        os.chmod(local, 0o700)
        private = local / "daily-refresh"
        config_path = local / "daily-refresh.json"
        raw = {
            "schema_version": 1,
            "project_dir": str(project),
            "repo_url": "https://github.com/Jabolo/tokenometer.git",
            "branch": "main",
            "private_dir": str(private),
            "runs_dir": str(local / "runs"),
            "ledger_path": str(local / "ledger" / "usage.sqlite3"),
            "source_config": None,
            "timezone": "Europe/Warsaw",
            "max_runtime_seconds": 3600,
            "python_executable": sys.executable,
            "git_identity": {"name": "Daily Refresh",
                             "email": "12345+jabolo@" + "users." + "noreply.github.com"},
            "deployment": {"mode": "github_actions_pages"},
        }
        config_path.write_text(json.dumps(raw), encoding="utf-8")
        os.chmod(config_path, 0o600)
        return config_path, raw

    def _seed_state(self, config_path: Path, state: dict) -> Path:
        config = automation.load_config(config_path)
        automation._secure_directory(config["private_dir"], create=True)
        automation._secure_directory(config["private_dir"] / "logs", create=True)
        state_path = config["private_dir"] / "state.json"
        state_path.write_text(json.dumps(state), encoding="utf-8")
        os.chmod(state_path, 0o600)
        return state_path

    @staticmethod
    def _modern_state(local_day: str, status: str, attempt_count: int = 1, *,
                      started_at: str | None = "2026-10-23T07:00:00Z",
                      completed_at: str | None = "2026-10-23T07:10:00Z",
                      next_retry_at: str | None = None,
                      failure_reason: str | None = None) -> dict:
        return {"last_attempt_local_date": local_day, "last_status": status,
                "attempt_count": attempt_count, "started_at": started_at,
                "completed_at": completed_at, "next_retry_at": next_retry_at,
                "failure_reason": failure_reason}

    def test_url_credentials_are_rejected_before_any_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            path, raw = self._private_config(Path(tmp))
            raw["repo_url"] = "https://token@example.com/Jabolo/tokenometer.git"
            path.write_text(json.dumps(raw), encoding="utf-8")
            os.chmod(path, 0o600)
            with self.assertRaises(automation.AutomationError) as raised:
                automation.load_config(path)
            self.assertEqual(raised.exception.code, "invalid_config")

    def test_daily_state_prevents_launch_at_load_and_calendar_double_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            now = datetime(2026, 10, 22, 7, 15, tzinfo=timezone.utc)
            with patch.object(automation, "_perform_attempt", return_value={"status": "published"}) as run:
                first = automation.run_automation(config_path, now=now)
                second = automation.run_automation(config_path, now=now)
            self.assertEqual(first["status"], "published")
            self.assertEqual(second, {"status": "already_attempted", "local_date": "2026-10-22"})
            self.assertEqual(run.call_count, 1)
            self.assertEqual((Path(tmp) / "tokenometer/.local/daily-refresh/state.json").stat().st_mode & 0o777, 0o600)

    def test_legacy_interrupted_state_is_cooled_down_but_manual_retry_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            state_path = self._seed_state(config_path, {
                "last_attempt_local_date": "2026-10-23", "last_status": "interrupted"})
            now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
            with patch.object(automation, "_perform_attempt") as run:
                result = automation.run_automation(config_path, now=now)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "retry_cooldown")
            self.assertEqual(state["attempt_count"], 1)
            self.assertEqual(state["last_status"], "interrupted")
            self.assertEqual(state["failure_reason"], "legacy_outcome_unknown")
            self.assertEqual(state["next_retry_at"], "2026-10-23T07:35:00Z")
            run.assert_not_called()

            with patch.object(automation, "_perform_attempt") as run:
                result = automation.run_automation(config_path, now=now)
            self.assertEqual(result["status"], "retry_cooldown")
            run.assert_not_called()

            with patch.object(automation, "_perform_attempt", return_value={"status": "published"}) as run:
                result = automation.run_automation(config_path, now=now, retry_now=True)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "published")
            self.assertEqual(state["attempt_count"], 2)
            self.assertEqual(state["started_at"], "2026-10-23T07:20:00Z")
            self.assertEqual(state["completed_at"], "2026-10-23T07:20:00Z")
            self.assertIsNone(state["next_retry_at"])
            run.assert_called_once()

    def test_daily_attempt_cap_and_success_guard_cannot_be_bypassed(self):
        now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            self._seed_state(config_path, self._modern_state(
                "2026-10-23", "failed", 3, next_retry_at=None, failure_reason="refresh_failed"))
            with patch.object(automation, "_perform_attempt") as run:
                result = automation.run_automation(config_path, now=now, retry_now=True)
            self.assertEqual(result["status"], "attempt_limit_reached")
            run.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            self._seed_state(config_path, self._modern_state("2026-10-23", "published"))
            with patch.object(automation, "_perform_attempt") as run:
                result = automation.run_automation(config_path, now=now, retry_now=True)
            self.assertEqual(result, {"status": "already_attempted", "local_date": "2026-10-23"})
            run.assert_not_called()

    def test_cooldown_applies_unless_manual_retry_flag_is_set(self):
        now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
        stored = self._modern_state("2026-10-23", "failed", 1,
                                    next_retry_at="2026-10-23T07:25:00Z",
                                    failure_reason="refresh_failed")
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            self._seed_state(config_path, stored)
            with patch.object(automation, "_perform_attempt") as run:
                result = automation.run_automation(config_path, now=now)
            self.assertEqual(result["status"], "retry_cooldown")
            run.assert_not_called()

            with patch.object(automation, "_perform_attempt", return_value={"status": "published"}) as run:
                result = automation.run_automation(config_path, now=now, retry_now=True)
            self.assertEqual(result["status"], "published")
            run.assert_called_once()

    def test_stale_running_marker_is_recovered_under_lock_and_manual_retry_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            state_path = self._seed_state(config_path, self._modern_state(
                "2026-10-23", "running", 1, started_at="2026-10-23T06:50:00Z",
                completed_at=None, failure_reason=None))
            now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
            with patch.object(automation, "_perform_attempt", return_value={"status": "unchanged"}) as run:
                result = automation.run_automation(config_path, now=now, retry_now=True)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            log_files = list((state_path.parent / "logs").glob("*.log"))
            self.assertEqual(result["status"], "unchanged")
            self.assertEqual(state["attempt_count"], 2)
            self.assertEqual(state["last_status"], "unchanged")
            self.assertEqual(len(log_files), 1)
            self.assertIn('"status": "stale_running_recovered"', log_files[0].read_text())
            run.assert_called_once()

    def test_stale_running_at_attempt_cap_remains_valid_on_consecutive_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            state_path = self._seed_state(config_path, self._modern_state(
                "2026-10-23", "running", 3, started_at="2026-10-23T06:50:00Z",
                completed_at=None, failure_reason=None))
            now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
            with patch.object(automation, "_perform_attempt") as run:
                first = automation.run_automation(config_path, now=now)
                state_after_first = json.loads(state_path.read_text(encoding="utf-8"))
                second = automation.run_automation(config_path, now=now)
            state_after_second = json.loads(state_path.read_text(encoding="utf-8"))

            expected = {"status": "attempt_limit_reached", "local_date": "2026-10-23",
                        "attempt_count": 3}
            self.assertEqual(first, expected)
            self.assertEqual(second, expected)
            self.assertEqual(state_after_first["last_status"], "interrupted")
            self.assertEqual(state_after_first["failure_reason"], "stale_running")
            self.assertEqual(state_after_first["next_retry_at"], None)
            self.assertEqual(state_after_second, state_after_first)
            run.assert_not_called()

    def test_next_local_day_resets_attempt_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            self._seed_state(config_path, self._modern_state(
                "2026-10-22", "failed", 3, next_retry_at=None, failure_reason="refresh_failed"))
            now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
            with patch.object(automation, "_perform_attempt", return_value={"status": "published"}) as run:
                result = automation.run_automation(config_path, now=now)
            state_path = Path(tmp) / "tokenometer/.local/daily-refresh/state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "published")
            self.assertEqual(state["attempt_count"], 1)
            run.assert_called_once()

    def test_automatic_run_before_due_is_noop_and_dry_run_stays_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            now = datetime(2026, 10, 23, 7, 14, tzinfo=timezone.utc)
            with patch.object(automation, "_perform_attempt") as run:
                result = automation.run_automation(config_path, now=now)
                dry_run = automation.run_automation(config_path, now=now, dry_run=True)
            self.assertEqual(result, {"status": "before_due", "local_date": "2026-10-23"})
            self.assertEqual(dry_run["status"], "dry_run")
            run.assert_not_called()
            self.assertFalse((Path(tmp) / "tokenometer/.local/daily-refresh").exists())

    def test_corrupt_attempt_count_fails_closed(self):
        now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
        for invalid_count in (0, True, 4, "2"):
            with self.subTest(invalid_count=invalid_count), tempfile.TemporaryDirectory() as tmp:
                config_path, _raw = self._private_config(Path(tmp))
                self._seed_state(config_path, self._modern_state(
                    "2026-10-23", "failed", invalid_count,
                    next_retry_at="2026-10-23T07:25:00Z", failure_reason="refresh_failed"))
                with patch.object(automation, "_perform_attempt") as run:
                    with self.assertRaises(automation.AutomationError) as raised:
                        automation.run_automation(config_path, now=now, retry_now=True)
                self.assertEqual(raised.exception.code, "state_invalid")
                run.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            self._seed_state(config_path, {
                "last_attempt_local_date": "2026-10-24", "last_status": "failed",
                "attempt_count": 1})
            with patch.object(automation, "_perform_attempt") as run:
                with self.assertRaises(automation.AutomationError) as raised:
                    automation.run_automation(
                        config_path, now=datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc),
                        retry_now=True)
            self.assertEqual(raised.exception.code, "state_invalid")
            run.assert_not_called()

    def test_nonempty_state_without_local_date_fails_closed_but_empty_state_is_fresh(self):
        now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
        malformed_states = (
            {"last_status": "failed", "attempt_count": 3},
            {"last_attempt_local_date": None, "last_status": "failed", "attempt_count": 3},
            {"last_attempt_local_date": "20261023", "last_status": "interrupted"},
        )
        for malformed in malformed_states:
            with self.subTest(malformed=malformed), tempfile.TemporaryDirectory() as tmp:
                config_path, _raw = self._private_config(Path(tmp))
                self._seed_state(config_path, malformed)
                with patch.object(automation, "_perform_attempt") as run:
                    with self.assertRaises(automation.AutomationError) as raised:
                        automation.run_automation(config_path, now=now, retry_now=True)
                self.assertEqual(raised.exception.code, "state_invalid")
                run.assert_not_called()

        missing_count = self._modern_state(
            "2026-10-23", "failed", 1, next_retry_at="2026-10-23T07:25:00Z",
            failure_reason="refresh_failed")
        del missing_count["attempt_count"]
        incomplete_failed_states = [missing_count]
        missing_retry = self._modern_state(
            "2026-10-23", "failed", 1, next_retry_at=None, failure_reason="refresh_failed")
        missing_retry.pop("next_retry_at")
        incomplete_failed_states.append(missing_retry)
        incomplete_failed_states.append(self._modern_state(
            "2026-10-23", "failed", 1, next_retry_at=None, failure_reason="refresh_failed"))
        missing_started = self._modern_state(
            "2026-10-23", "failed", 1, next_retry_at="2026-10-23T07:25:00Z",
            failure_reason="refresh_failed")
        missing_started.pop("started_at")
        incomplete_failed_states.append(missing_started)
        missing_completion = self._modern_state(
            "2026-10-23", "failed", 1, completed_at=None,
            next_retry_at="2026-10-23T07:25:00Z", failure_reason="refresh_failed")
        incomplete_failed_states.append(missing_completion)
        capped_with_retry = self._modern_state(
            "2026-10-23", "failed", 3, next_retry_at="2026-10-23T07:25:00Z",
            failure_reason="refresh_failed")
        incomplete_failed_states.append(capped_with_retry)
        for malformed in incomplete_failed_states:
            with self.subTest(malformed=malformed), tempfile.TemporaryDirectory() as tmp:
                config_path, _raw = self._private_config(Path(tmp))
                self._seed_state(config_path, malformed)
                with patch.object(automation, "_perform_attempt") as run:
                    with self.assertRaises(automation.AutomationError) as raised:
                        automation.run_automation(config_path, now=now, retry_now=True)
                self.assertEqual(raised.exception.code, "state_invalid")
                run.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            state_path = self._seed_state(config_path, {})
            with patch.object(automation, "_perform_attempt", return_value={"status": "published"}) as run:
                result = automation.run_automation(config_path, now=now)
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "published")
            self.assertEqual(state["attempt_count"], 1)
            run.assert_called_once()

    def test_failure_categories_are_private_and_preserve_safe_exit_diagnostics(self):
        failures = [
            (automation.AutomationError("refresh_failed"), "failed", "refresh_failed"),
            (automation._SignalTermination(signal.SIGTERM), "interrupted", "sigterm"),
            (SystemExit(143), "interrupted", "system_exit_code_143"),
            (SystemExit(7), "interrupted", "system_exit_code_7"),
            (KeyboardInterrupt(), "interrupted", "keyboard_interrupt"),
            (ValueError("PRIVATE_TOKEN"), "failed", "unexpected_valueerror"),
        ]
        now = datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc)
        for failure, status, reason in failures:
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as tmp:
                config_path, _raw = self._private_config(Path(tmp))
                with patch.object(automation, "_perform_attempt", side_effect=failure):
                    with self.assertRaises(type(failure)):
                        automation.run_automation(config_path, now=now)
                state_path = Path(tmp) / "tokenometer/.local/daily-refresh/state.json"
                state = json.loads(state_path.read_text(encoding="utf-8"))
                log = next((state_path.parent / "logs").glob("*.log")).read_text()
                self.assertEqual(state["last_status"], status)
                self.assertEqual(state["failure_reason"], reason)
                self.assertEqual(state["completed_at"], "2026-10-23T07:20:00Z")
                self.assertNotIn("PRIVATE_TOKEN", log)
                self.assertNotIn("PRIVATE_TOKEN", json.dumps(state))
                if status == "failed":
                    self.assertEqual(state["next_retry_at"], "2026-10-23T07:35:00Z")

    def test_retry_cooldown_starts_at_actual_failure_completion_time(self):
        instants = iter((datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc),
                         datetime(2026, 10, 23, 7, 20, tzinfo=timezone.utc),
                         datetime(2026, 10, 23, 7, 40, tzinfo=timezone.utc),
                         datetime(2026, 10, 23, 7, 40, tzinfo=timezone.utc)))

        class StepDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                value = next(instants)
                return value.astimezone(tz) if tz is not None else value.replace(tzinfo=None)

        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            with patch.object(automation, "datetime", StepDatetime), \
                    patch.object(automation, "require_warsaw_system_timezone"), \
                    patch.object(automation, "_perform_attempt",
                                 side_effect=automation.AutomationError("refresh_failed")):
                with self.assertRaises(automation.AutomationError):
                    automation.run_automation(config_path)
            state_path = Path(tmp) / "tokenometer/.local/daily-refresh/state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["started_at"], "2026-10-23T07:20:00Z")
            self.assertEqual(state["completed_at"], "2026-10-23T07:40:00Z")
            self.assertEqual(state["next_retry_at"], "2026-10-23T07:55:00Z")

    def test_installer_uses_calendar_catchup_interval_and_matching_throttle(self):
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "install-daily-refresh.py"
        spec = importlib.util.spec_from_file_location("install_daily_refresh", script_path)
        self.assertIsNotNone(spec)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            script = Path(tmp) / "tokenometer/scripts/daily-refresh.sh"
            script.parent.mkdir(parents=True)
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            config = automation.load_config(config_path)
            values = plistlib.loads(installer.render_plist(config, config_path))
            self.assertEqual(values["StartCalendarInterval"], {"Hour": 9, "Minute": 15})
            self.assertEqual(values["StartInterval"], 900)
            self.assertTrue(values["RunAtLoad"])
            self.assertLessEqual(values["ThrottleInterval"], 900)

    def test_installed_python_path_survives_symlink_target_replacement(self):
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "install-daily-refresh.py"
        spec = importlib.util.spec_from_file_location("install_daily_refresh", script_path)
        installer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(installer)
        wrapper = script_path.parent / "daily-refresh.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, raw = self._private_config(root)
            script = root / "tokenometer/scripts/daily-refresh.sh"
            script.parent.mkdir(parents=True)
            script.write_text("#!/bin/sh\n", encoding="utf-8")
            old = root / "python-old"
            new = root / "python-new"
            old.write_text("#!/bin/sh\nprintf '%s\\n' old\n", encoding="utf-8")
            new.write_text("#!/bin/sh\nprintf '%s\\n' new\n", encoding="utf-8")
            old.chmod(0o700)
            new.chmod(0o700)
            stable = root / "python-stable"
            stable.symlink_to(old)
            raw["python_executable"] = str(stable)
            config_path.write_text(json.dumps(raw), encoding="utf-8")
            config = automation.load_config(config_path)
            values = plistlib.loads(installer.render_plist(config, config_path))
            self.assertEqual(values["EnvironmentVariables"]["TOKENOMETER_PYTHON"], str(stable))
            stable.unlink()
            stable.symlink_to(new)
            old.unlink()
            result = subprocess.run(["/bin/sh", str(wrapper)], capture_output=True, text=True,
                                    env={**os.environ, **values["EnvironmentVariables"]}, check=False)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), "new")
            new.chmod(0o600)
            with self.assertRaises(automation.AutomationError):
                automation.load_config(config_path)
            new.unlink()
            with self.assertRaises(automation.AutomationError):
                automation.load_config(config_path)

    def test_wrapper_logs_only_fixed_codes_for_python_start_failures(self):
        wrapper = Path(__file__).resolve().parents[1] / "scripts/daily-refresh.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logger = root / "logger"
            logger.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$TEST_LOG"\n', encoding="utf-8")
            logger.chmod(0o700)
            log = root / "log"
            broken = root / "private-python"
            broken.write_text("#!/bin/sh\n", encoding="utf-8")
            broken.chmod(0o600)
            env = {**os.environ, "PATH": str(root) + ":/usr/bin:/bin", "TEST_LOG": str(log),
                   "TOKENOMETER_DAILY_CONFIG": "/private/config-secret"}
            for executable, expected in [(root / "missing-secret", "python_unavailable"),
                                         (broken, "python_unavailable")]:
                env["TOKENOMETER_PYTHON"] = str(executable)
                result = subprocess.run(["/bin/sh", str(wrapper)], env=env,
                                        capture_output=True, text=True, check=False)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(log.read_text(encoding="utf-8").splitlines()[-1],
                                 "-t tokenometer.daily-refresh " + expected)
            self.assertNotIn("private", log.read_text(encoding="utf-8"))
            self.assertNotIn("secret", log.read_text(encoding="utf-8"))

    def test_wrapper_does_not_probe_or_leave_a_watchdog_for_hanging_executable(self):
        wrapper = Path(__file__).resolve().parents[1] / "scripts/daily-refresh.sh"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "started"
            executable = root / "python"
            executable.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$TEST_MARKER"\n'
                                  'exec /bin/sleep 30\n', encoding="utf-8")
            executable.chmod(0o700)
            env = {**os.environ, "TOKENOMETER_PYTHON": str(executable),
                   "TEST_MARKER": str(marker)}
            process = subprocess.Popen(["/bin/sh", str(wrapper)], env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 5
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(marker.exists(), "runner did not start")
                self.assertTrue(marker.read_text(encoding="utf-8").startswith("-m tokenometer.automation run --config "))
                self.assertIsNone(process.poll())
            finally:
                process.terminate()
                process.wait(timeout=5)

    def test_lock_skips_overlapping_launchd_invocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            now = datetime(2026, 10, 22, 7, 15, tzinfo=timezone.utc)
            with automation._exclusive_lock(config["private_dir"] / "run.lock") as held:
                self.assertTrue(held)
                result = automation.run_automation(config_path, now=now, retry_now=True)
            self.assertEqual(result, {"status": "locked"})

    def test_timeout_stops_the_entire_child_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            ready_file = Path(tmp) / "child.ready"
            child_code = (
                "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(ready_file)!r},'w').close(); time.sleep(30)"
            )
            parent_code = (
                "import os,subprocess,sys,time\n"
                f"p=subprocess.Popen([sys.executable,'-c',{child_code!r}])\n"
                "deadline=time.monotonic()+5\n"
                f"while not os.path.exists({str(ready_file)!r}) and time.monotonic()<deadline:\n"
                "    time.sleep(.01)\n"
                f"if not os.path.exists({str(ready_file)!r}): raise SystemExit(1)\n"
                f"open({str(child_pid_file)!r},'w').write(str(p.pid))\n"
            )
            with self.assertRaises(automation.AutomationError) as raised:
                automation._run_process([sys.executable, "-c", parent_code], cwd=Path(tmp),
                                        deadline=time.monotonic() + 1.0)
            self.assertEqual(raised.exception.code, "overall_timeout")
            self.assertTrue(ready_file.exists(), "the child did not install its SIGTERM handler")
            child_pid = int(child_pid_file.read_text())
            for _ in range(30):
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                self.fail("the refresh child survived timeout cleanup")

    def test_signal_cleanup_kills_group_after_leader_exits(self):
        previous = automation._install_signal_cleanup()
        try:
            process = type("CompletedProcess", (), {"poll": lambda self: 0})()
            handler = signal.getsignal(signal.SIGTERM)
            with patch.object(automation, "_ACTIVE_PROCESS", process), \
                    patch.object(automation, "_kill_process_group") as cleanup:
                with self.assertRaises(SystemExit):
                    handler(signal.SIGTERM, None)
            cleanup.assert_called_once_with(process)
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_ledger_integrity_exit_is_not_misclassified_as_bad_capture(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _ = self._private_config(Path(tmp)); config=automation.load_config(config_path)
            automation._secure_directory(config['private_dir'],create=True)
            log_dir=config['private_dir']/'logs';automation._secure_directory(log_dir,create=True)
            log_path=log_dir/'test.log'
            with patch.object(automation,'_run_process',return_value=(3,'','PRIVATE_TOKEN')), \
                    patch.object(automation,'_publish') as publish, \
                    patch.object(automation,'_recovery_capture',return_value=Path(tmp)/'saved-capture'):
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._perform_attempt(config,deadline=time.monotonic()+5,log_path=log_path)
            self.assertEqual(raised.exception.code,'ledger_integrity_failed');publish.assert_not_called()
            self.assertNotIn('PRIVATE_TOKEN',log_path.read_text())
            self.assertNotIn('capture_replay_failed',log_path.read_text())

    def test_failed_refresh_is_retained_privately_and_never_published(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            log_dir = config["private_dir"] / "logs"
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / "test.log"
            deadline = time.monotonic() + 5
            with patch.object(automation, "_run_process", return_value=(1, "", "PRIVATE_TOKEN")), \
                    patch.object(automation, "_publish") as publish:
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._perform_attempt(config, deadline=deadline, log_path=log_path)
            self.assertEqual(raised.exception.code, "refresh_failed")
            publish.assert_not_called()
            attempts = list((config["private_dir"] / "attempts").iterdir())
            self.assertEqual(len(attempts), 1)
            self.assertTrue(attempts[0].is_dir())
            log = log_path.read_text()
            self.assertNotIn("PRIVATE_TOKEN", log)
            self.assertIn('"status": "refresh_finished"', log)

    def test_scheduler_inherits_lock_and_holds_it_through_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _ = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config['private_dir'], create=True)
            log_dir = config['private_dir'] / 'logs'
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / 'locked.log'
            original_run = automation._run_process
            module_root = Path(__file__).resolve().parent.parent
            contender = ("import fcntl, os, sys\n"
                         "fd=os.open(sys.argv[1],os.O_RDWR)\n"
                         "try:\n fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB);print('acquired')\n"
                         "except BlockingIOError: print('busy')\n")
            lock_path = Path(str(config['ledger_path']) + '.lock')

            def refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                fd = int(arguments[arguments.index('--inherited-lock-fd') + 1])
                self.assertEqual(pass_fds, (fd,))
                output = arguments[arguments.index('--public-output') + 1]
                script = ("import json,sys\n"
                          f"sys.path.insert(0,{str(module_root)!r})\n"
                          "from tokenometer.refresh_lock import ledger_lock\n"
                          "with ledger_lock(sys.argv[1],timeout=0,inherited_fd=int(sys.argv[2])):\n"
                          f" open(sys.argv[3],'w').write({json.dumps(aggregate())!r})\n"
                          " print(json.dumps({'summary':{'events':1,'total_tokens':1,'coverage_status':'partial'}}))\n")
                return original_run([sys.executable, '-c', script, str(config['ledger_path']),
                                     str(fd), output], cwd=cwd, deadline=deadline, pass_fds=pass_fds)

            def publish(*args):
                result = subprocess.run([sys.executable, '-c', contender, str(lock_path)],
                                        capture_output=True, text=True, check=True, timeout=5)
                self.assertEqual(result.stdout.strip(), 'busy')
                return 'published'

            with patch.object(automation, '_run_process', side_effect=refresh), \
                    patch.object(automation, '_publish', side_effect=publish):
                result = automation._perform_attempt(config, deadline=time.monotonic() + 10,
                                                    log_path=log_path)
            self.assertEqual(result['status'], 'published')
            result = subprocess.run([sys.executable, '-c', contender, str(lock_path)],
                                    capture_output=True, text=True, check=True, timeout=5)
            self.assertEqual(result.stdout.strip(), 'acquired')

    def test_scheduler_lock_wait_obeys_overall_deadline(self):
        from tokenometer.refresh_lock import ledger_lock
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _ = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            with ledger_lock(config['ledger_path']), patch.object(automation, '_run_process') as process:
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._perform_attempt(config, deadline=time.monotonic() + .1,
                                                log_path=config['private_dir'] / 'unused.log')
            self.assertEqual(raised.exception.code, 'overall_timeout')
            process.assert_not_called()

    def test_supplemental_only_usage_is_not_an_empty_aggregate(self):
        payload = empty_aggregate(failed=True)
        payload['supplemental_daily'] = [{'date': '2026-10-01', 'total': 100}]
        self.assertFalse(automation._is_empty_aggregate(payload))

    def test_empty_failed_partial_refresh_cannot_replace_publisher_clone_data(self):
        for has_public_baseline in (False, True):
            with self.subTest(has_public_baseline=has_public_baseline), \
                    tempfile.TemporaryDirectory() as tmp:
                config_path, _raw = self._private_config(Path(tmp))
                config = automation.load_config(config_path)
                automation._secure_directory(config["private_dir"], create=True)
                log_dir = config["private_dir"] / "logs"
                automation._secure_directory(log_dir, create=True)
                log_path = log_dir / "empty-failure.log"

                # This mutable checkout file is deliberately distinct from the
                # publisher clone and must not be treated as the public baseline.
                local_web = config["project_dir"] / "web"
                local_web.mkdir(mode=0o700)
                (local_web / "data.json").write_text(
                    json.dumps(aggregate(total=77)), encoding="utf-8")

                clone = config["private_dir"] / "public-repo"
                clone_web = clone / "web"
                clone_web.mkdir(parents=True, mode=0o700)
                (clone / ".git").mkdir(mode=0o700)
                clone.chmod(0o700)
                destination = clone_web / "data.json"
                prior_bytes = None
                if has_public_baseline:
                    destination.write_text(json.dumps(aggregate(total=9)), encoding="utf-8")
                    prior_bytes = destination.read_bytes()

                def failed_refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                    output = Path(arguments[arguments.index("--public-output") + 1])
                    output.write_text(json.dumps(empty_aggregate(failed=True)), encoding="utf-8")
                    summary = {"events": 0, "total_tokens": 0, "coverage_status": "partial"}
                    return 2, json.dumps({"summary": summary}), ""

                with patch.object(automation, "_run_process", side_effect=failed_refresh), \
                        patch.object(automation, "_ensure_clone", return_value=clone), \
                        patch.object(automation, "_git") as git:
                    with self.assertRaises(automation.AutomationError) as raised:
                        automation._perform_attempt(
                            config, deadline=time.monotonic() + 30, log_path=log_path)

                self.assertEqual(raised.exception.code, "empty_partial_aggregate_rejected")
                git.assert_not_called()
                self.assertEqual(destination.exists(), has_public_baseline)
                if prior_bytes is not None:
                    self.assertEqual(destination.read_bytes(), prior_bytes)

    def test_initial_empty_unobserved_snapshot_remains_publishable(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            log_dir = config["private_dir"] / "logs"
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / "initial-empty.log"
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True, mode=0o700)
            (clone / ".git").mkdir(mode=0o700)
            clone.chmod(0o700)

            def empty_refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                output = Path(arguments[arguments.index("--public-output") + 1])
                output.write_text(json.dumps(empty_aggregate()), encoding="utf-8")
                summary = {"events": 0, "total_tokens": 0, "coverage_status": "partial"}
                return 2, json.dumps({"summary": summary}), ""

            def fake_git(args, *, cwd, deadline, **_kwargs):
                if args == ["diff", "--cached", "--name-only", "--no-renames"]:
                    return "web/data.json"
                if args == ["diff-tree", "--no-commit-id", "--name-only", "-r", "a" * 40]:
                    return "web/data.json"
                return committed_git(args, clone)

            with patch.object(automation, "_run_process", side_effect=empty_refresh), \
                    patch.object(automation, "_ensure_clone", return_value=clone), \
                    patch.object(automation, "_git", side_effect=fake_git), \
                    patch.object(automation, "_check_selected_path"), \
                    patch.object(automation, "_check_staged_release"):
                result = automation._perform_attempt(
                    config, deadline=time.monotonic() + 30, log_path=log_path)

            self.assertEqual(result["status"], "published")
            self.assertEqual(result["coverage_status"], "partial")
            self.assertEqual(json.loads((clone / "web/data.json").read_text())["events"], 0)

    def test_partial_refresh_result_is_validated_and_published_with_caveat(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            log_dir = config["private_dir"] / "logs"
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / "partial.log"
            result_payload = {"summary": {"events": 1, "total_tokens": 1, "coverage_status": "partial"}}

            def partial_refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                output = Path(arguments[arguments.index("--public-output") + 1])
                value = aggregate(total=1)
                value["quality"]["coverage_status"] = "partial"
                value["providers"]["codex"]["coverage_status"] = "partial"
                output.write_text(json.dumps(value), encoding="utf-8")
                return 2, json.dumps(result_payload), ""

            with patch.object(automation, "_run_process", side_effect=partial_refresh), \
                    patch.object(automation, "_publish", return_value="published") as publish:
                result = automation._perform_attempt(config, deadline=time.monotonic() + 10,
                                                    log_path=log_path)
            self.assertEqual(result["status"], "published")
            self.assertEqual(result["coverage_status"], "partial")
            publish.assert_called_once()

    def test_transient_publish_failure_retries_same_validated_aggregate_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            log_dir = config["private_dir"] / "logs"
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / "retry.log"
            source_calls = 0
            publish_attempts = []

            def source_refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                nonlocal source_calls
                source_calls += 1
                output = Path(arguments[arguments.index("--public-output") + 1])
                output.write_text(json.dumps(aggregate(total=4)), encoding="utf-8")
                return 0, json.dumps({"summary": {"events": 1, "total_tokens": 4,
                                                  "coverage_status": "partial"}}), ""

            def publish(config_arg, staged_data, deadline, validated, log_path_arg):
                publish_attempts.append((staged_data, staged_data.read_bytes(), validated, deadline))
                if len(publish_attempts) == 1:
                    raise automation.AutomationError("clone_failed")
                return "unchanged"

            with patch.object(automation, "_run_process", side_effect=source_refresh), \
                    patch.object(automation, "_publish", side_effect=publish), \
                    patch.object(automation.time, "sleep") as sleep:
                result = automation._perform_attempt(config, deadline=time.monotonic() + 30,
                                                    log_path=log_path)

            self.assertEqual(result["status"], "unchanged")
            self.assertEqual(source_calls, 1)
            self.assertEqual(len(publish_attempts), 2)
            self.assertEqual(publish_attempts[0][0], publish_attempts[1][0])
            self.assertEqual(publish_attempts[0][1], publish_attempts[1][1])
            self.assertIs(publish_attempts[0][2], publish_attempts[1][2])
            self.assertEqual(publish_attempts[0][3], publish_attempts[1][3])
            sleep.assert_called_once_with(automation.PUBLISH_RETRY_DELAY_SECONDS)

    def test_aggregate_guard_failure_never_retries_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            log_dir = config["private_dir"] / "logs"
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / "guard-failure.log"
            source_calls = 0

            def source_refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                nonlocal source_calls
                source_calls += 1
                output = Path(arguments[arguments.index("--public-output") + 1])
                output.write_text(json.dumps(aggregate(total=4)), encoding="utf-8")
                return 0, json.dumps({"summary": {"events": 1, "total_tokens": 4,
                                                  "coverage_status": "partial"}}), ""

            with patch.object(automation, "_run_process", side_effect=source_refresh), \
                    patch.object(automation, "_release_guard",
                                 side_effect=automation.AutomationError("aggregate_rejected")), \
                    patch.object(automation, "_publish") as publish, \
                    patch.object(automation.time, "sleep") as sleep:
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._perform_attempt(config, deadline=time.monotonic() + 30,
                                                log_path=log_path)

            self.assertEqual(raised.exception.code, "aggregate_rejected")
            self.assertEqual(source_calls, 1)
            publish.assert_not_called()
            sleep.assert_not_called()

    def test_publish_retry_exhausts_after_two_attempts_with_same_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path, _raw = self._private_config(Path(tmp))
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            log_dir = config["private_dir"] / "logs"
            automation._secure_directory(log_dir, create=True)
            log_path = log_dir / "retry-exhausted.log"
            source_calls = 0
            published = []

            def source_refresh(arguments, *, cwd, deadline, env=None, pass_fds=()):
                nonlocal source_calls
                source_calls += 1
                output = Path(arguments[arguments.index("--public-output") + 1])
                output.write_text(json.dumps(aggregate(total=5)), encoding="utf-8")
                return 0, json.dumps({"summary": {"events": 1, "total_tokens": 5,
                                                  "coverage_status": "partial"}}), ""

            def publish(_config, staged_data, _deadline, _validated, _log_path):
                published.append((staged_data, staged_data.read_bytes()))
                raise automation.AutomationError("git_push_failed")

            with patch.object(automation, "_run_process", side_effect=source_refresh), \
                    patch.object(automation, "_publish", side_effect=publish), \
                    patch.object(automation.time, "sleep") as sleep:
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._perform_attempt(config, deadline=time.monotonic() + 30,
                                                log_path=log_path)

            self.assertEqual(raised.exception.code, "git_push_failed")
            self.assertEqual(source_calls, 1)
            self.assertEqual(len(published), 2)
            self.assertEqual(published[0], published[1])
            sleep.assert_called_once_with(automation.PUBLISH_RETRY_DELAY_SECONDS)

    def test_publish_retry_is_skipped_when_deadline_cannot_cover_backoff(self):
        with patch.object(automation, "_publish",
                          side_effect=automation.AutomationError("clone_failed")) as publish, \
                patch.object(automation, "_append_log"), \
                patch.object(automation.time, "sleep") as sleep:
            with self.assertRaises(automation.AutomationError) as raised:
                automation._publish_with_retry({}, Path("unused.json"),
                                               time.monotonic() + 1, {}, Path("unused.log"))

        self.assertEqual(raised.exception.code, "clone_failed")
        publish.assert_called_once()
        sleep.assert_not_called()

    def test_refresh_stage_timings_are_recorded_privately_before_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            automation._secure_directory(config["private_dir"], create=True)
            logs = config["private_dir"] / "logs"
            automation._secure_directory(logs, create=True)
            log = logs / "timings.log"
            def source_refresh(args, **kwargs):
                Path(args[args.index("--public-output")+1]).write_text(json.dumps(aggregate(total=5)))
                return 0, json.dumps({"summary":{"events":1,"total_tokens":5,"coverage_status":"partial"},
                                      "timings_ms":{"read_codex":123, "ledger_ingest":456,
                                                    "sensitive_path":"never-write", "refresh_total":True}}), ""
            with patch.object(automation, "_run_process", side_effect=source_refresh), \
                 patch.object(automation, "_recovery_capture", return_value=None), \
                 patch.object(automation, "_publish_with_retry", return_value="unchanged"):
                result = automation._perform_attempt(config, deadline=time.monotonic()+30, log_path=log)
            self.assertEqual(result["status"], "unchanged")
            lines = [json.loads(line) for line in log.read_text().splitlines()]
            stage = next(row for row in lines if row["status"] == "stage_timings")
            self.assertEqual(stage["read_codex_ms"], 123)
            self.assertEqual(stage["ledger_ingest_ms"], 456)
            self.assertNotIn("refresh_total_ms", stage)
            self.assertNotIn("never-write", log.read_text())

    def test_stage_timing_log_accepts_only_bounded_numeric_public_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "timing.log"
            automation._append_log(log, "stage_timings", read_codex=42, ledger_ingest=100,
                                   read_antigravity=-1, refresh_total=True,
                                   source_discovery=86400001, private_path="sensitive")
            row = json.loads(log.read_text())
            self.assertEqual(row["read_codex_ms"], 42)
            self.assertEqual(row["ledger_ingest_ms"], 100)
            self.assertEqual(set(row), {"at", "status", "read_codex_ms", "ledger_ingest_ms"})
            self.assertEqual(log.stat().st_mode & 0o777, 0o600)

    def test_private_quality_report_tracks_candidate_and_published_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _raw = self._private_config(root)
            config = automation.load_config(config_path)
            attempts = config["private_dir"] / "attempts"
            attempts.mkdir(mode=0o700, parents=True)
            attempt = attempts / "20261113T100000Z"
            attempt.mkdir(mode=0o700)
            staged = attempt / "data.json"
            current = aggregate(total=5)
            previous = aggregate(total=2)
            staged.write_text(json.dumps(current))
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True)
            (clone / "web/data.json").write_text(json.dumps(previous))
            logs = []
            def fake_git(args, **kwargs):
                if args[:3] == ["diff", "--cached", "--name-only"]: return "web/data.json"
                if args[:2] == ["diff-tree", "--no-commit-id"]: return "web/data.json"
                return committed_git(args, clone)
            def build(old, new):
                self.assertEqual(old, previous)
                self.assertEqual(new, current)
                return {"baseline_seen": True}
            with patch.object(automation, "_ensure_clone", return_value=clone), \
                 patch.object(automation, "_release_guard", side_effect=lambda c, p: json.loads(p.read_text())), \
                 patch.object(automation, "_check_selected_path"), \
                 patch.object(automation, "_check_staged_release"), \
                 patch.object(automation, "_git", side_effect=fake_git), \
                 patch.object(automation, "_append_log", side_effect=lambda *a, **k: logs.append(a)), \
                 patch("tokenometer.quality_report.build_report", side_effect=build):
                self.assertEqual(automation._publish(config, staged, time.monotonic()+30), "published")
            reports = list(attempt.glob("quality-report-*.json"))
            self.assertEqual(len(reports), 1)
            self.assertEqual(json.loads(reports[0].read_text())["publication_status"], "published")
            self.assertEqual(reports[0].stat().st_mode & 0o777, 0o600)
            self.assertFalse(logs)

    def test_quality_report_write_failure_does_not_prevent_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            attempt = config["private_dir"] / "attempts" / "attempt"
            attempt.mkdir(parents=True, mode=0o700)
            staged = attempt / "data.json"
            staged.write_text(json.dumps(aggregate(total=5)))
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True)
            def fake_git(args, **kwargs):
                if args[:3] == ["diff", "--cached", "--name-only"]: return "web/data.json"
                if args[:2] == ["diff-tree", "--no-commit-id"]: return "web/data.json"
                return committed_git(args, clone)
            with patch.object(automation, "_ensure_clone", return_value=clone), \
                 patch.object(automation, "_release_guard", side_effect=lambda c, p: json.loads(p.read_text())), \
                 patch.object(automation, "_check_selected_path"), \
                 patch.object(automation, "_check_staged_release"), \
                 patch.object(automation, "_git", side_effect=fake_git), \
                 patch.object(automation, "_append_log") as log, \
                 patch("tokenometer.quality_report.build_report", side_effect=OSError("private")):
                self.assertEqual(automation._publish(config, staged, time.monotonic()+30, log_path=root/"log"), "published")
            self.assertEqual(log.call_count, 2)
            self.assertTrue(all(call.args[1] == "quality_report_failed" for call in log.call_args_list))
            self.assertEqual(list(attempt.glob("quality-report-*.json")), [])

    def test_quality_report_error_logger_failure_is_also_nonfatal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quality-report.json"
            with patch("tokenometer.quality_report.build_report", side_effect=ValueError("bad")), \
                 patch.object(automation, "_append_log", side_effect=automation.AutomationError("private_permissions")):
                automation._write_quality_report(path, None, {}, "candidate", Path(tmp) / "log")
            self.assertFalse(path.exists())

    def test_quality_report_failed_push_remains_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            attempt = config["private_dir"] / "attempts" / "attempt"
            attempt.mkdir(parents=True, mode=0o700)
            staged = attempt / "data.json"
            staged.write_text(json.dumps(aggregate(total=5)))
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True)
            def fake_git(args, **kwargs):
                if args[:3] == ["diff", "--cached", "--name-only"]: return "web/data.json"
                if args[:2] == ["diff-tree", "--no-commit-id"]: return "web/data.json"
                if args[0] == "push": raise automation.AutomationError("git_push_failed")
                return committed_git(args, clone)
            with patch.object(automation, "_ensure_clone", return_value=clone), \
                 patch.object(automation, "_release_guard", side_effect=lambda c, p: json.loads(p.read_text())), \
                 patch.object(automation, "_check_selected_path"), \
                 patch.object(automation, "_check_staged_release"), \
                 patch.object(automation, "_git", side_effect=fake_git), \
                 patch("tokenometer.quality_report.build_report", return_value={"baseline": None}):
                with self.assertRaises(automation.AutomationError):
                    automation._publish(config, staged, time.monotonic()+30)
            reports = list(attempt.glob("quality-report-*.json"))
            self.assertEqual(len(reports), 1)
            self.assertEqual(json.loads(reports[0].read_text())["publication_status"], "candidate")

    def test_checked_history_cannot_be_replaced_with_a_smaller_nonempty_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            clone = root / "repo"
            (clone / "web").mkdir(parents=True)
            released = clone / "web/data.json"
            released.write_text(json.dumps(aggregate(total=1400)))
            staged = root / "candidate.json"
            candidate = aggregate(total=450)
            staged.write_text(json.dumps(candidate))
            with patch.object(automation, "_ensure_clone", return_value=clone), \
                 patch.object(automation, "_atomic_public_copy") as copy, \
                 patch.object(automation, "_git") as git, \
                 self.assertRaisesRegex(automation.AutomationError, "history_reduction"):
                automation._publish(config, staged, time.monotonic() + 30, candidate)
            copy.assert_not_called()
            git.assert_not_called()
            self.assertEqual(json.loads(released.read_text())["totals"]["total"], 1400)

    def test_swapped_aggregate_is_rejected_after_copy_before_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            clone = root / "repo"
            (clone / "web").mkdir(parents=True)
            released = clone / "web/data.json"
            released.write_text(json.dumps(aggregate(total=1400)))
            staged = root / "candidate.json"
            candidate = aggregate(total=1450)
            staged.write_text(json.dumps(candidate))
            copy = automation._atomic_public_copy

            def swap(source, destination):
                source.write_text(json.dumps(aggregate(total=450)))
                copy(source, destination)

            with patch.object(automation, "_ensure_clone", return_value=clone), \
                 patch.object(automation, "_atomic_public_copy", side_effect=swap) as mocked_copy, \
                 patch.object(automation, "_check_selected_path") as check, \
                 patch.object(automation, "_git") as git, \
                 self.assertRaisesRegex(automation.AutomationError, "staged_aggregate_changed"):
                automation._publish(config, staged, time.monotonic() + 30, candidate)
            mocked_copy.assert_called_once()
            check.assert_not_called()
            git.assert_not_called()

    def test_history_is_compared_to_the_new_baseline_after_a_push_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            clone = root / "clone"
            (clone / "web").mkdir(parents=True)
            staged = root / "candidate.json"
            candidate = aggregate(total=450)
            staged.write_text(json.dumps(candidate))
            synchronized = iter([aggregate(total=100), aggregate(total=1400)])

            def sync(*args, **kwargs):
                (clone / "web/data.json").write_text(json.dumps(next(synchronized)))
                return clone

            with patch.object(automation, "_ensure_clone", side_effect=sync), \
                 patch.object(automation, "_atomic_public_copy",
                              side_effect=automation.AutomationError("git_push_failed")) as copy, \
                 patch.object(automation, "_append_log"), patch.object(automation.time, "sleep"), \
                 self.assertRaisesRegex(automation.AutomationError, "history_reduction"):
                automation._publish_with_retry(config, staged, time.monotonic() + 30, candidate, root / "log")
            copy.assert_called_once()

    def test_device_roles_do_not_fall_back_to_a_single_host_publisher(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, raw = self._private_config(root)
            for role in ("combined", "contributor"):
                raw["deployment"]["role"] = role
                path.write_text(json.dumps(raw))
                cfg = automation.load_config(path)
                self.assertEqual(automation.run_automation(path, dry_run=True)["role"], role)
                with patch.object(automation, "_ensure_clone") as clone, \
                     self.assertRaisesRegex(automation.AutomationError,
                                            "combined_history_required|contributor_cannot_publish"):
                    automation._publish(cfg, root/"unused.json", time.monotonic()+10, aggregate())
                clone.assert_not_called()
            for role in ("", "unknown", None, {}, 1):
                raw["deployment"]["role"] = role
                path.write_text(json.dumps(raw))
                with self.assertRaisesRegex(automation.AutomationError, "invalid_config"):
                    automation.load_config(path)
            raw["deployment"] = {"mode": "github_actions_pages", "role": "combined"}
            raw["_verified_projection"] = [aggregate(), aggregate()]
            path.write_text(json.dumps(raw))
            with self.assertRaisesRegex(automation.AutomationError, "invalid_config"):
                automation.load_config(path)

    def test_combined_snapshots_require_proof_even_for_partial_or_aligned_reads(self):
        earlier = aggregate(total=1400)
        new = aggregate(total=1450)
        opts = {"deployment": {"role": "combined"}}
        for status in ("complete", "partial", "unknown"):
            for cutoff in ("2026-10-22T09:15:00Z", "2026-10-22T10:00:00Z"):
                new["providers"]["codex"].update(execution_status=status, latest_cutoff=cutoff)
                with self.assertRaisesRegex(automation.AutomationError, "combined_history_required"):
                    automation._guard_combined_history(opts, new, earlier)
                if status == "partial":
                    automation._guard_combined_history({}, new, earlier)
                # A trusted reconciler computed a different total with the lost device retained.
                with self.assertRaisesRegex(automation.AutomationError, "combined_candidate_changed"):
                    automation._guard_combined_history(
                        dict(opts, _verified_projection=(earlier, aggregate(total=1850))), new, earlier)

    def test_contributor_completes_only_local_collection_and_keeps_capture_for_handoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path, raw = self._private_config(root)
            raw["deployment"]["role"] = "contributor"
            path.write_text(json.dumps(raw))
            now = datetime.now(timezone.utc).replace(hour=12, minute=0)
            def capture(args, **kwargs):
                file = Path(args[args.index("--public-output") + 1])
                file.write_text(json.dumps(aggregate(total=1450)))
                return 0, json.dumps({"summary": {"events":1, "total_tokens":1450,
                                                  "coverage_status":"partial"}}), ""
            with patch.object(automation, "_run_process", side_effect=capture) as reader, \
                 patch.object(automation, "_publish_with_retry") as publish, \
                 patch.object(automation, "_git") as git:
                first = automation.run_automation(path, now=now)
                second = automation.run_automation(path, now=now)
            self.assertEqual(first["status"], "collected")
            self.assertEqual(second["status"], "already_attempted")
            self.assertEqual(reader.call_count, 1)
            git.assert_not_called()
            publish.assert_not_called()
            private = Path(raw["private_dir"])
            self.assertEqual(json.loads((private/"state.json").read_text())["last_status"], "collected")
            self.assertEqual(len(list((private/"attempts").glob("*/data.json"))), 1)

    def test_completed_split_reads_need_an_independent_projection(self):
        import copy
        baseline = aggregate(total=1400)
        later = aggregate(generated_at="2026-10-22T11:00:00Z", total=1450)
        later["providers"]["codex"].update(latest_cutoff="2026-10-22T10:00:00Z",
                                            latest_capture_completed_at="2026-10-22T10:01:00Z")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            clone = root / "repo"
            (clone / "web").mkdir(parents=True)
            released = clone / "web/data.json"
            staged = root / "candidate.json"
            for actual, proposed, binding, error in (
                (baseline, later, None, "combined_history_required"),
                (later, aggregate(total=1500), None, "combined_history_required"),
                (baseline, later, (aggregate(total=1300), later), "combined_parent_changed"),
                (baseline, later, (baseline, aggregate(total=1850)), "combined_candidate_changed"),
                (baseline, aggregate(total=1450), (baseline, aggregate(total=1850)), "combined_candidate_changed"),
            ):
                with self.subTest(error=error, total=actual["totals"]["total"]):
                    released.write_text(json.dumps(actual))
                    staged.write_text(json.dumps(proposed))
                    options = dict(config)
                    if binding:
                        options["_verified_projection"] = copy.deepcopy(binding)
                    with patch.object(automation, "_ensure_clone", return_value=clone), \
                         patch.object(automation, "_atomic_public_copy") as copy_file, \
                         patch.object(automation, "_git") as git, \
                         self.assertRaisesRegex(automation.AutomationError, error):
                        automation._publish(options, staged, time.monotonic() + 30)
                    copy_file.assert_not_called()
                    git.assert_not_called()

    def test_checked_combined_snapshot_filters_retries_against_the_current_parent(self):
        baseline = aggregate(total=1400)
        proposed = aggregate(generated_at="2026-10-22T11:00:00Z", total=1450)
        proposed["providers"]["codex"].update(latest_cutoff="2026-10-22T10:00:00Z",
                                               latest_capture_completed_at="2026-10-22T10:01:00Z")
        opts = {"_verified_projection": (baseline, proposed)}
        automation._guard_combined_history(opts, proposed, baseline)
        for parent in (None, aggregate(total=1401)):
            with self.assertRaisesRegex(automation.AutomationError, "combined_parent_changed"):
                automation._guard_combined_history(opts, proposed, parent)
        with self.assertRaisesRegex(automation.AutomationError, "combined_candidate_changed"):
            automation._guard_combined_history(opts, aggregate(total=1451), baseline)

    def test_bounded_git_blob_must_not_lose_invalid_json_whitespace(self):
        raw = "\x0b" + json.dumps(aggregate(total=1450)) + "\n"

        def run(args, **kwargs):
            if args[1] == "rev-parse":
                return 0, "b" * 40 + "\n", ""
            if args[2] == "-s":
                return 0, str(len(raw.encode())), ""
            return 0, raw, ""

        with patch.object(automation, "_run_process", side_effect=run), \
             self.assertRaisesRegex(automation.AutomationError, "staged_aggregate_changed"):
            automation._validated_index_blob(Path("."), aggregate(total=1450), time.monotonic() + 30)

    def test_only_the_validated_blob_and_revision_can_be_pushed(self):
        for fault in ("after_path_check", "after_index_check", "after_commit",
                      "oversized_blob", "malformed_revision", "non_json_space", "valid"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config, _ = self._private_config(root)
                clone = root / "repo"
                (clone / "web").mkdir(parents=True)
                dest = clone / "web/data.json"
                dest.write_text(json.dumps(aggregate(total=1400)))
                staged = root / "candidate.json"
                staged.write_text(json.dumps(aggregate(total=1450)))
                pushes = []

                def replace(phase):
                    if phase == fault:
                        dest.write_text(json.dumps(aggregate(total=450)))

                def git(args, **kwargs):
                    if args[:3] == ["diff", "--cached", "--name-only"] or args[0] == "diff-tree":
                        return "web/data.json"
                    if args[:2] == ["cat-file", "blob"] and fault == "non_json_space":
                        return "\x0b" + dest.read_text()
                    if args[:2] == ["cat-file", "-s"] and fault == "oversized_blob":
                        return "999999999"
                    if args[:2] == ["rev-parse", "--verify"]:
                        if args[2] == "HEAD" and fault == "malformed_revision":
                            return "HEAD"
                        if args[2].startswith("a" * 40 + ":") and fault == "after_commit":
                            return "c" * 40
                    if args[0] == "push":
                        pushes.append(args[-1])
                    return committed_git(args, clone)

                with patch.object(automation, "_ensure_clone", return_value=clone), \
                     patch.object(automation, "_check_selected_path", side_effect=lambda *a: replace("after_path_check")), \
                     patch.object(automation, "_check_staged_release", side_effect=lambda *a: replace("after_index_check")), \
                     patch.object(automation, "_git", side_effect=git):
                    if fault == "valid":
                        self.assertEqual(automation._publish(automation.load_config(config), staged,
                                                           time.monotonic() + 30), "published")
                        self.assertEqual(pushes, ["a" * 40 + ":refs/heads/main"])
                    else:
                        with self.assertRaisesRegex(automation.AutomationError, "staged_aggregate_changed"):
                            automation._publish(automation.load_config(config), staged, time.monotonic() + 30)
                        self.assertEqual(pushes, [])

    def test_guard_does_not_offset_old_usage_with_new_days_or_categories(self):
        import copy
        baseline = aggregate(total=20)
        automation._guard_history(aggregate(total=22), baseline)
        for flag in ("shift", "category", "events", "older", "evidence", "zone", "stale"):
            with self.subTest(flag=flag):
                bigger = copy.deepcopy(aggregate(total=5000))
                prior = copy.deepcopy(baseline)
                row = bigger['daily'][0]
                if flag == "shift":
                    row["date"] = "2026-10-23"
                elif flag == "category":
                    row["cache_read"], row["fresh_input"] = 5000, 0
                elif flag == "events":
                    row["events"] = 0
                elif flag == "older":
                    bigger["generated_at"] = "2026-09-01T00:00:00Z"
                elif flag == "evidence":
                    prior["history_audit"] = {}
                elif flag == "zone":
                    bigger["timezone"] = "UTC"
                elif flag == "stale":
                    bigger['providers']['codex']['latest_cutoff'] = "2026-10-21T11:00:00Z"
                with self.assertRaises(automation.AutomationError):
                    automation._guard_history(bigger, prior)

    def test_guard_checks_supplements_and_undated_changes(self):
        prev = aggregate(total=13)
        prev["supplemental_daily"] = [{"date":"2026-10-21", "total":4}]
        with self.assertRaises(automation.AutomationError):
            automation._guard_history(aggregate(total=14), prev)
        same = aggregate(total=14)
        same["supplemental_daily"] = prev["supplemental_daily"]
        automation._guard_history(same, prev)
        prev["providers"]["codex"]["undated_events"] = 1
        with self.assertRaises(automation.AutomationError):
            automation._guard_history(same, prev)

    def test_uncertain_push_retry_keeps_reports_for_both_remote_baselines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, _ = self._private_config(root)
            config = automation.load_config(config_path)
            attempt = config["private_dir"] / "attempts" / "attempt"
            attempt.mkdir(parents=True, mode=0o700)
            staged = attempt / "data.json"
            previous, candidate = aggregate(total=2), aggregate(total=5)
            staged.write_text(json.dumps(candidate))
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True)
            remote = [previous]
            def sync(*args, **kwargs):
                (clone / "web/data.json").write_text(json.dumps(remote[0]))
                return clone
            def fake_git(args, **kwargs):
                if args[:3] == ["diff", "--cached", "--name-only"]: return "web/data.json"
                if args[:2] == ["diff-tree", "--no-commit-id"]: return "web/data.json"
                if args[0] == "push":
                    remote[0] = candidate
                    raise automation.AutomationError("git_push_failed")
                return committed_git(args, clone)
            with patch.object(automation, "_ensure_clone", side_effect=sync), \
                 patch.object(automation, "_release_guard", side_effect=lambda c, p: json.loads(p.read_text())), \
                 patch.object(automation, "_check_selected_path"), \
                 patch.object(automation, "_check_staged_release"), \
                 patch.object(automation, "_git", side_effect=fake_git), \
                 patch.object(automation, "_append_log"), patch.object(automation.time, "sleep"):
                result = automation._publish_with_retry(config, staged, time.monotonic()+30, candidate, root/"log")
            self.assertEqual(result, "unchanged")
            reports = [json.loads(p.read_text()) for p in sorted(attempt.glob("quality-report-*.json"))]
            self.assertEqual([x["publication_status"] for x in reports], ["candidate", "unchanged"])
            self.assertEqual([x["totals"]["combined"]["delta"] for x in reports], [3, 0])

    def test_publish_stages_and_pushes_only_web_data_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, raw = self._private_config(root)
            config = automation.load_config(config_path)
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True, mode=0o700)
            (clone / ".git").mkdir(mode=0o700)
            clone.chmod(0o700)
            staged = root / "staged.json"
            staged.write_text(json.dumps(aggregate(total=2)), encoding="utf-8")
            calls = []

            def fake_git(args, *, cwd, deadline, **_kwargs):
                calls.append(tuple(args))
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(clone)
                if args == ["remote", "get-url", "origin"]:
                    return raw["repo_url"]
                if args == ["branch", "--show-current"]:
                    return "main"
                if args[0:2] == ["rev-list", "--left-right"]:
                    return "0\t0"
                if args[:3] == ["diff", "--cached", "--name-only"]:
                    return "web/data.json"
                if args[:2] == ["diff-tree", "--no-commit-id"]:
                    return "web/data.json"
                return committed_git(args, clone)

            with patch.object(automation, "_git", side_effect=fake_git), \
                    patch.object(automation, "_check_committed_tree"), \
                    patch.object(automation, "_check_selected_path") as check_path, \
                    patch.object(automation, "_check_staged_release"), \
                    patch.object(automation, "_release_guard", side_effect=lambda _config, path: json.loads(path.read_text())):
                result = automation._publish(config, staged, time.monotonic() + 30)
            self.assertEqual(result, "published")
            check_path.assert_called_once()
            self.assertEqual((clone / "web/data.json").read_text(), staged.read_text())
            self.assertIn(("add", "--", "web/data.json"), calls)
            self.assertIn(("push", "origin", "a" * 40 + ":refs/heads/main"), calls)
            self.assertFalse(any("SECRET" in " ".join(call) for call in calls))

    def test_generated_at_only_change_does_not_commit_or_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, raw = self._private_config(root)
            config = automation.load_config(config_path)
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True, mode=0o700)
            (clone / ".git").mkdir(mode=0o700)
            clone.chmod(0o700)
            existing = aggregate("2026-10-21T09:15:00Z", total=2)
            staged_value = aggregate("2026-10-22T09:15:00Z", total=2)
            destination = clone / "web/data.json"
            destination.write_text(json.dumps(existing), encoding="utf-8")
            staged = root / "staged.json"
            staged.write_text(json.dumps(staged_value), encoding="utf-8")
            calls = []

            def fake_git(args, *, cwd, deadline, **_kwargs):
                calls.append(tuple(args))
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(clone)
                if args == ["remote", "get-url", "origin"]:
                    return raw["repo_url"]
                if args == ["branch", "--show-current"]:
                    return "main"
                if args[:2] == ["rev-list", "--left-right"]:
                    return "0\t0"
                return ""

            with patch.object(automation, "_git", side_effect=fake_git), \
                    patch.object(automation, "_check_committed_tree"), \
                    patch.object(automation, "_release_guard", side_effect=lambda _config, path: json.loads(path.read_text())):
                result = automation._publish(config, staged, time.monotonic() + 30)
            self.assertEqual(result, "unchanged")
            self.assertFalse(any(call[0] in {"add", "commit", "push"} for call in calls))
            self.assertEqual(json.loads(destination.read_text())["generated_at"], existing["generated_at"])

    def test_failed_push_clone_is_retained_and_next_attempt_recovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, raw = self._private_config(root)
            config = automation.load_config(config_path)
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True, mode=0o700)
            (clone / ".git").mkdir(mode=0o700)
            clone.chmod(0o700)
            first_stage = root / "first.json"
            first_stage.write_text(json.dumps(aggregate(total=2)), encoding="utf-8")
            second_stage = root / "second.json"
            second_stage.write_text(json.dumps(aggregate("2026-10-23T09:15:00Z", total=3)), encoding="utf-8")
            calls = []
            pushes = 0
            clones = 0
            revision_checks = 0

            def fake_git(args, *, cwd, deadline, **_kwargs):
                nonlocal pushes, revision_checks
                calls.append(tuple(args))
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(clone)
                if args == ["remote", "get-url", "origin"]:
                    return raw["repo_url"]
                if args == ["branch", "--show-current"]:
                    return "main"
                if args[:2] == ["rev-list", "--left-right"]:
                    revision_checks += 1
                    return "1\t0" if revision_checks == 2 else "0\t0"
                if args[:3] == ["diff", "--cached", "--name-only"]:
                    return "web/data.json"
                if args[:2] == ["diff-tree", "--no-commit-id"]:
                    return "web/data.json"
                if args[0] == "push":
                    pushes += 1
                    if pushes == 1:
                        raise automation.AutomationError("git_operation_failed")
                return committed_git(args, clone)

            def fake_process(arguments, *, cwd, deadline, env=None, pass_fds=()):
                nonlocal clones
                if arguments[:2] == ["git", "clone"]:
                    clones += 1
                    (clone / "web").mkdir(parents=True, mode=0o700)
                    (clone / ".git").mkdir(mode=0o700)
                    clone.chmod(0o700)
                    return 0, "", ""
                return 0, "", ""

            with patch.object(automation, "_git", side_effect=fake_git), \
                    patch.object(automation, "_run_process", side_effect=fake_process), \
                    patch.object(automation, "_check_committed_tree"), \
                    patch.object(automation, "_check_selected_path"), \
                    patch.object(automation, "_check_staged_release"), \
                    patch.object(automation, "_release_guard", side_effect=lambda _config, path: json.loads(path.read_text())):
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._publish(config, first_stage, time.monotonic() + 30)
                self.assertEqual(raised.exception.code, "git_operation_failed")
                result = automation._publish(config, second_stage, time.monotonic() + 30)

            self.assertEqual(result, "published")
            retained = list((config["private_dir"] / "attempts").glob("clone-recovery-*"))
            self.assertEqual(len(retained), 1)
            self.assertTrue((retained[0] / ".git").is_dir())
            self.assertEqual(pushes, 2)
            self.assertEqual(clones, 1)

    def test_unexpected_staged_path_aborts_before_commit_or_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, raw = self._private_config(root)
            config = automation.load_config(config_path)
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True, mode=0o700)
            (clone / ".git").mkdir(mode=0o700)
            clone.chmod(0o700)
            staged = root / "staged.json"
            staged.write_text(json.dumps(aggregate(total=3)), encoding="utf-8")
            calls = []

            def fake_git(args, *, cwd, deadline, **_kwargs):
                calls.append(tuple(args))
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(clone)
                if args == ["remote", "get-url", "origin"]:
                    return raw["repo_url"]
                if args == ["branch", "--show-current"]:
                    return "main"
                if args[:2] == ["rev-list", "--left-right"]:
                    return "0\t0"
                if args[:3] == ["diff", "--cached", "--name-only"]:
                    return "README.md\nweb/data.json"
                return ""

            with patch.object(automation, "_git", side_effect=fake_git), \
                    patch.object(automation, "_check_committed_tree"), \
                    patch.object(automation, "_check_selected_path"), \
                    patch.object(automation, "_check_staged_release"), \
                    patch.object(automation, "_release_guard", side_effect=lambda _config, path: json.loads(path.read_text())):
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._publish(config, staged, time.monotonic() + 30)
            self.assertEqual(raised.exception.code, "staged_path_set_invalid")
            self.assertFalse(any(call[0] in {"commit", "push"} for call in calls))

    def test_rejected_committed_tree_stops_before_staging_or_push(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_path, raw = self._private_config(root)
            config = automation.load_config(config_path)
            clone = config["private_dir"] / "public-repo"
            (clone / "web").mkdir(parents=True, mode=0o700)
            (clone / "README.md").write_text("safe placeholder\n", encoding="utf-8")
            (clone / "unexpected-private.txt").write_text("private fixture\n", encoding="utf-8")
            subprocess.run(["git", "init", "-q", os.fspath(clone)], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["git", "-C", os.fspath(clone), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", os.fspath(clone), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", os.fspath(clone), "add", "README.md", "unexpected-private.txt"], check=True)
            subprocess.run(["git", "-C", os.fspath(clone), "commit", "-qm", "fixture"], check=True)
            clone.chmod(0o700)
            staged = root / "staged.json"
            staged.write_text(json.dumps(aggregate(total=3)), encoding="utf-8")
            calls = []

            def fake_git(args, *, cwd, deadline, **_kwargs):
                calls.append(tuple(args))
                if args == ["rev-parse", "--show-toplevel"]:
                    return str(clone)
                if args == ["remote", "get-url", "origin"]:
                    return raw["repo_url"]
                if args == ["branch", "--show-current"]:
                    return "main"
                if args[:2] == ["rev-list", "--left-right"]:
                    return "0\t0"
                return ""

            with patch.object(automation, "_git", side_effect=fake_git), \
                    patch.object(automation, "_release_guard",
                                 side_effect=lambda _config, path: json.loads(path.read_text())):
                with self.assertRaises(automation.AutomationError) as raised:
                    automation._publish(config, staged, time.monotonic() + 30)

            self.assertEqual(raised.exception.code, "public_tree_rejected")
            self.assertFalse(any(call[0] in {"add", "commit", "push"} for call in calls))
            self.assertTrue(clone.is_dir())


if __name__ == "__main__":
    unittest.main()
