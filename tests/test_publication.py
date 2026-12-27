import json
import os
import subprocess
import time
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tokenometer import publication


class WriterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        home = Path(temporary.name).resolve()
        self.root = home / "repo"
        self.root.mkdir()
        (self.root / "web").mkdir()
        # Isolate all Git configuration and signatures from the operator.
        env = patch.dict(os.environ, {"HOME": str(home), "PATH": os.environ["PATH"],
                                     "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                                     "GIT_ALLOW_PROTOCOL": "file"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@localhost")
        self.git("config", "gpg.format", "ssh")
        self.key = home / "writer"
        self.other = home / "other"
        for key in (self.key, self.other):
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-C", "", "-N", "", "-f", str(key)],
                           capture_output=True, check=True, timeout=10)
        self.anchor = self.commit(1, None)
        self.policy = f"v1 {self.anchor} 3 {int(time.time()) + 600} " + self.key.with_suffix(".pub").read_text().strip()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True,
                              check=True, text=True, timeout=10).stdout.strip()

    def commit(self, number, signer=True):
        from tests.test_automation import aggregate
        (self.root / "web/data.json").write_text(json.dumps(aggregate(total=number)))
        self.git("add", "--", "web/data.json")
        key = self.key if signer is True else signer
        self.git("-c", f"user.signingkey={key}", "commit", "-S" if key else "--no-gpg-sign", "-qm", "report")
        return self.git("rev-parse", "HEAD")

    def denied(self, revision, policy=None):
        with self.assertRaises(ValueError):
            publication.verify_writer(self.root, revision, self.policy if policy is None else policy)

    def test_signed_sequence_retry_and_limit(self):
        self.denied(self.anchor)
        for n in range(1, 4):
            sha = self.commit(n+1)
            for _ in range(2):
                self.assertEqual(publication.verify_writer(self.root, sha, self.policy), n)
        self.denied(self.commit(5))

    def test_untrusted_signature_and_signed_descendant(self):
        self.denied(self.commit(2, self.other))
        self.denied(self.commit(3))

    def test_unsigned_history(self):
        self.denied(self.commit(2, None))
        self.denied(self.commit(3))

    def test_signed_code_and_data_change(self):
        (self.root / "web/app.js").write_text("extra")
        self.git("add", "--", "web/app.js")
        self.denied(self.commit(2))

    def test_changed_anchor_policy_and_checkout(self):
        sha = self.commit(2)
        for bad in ("", "off", self.policy + "\n", self.policy.replace(" 3 ", " 999 "),
                    self.policy.replace(self.anchor, "a"*40), self.policy.replace("ssh-ed25519", "ssh-rsa")):
            self.denied(sha, bad)
        with patch.object(time, "time", return_value=time.time()+800):
            self.denied(sha)
        self.denied(self.anchor)
        (self.root / "web/extra").write_text("untracked")
        self.denied(sha)

    def test_signed_invalid_aggregate(self):
        (self.root / "web/data.json").write_text("{}")
        self.git("add", "-u")
        self.git("-c", f"user.signingkey={self.key}", "commit", "-S", "-qm", "invalid")
        self.denied(self.git("rev-parse", "HEAD"))
        self.denied(self.commit(3))

    def test_intermediate_aggregate_size_checked_before_loading(self):
        # The larger blob remains valid JSON. Under a small bound only the
        # first version fails. No large files are needed for this case.
        self.commit(222222)
        head = self.commit(3)
        limit = (self.root / "web/data.json").stat().st_size
        with patch("tokenometer.release_guard.MAX_FILE_BYTES", limit):
            with self.assertRaisesRegex(publication.PublicationError, "too_large"):
                publication.verify_writer(self.root, head, self.policy)

    def test_all_deploy_routes_recheck_current_main(self):
        sha = self.commit(2)
        with patch.dict(os.environ, GITHUB_REPOSITORY="Jabolo/tokenometer", GITHUB_SHA=sha,
                        GITHUB_REF="refs/heads/main", MILEAGE_WRITER_POLICY=self.policy):
            for event in ("push", "workflow_dispatch", "schedule"):
                with patch.dict(os.environ, GITHUB_EVENT_NAME=event):
                    with patch.object(publication, "current_main", return_value=True):
                        self.assertEqual(publication.authorize_upload(self.root), 1)
                    with patch.object(publication, "current_main", return_value=False):
                        with self.assertRaisesRegex(publication.PublicationError, "superseded"):
                            publication.authorize_upload(self.root)
            with patch.dict(os.environ, GITHUB_EVENT_NAME="pull_request"):
                with self.assertRaisesRegex(publication.PublicationError, "route"):
                    publication.authorize_upload(self.root)

    def test_deploy_step_fails_closed_before_cloudflare(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/check.yml").read_text()
        checks, deploy = workflow.split("\n  deploy:\n")
        self.assertNotIn("MILEAGE_WRITER_POLICY", checks)
        self.assertIn("fetch-depth: 0", deploy)
        self.assertEqual(deploy.count(" authorize-upload"), 1)
        self.assertLess(deploy.index(" current-main"), deploy.index(" authorize-upload"))
        self.assertLess(deploy.index(" authorize-upload"), deploy.index("uses: cloudflare/"))
        self.assertNotIn("continue-on-error", deploy)
        self.assertEqual(deploy.count("if: steps.revision.outputs.current == 'true'"), 3)


class PublicationTests(unittest.TestCase):
    sha = "a" * 40

    def run_record(self, ident=1, **fields):
        return {"id": ident, "head_sha": self.sha, "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "failure", "run_attempt": 1, **fields}

    def test_recovery_stops_after_three_attempts_and_after_success(self):
        args = {"sha": "a" * 40, "current_run": 4}
        self.assertTrue(publication.recovery_needed([self.run_record()], **args))
        self.assertFalse(publication.recovery_needed([self.run_record(run_attempt=3)], **args))
        self.assertFalse(publication.recovery_needed([self.run_record(conclusion="success")], **args))
        self.assertFalse(publication.recovery_needed([self.run_record(status="in_progress")], **args))
        self.assertTrue(publication.recovery_needed([
            self.run_record(4), self.run_record(head_sha="b" * 40, conclusion="success"),
            self.run_record(event="pull_request", conclusion="success")], **args))

    def jobs(self, run_id=1, attempt=1, *, recovery="success", check="success", deploy="failure",
             upload="failure", verify="skipped"):
        def job(index, name, conclusion, steps):
            return {"id": run_id * 10000 + attempt * 10 + index, "run_id": run_id,
                    "run_attempt": attempt, "head_sha": self.sha, "name": name,
                    "status": "completed", "conclusion": conclusion,
                    "steps": [] if conclusion == "skipped" else [
                        {"number": i, "name": title, "status": "completed", "conclusion": result}
                        for i, (title, result) in enumerate(steps, 1)]}

        return [job(1, "recovery", recovery, [("Set up job", "success"),
                                             ("Run actions/checkout@v6", recovery)]),
                job(2, "check", check, [("Validate public tree and aggregate", check)]),
                job(3, "deploy", deploy, [
                    ("Set up job", "success"),
                    ("Skip superseded revisions before uploading", "success"),
                    ("Publish static assets to Cloudflare Pages", upload),
                    ("Verify production content and privacy boundary", verify),
                    ("Complete job", "success")])]

    def history(self, *runs):
        current = self.run_record(99, event="schedule", status="in_progress", conclusion=None)
        return {"total_count": len(runs) + 1, "workflow_runs": [current, *runs]}

    def decide(self, history, jobs, *, latest=None, latest_main=None, calls=None, attempt="1"):
        heads = iter([self.sha, latest_main or self.sha])
        snapshots = iter([history, latest if latest is not None else history])
        pages = {f"repos/owner/repo/actions/runs/{key}/jobs?filter=all&per_page=100":
                 ({"total_count": len(value), "jobs": value} if isinstance(value, list) else value)
                 for key, value in jobs.items()}

        def api(path):
            if calls is not None:
                calls.append(path)
            if path == "repos/owner/repo/git/ref/heads/main":
                return {"object": {"sha": next(heads)}}
            if path == f"repos/owner/repo/actions/workflows/check.yml/runs?head_sha={self.sha}&branch=main&per_page=100":
                return next(snapshots)
            self.assertIn(path, pages)
            result = pages.pop(path)
            if isinstance(result, Exception):
                raise result
            return result

        with patch.dict(publication.os.environ, {
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": self.sha, "GITHUB_RUN_ID": "99",
            "GITHUB_RUN_ATTEMPT": attempt,
        }, clear=True), patch.object(publication, "_json_api", side_effect=api):
            return publication.scheduled_recovery()

    def test_verified_push_avoids_schedule_reads_in_either_order_without_using_dates(self):
        push = self.run_record(conclusion="success")
        noop = self.run_record(2, event="schedule", conclusion="success")
        verified = self.jobs(deploy="success", upload="success", verify="success")
        for runs in ((noop, push), (push, noop), (dict(noop, created_at="unknown"), push)):
            with self.subTest(runs=runs):
                calls = []
                self.assertFalse(self.decide(self.history(*runs), {1: verified}, calls=calls))
                self.assertEqual(len(calls), 3)
                self.assertIn("/runs/1/jobs?filter=all", calls[-1])

    def test_green_push_without_upload_needs_remaining_jobs_and_fresh_history(self):
        rows = self.history(self.run_record(2, event="schedule", conclusion="success"),
                            self.run_record(conclusion="success"))
        skipped = self.jobs(deploy="success", upload="skipped", verify="skipped")
        noop = self.jobs(2, check="skipped", deploy="skipped")
        calls = []
        self.assertTrue(self.decide(rows, {1: skipped, 2: noop}, calls=calls))
        self.assertEqual(len(calls), 6)
        self.assertEqual(calls[:2], calls[-2:][::-1])
        self.assertIn("/runs/1/jobs?", calls[2])
        self.assertIn("/runs/2/jobs?", calls[3])
        self.assertFalse(self.decide(rows, {1: skipped, 2: self.jobs(
            2, deploy="success", upload="success", verify="success")}))
        with self.assertRaises(OSError):
            self.decide(rows, {1: skipped, 2: OSError("missing evidence")})
        with self.assertRaises(OSError):
            self.decide(rows, {1: OSError("missing evidence")})

    def test_inconsistent_identities_hold_even_when_attempts_look_retryable(self):
        rows = self.history(self.run_record(), self.run_record(2, event="schedule"))
        first, second = self.jobs(), self.jobs(2)
        second[1]["id"] = first[1]["id"]
        self.assertFalse(self.decide(rows, {1: first, 2: second}))
        first[1]["head_branch"] = "feature"
        self.assertFalse(self.decide(self.history(self.run_record()), {1: first}))
        rows = self.history(self.run_record(workflow_id=7))
        rows["workflow_runs"][0]["workflow_id"] = 8
        self.assertFalse(self.decide(rows, {}))
        self.assertFalse(self.decide(self.history(self.run_record()), {1: self.jobs()},
                                     latest=self.history(self.run_record(run_attempt=True))))

    def test_invalid_revision_chain(self):
        for change in ("missing", "failed", "duplicate", "late", "collision", "pending"):
            jobs = self.jobs()
            steps = jobs[-1]["steps"]
            if change == "missing":
                del steps[1]
            elif change == "failed":
                steps[1]["conclusion"] = "failure"
            elif change == "duplicate":
                steps.append(dict(steps[1], number=6))
            elif change == "late":
                steps[1]["number"] = 6
            elif change == "collision":
                steps[0]["number"] = steps[2]["number"]
            else:
                steps[1]["status"] = "in_progress"
            self.assertFalse(self.decide(self.history(self.run_record()), {1: jobs}), change)

    def test_green_skips_need_a_successful_revision_check(self):
        rows = self.history(self.run_record(conclusion="success"))
        for state in ("missing", "failure", "skipped"):
            jobs = self.jobs(deploy="success", upload="skipped", verify="skipped")
            steps = jobs[-1]["steps"]
            if state == "missing":
                del steps[1]
            else:
                steps[1]["conclusion"] = state
            with self.subTest(state=state):
                self.assertFalse(self.decide(rows, {1: jobs}))

    def test_completed_jobs_with_unfinished_steps_block_recovery(self):
        rows = self.history(self.run_record(conclusion="success"))
        for pending in (None, "recovery", "check", "deploy"):
            with self.subTest(pending=pending):
                jobs = self.jobs(deploy="success", upload="skipped", verify="skipped")
                if pending is not None:
                    job = next(job for job in jobs if job["name"] == pending)
                    job["steps"][-1].update(status="in_progress", conclusion=None)
                self.assertEqual(self.decide(rows, {1: jobs}), pending is None)

    def test_completed_step_without_result_blocks_recovery(self):
        rows = self.history(self.run_record(conclusion="success"))
        for name in ("recovery", "check", "deploy"):
            with self.subTest(job=name):
                jobs = self.jobs(deploy="success", upload="skipped", verify="skipped")
                job = next(job for job in jobs if job["name"] == name)
                job["steps"][-1].update(conclusion=None)
                self.assertFalse(self.decide(rows, {1: jobs}))

    def test_snapshot_type_drift(self):
        for value in (True, 1.0):
            latest = self.history()
            latest["workflow_runs"][0]["run_attempt"] = value
            self.assertFalse(self.decide(self.history(), {}, latest=latest))

    def test_superseded_push_after_noop_still_needs_retry(self):
        rows = self.history(self.run_record(2, event="schedule", conclusion="success"),
                            self.run_record(conclusion="success"))
        pages = {2: self.jobs(2, check="skipped", deploy="skipped"),
                 1: self.jobs(deploy="success", upload="skipped", verify="skipped")}
        self.assertTrue(self.decide(rows, pages))
        pages[1] = self.jobs(deploy="success", upload="success", verify="success")
        self.assertFalse(self.decide(rows, pages))

    def test_failed_setup_with_skipped_release_is_retryable(self):
        jobs = self.jobs(upload="skipped", verify="skipped")
        jobs[-1]["steps"][0]["conclusion"] = "failure"
        jobs[-1]["steps"][1]["conclusion"] = "skipped"
        self.assertTrue(self.decide(self.history(self.run_record()), {1: jobs}))

    def test_skipped_release_after_setup_failure_still_needs_consistent_steps(self):
        for state in ("missing", "duplicate", "pending", "late", "unknown"):
            jobs = self.jobs(upload="skipped", verify="skipped")
            steps = jobs[-1]["steps"]
            steps[0]["conclusion"] = "failure"
            steps[1]["conclusion"] = "skipped"
            if state == "missing":
                del steps[1]
            elif state == "duplicate":
                steps.append(dict(steps[1], number=6))
            elif state == "pending":
                steps[1].update(status="in_progress", conclusion=None)
            elif state == "late":
                steps[1]["number"] = 6
            else:
                steps[1]["conclusion"] = "unknown"
            self.assertFalse(self.decide(self.history(self.run_record()), {1: jobs}), state)

    def test_reordered_snapshot_keeps_a_legitimate_retry(self):
        latest = self.history(self.run_record())
        latest["workflow_runs"].reverse()
        self.assertTrue(self.decide(self.history(self.run_record()), {1: self.jobs()}, latest=latest))

    def test_required_reads_propagate_transport_failure(self):
        ref = {"object": {"sha": self.sha}}
        rows = self.history(self.run_record())
        replies = [ref, rows, {"total_count": 3, "jobs": self.jobs()}, rows, ref]
        for index in range(len(replies)):
            with patch.dict(publication.os.environ, {
                "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": self.sha, "GITHUB_RUN_ID": "99",
            }, clear=True), patch.object(publication, "_json_api",
                                        side_effect=replies[:index] + [TimeoutError()]) as api:
                with self.assertRaises(TimeoutError):
                    publication.scheduled_recovery()
                self.assertEqual(api.call_count, index + 1)

    def test_only_main_release_records_can_suppress_a_retry(self):
        rows = self.history(self.run_record(),
                            self.run_record(2, event="workflow_dispatch", head_branch="feature", conclusion="success"),
                            self.run_record(3, event="pull_request", conclusion="success"),
                            self.run_record(4, head_sha="b" * 40, conclusion="success"))
        self.assertTrue(self.decide(rows, {1: self.jobs()}))
        self.assertTrue(self.decide(self.history(), {}))

    def test_active_runs_hold_before_job_lookup(self):
        for event in ("push", "workflow_dispatch", "schedule"):
            for status in ("queued", "in_progress", "waiting"):
                with self.subTest(event=event, status=status):
                    active = self.run_record(2, event=event, status=status, conclusion=None)
                    self.assertFalse(self.decide(self.history(self.run_record(), active), {}))

    def test_scheduled_noop_does_not_consume_attempt_budget(self):
        rows = self.history(self.run_record(), self.run_record(2, event="schedule", conclusion="success"),
                            self.run_record(3, event="workflow_dispatch"))
        self.assertTrue(self.decide(rows, {1: self.jobs(), 2: self.jobs(2, check="skipped", deploy="skipped"),
                                          3: self.jobs(3)}))

    def test_deploy_step_evidence_distinguishes_success_from_superseded_head(self):
        rows = self.history(self.run_record(conclusion="success"))
        self.assertFalse(self.decide(rows, {1: self.jobs(deploy="success", upload="success", verify="success")}))
        self.assertTrue(self.decide(rows, {1: self.jobs(deploy="success", upload="skipped", verify="skipped")}))
        # On main the deploy job runs after a successful check, even when
        # its upload and verification steps are later superseded.
        self.assertFalse(self.decide(rows, {1: self.jobs(deploy="skipped")}))

    def test_predeploy_checkout_failure_is_retryable_and_counts_toward_the_cap(self):
        for event in ("push", "workflow_dispatch", "schedule"):
            for result in ("failure", "cancelled", "timed_out"):
                with self.subTest(event=event, result=result):
                    run = self.run_record(event=event, conclusion=result)
                    failed = self.jobs(recovery=result, check="skipped", deploy="skipped")
                    self.assertTrue(self.decide(self.history(run), {1: failed}))
                    rows = self.history(run, self.run_record(2), self.run_record(3))
                    self.assertFalse(self.decide(rows, {1: failed, 2: self.jobs(2), 3: self.jobs(3)}))

    def test_impossible_dependency_chains_hold(self):
        for event in ("push", "workflow_dispatch", "schedule"):
            for result in ("failure", "cancelled", "timed_out", "skipped"):
                for check, deploy in (("success", "failure"), ("failure", "skipped"), ("skipped", "failure")):
                    with self.subTest(event=event, recovery=result, check=check, deploy=deploy):
                        jobs = self.jobs(recovery=result, check=check, deploy=deploy)
                        self.assertFalse(self.decide(self.history(self.run_record(event=event)), {1: jobs}))
            green = self.history(self.run_record(event=event, conclusion="success"))
            self.assertFalse(self.decide(green, {1: self.jobs(recovery="skipped", check="skipped", deploy="skipped")}))
            self.assertEqual(self.decide(green, {1: self.jobs(check="skipped", deploy="skipped")}), event == "schedule")
            rows = self.history(self.run_record(event=event))
            self.assertFalse(self.decide(rows, {1: self.jobs(check="failure", deploy="failure")}))
            self.assertFalse(self.decide(rows, {1: self.jobs(check="skipped", deploy="failure")}))

    def test_reruns_cannot_skip_a_failed_prerequisite_or_reuse_a_superseded_check(self):
        rows = self.history(self.run_record(run_attempt=2))
        failed = self.jobs(recovery="failure", check="skipped", deploy="skipped")
        rerun = self.jobs(attempt=2)
        self.assertFalse(self.decide(rows, {1: failed + rerun[1:]}))
        self.assertTrue(self.decide(rows, {1: failed + rerun}))
        failed_check = self.jobs(check="failure", deploy="skipped")
        self.assertTrue(self.decide(rows, {1: failed_check + rerun[1:]}))
        self.assertFalse(self.decide(rows, {1: failed_check + rerun[-1:]}))
        self.assertFalse(self.decide(rows, {1: self.jobs() + [rerun[0], rerun[-1]]}))
        self.assertFalse(self.decide(rows, {1: self.jobs() + self.jobs(attempt=2, recovery="failure")}))

    def test_scheduled_rerun_cannot_change_a_reused_gate_decision(self):
        rows = self.history(self.run_record(event="schedule", run_attempt=2))
        noop = self.jobs(check="skipped", deploy="skipped")
        rerun = self.jobs(attempt=2)
        self.assertFalse(self.decide(rows, {1: noop + rerun[1:]}))
        self.assertTrue(self.decide(rows, {1: noop + rerun}))
        green = self.history(self.run_record(event="schedule", run_attempt=2, conclusion="success"))
        skip = self.jobs(attempt=2, check="skipped", deploy="skipped")
        self.assertFalse(self.decide(green, {1: self.jobs() + skip[1:]}))
        self.assertTrue(self.decide(green, {1: self.jobs() + skip}))

    def test_confirmed_failure_of_check_upload_or_verification_allows_retry(self):
        for case in (dict(check="failure", deploy="skipped"), dict(upload="failure"),
                     dict(upload="success", verify="failure")):
            with self.subTest(case=case):
                self.assertTrue(self.decide(self.history(self.run_record()), {1: self.jobs(**case)}))
        rows = self.history(self.run_record(conclusion="cancelled"))
        self.assertTrue(self.decide(rows, {1: self.jobs(check="cancelled", deploy="skipped")}))

    def test_uncertain_upload_or_missing_or_duplicate_step_holds(self):
        rows = self.history(self.run_record())
        for case in (dict(upload="success", verify="skipped"), dict(upload="success", verify="cancelled"),
                     dict(upload="cancelled"), dict(upload="failure", verify="success")):
            with self.subTest(case=case):
                self.assertFalse(self.decide(rows, {1: self.jobs(**case)}))
        for change in ("missing", "duplicate", "pending", "order"):
            jobs = self.jobs()
            steps = jobs[-1]["steps"]
            if change == "missing":
                steps.pop(3)
            elif change == "duplicate":
                steps.append(steps[2])
            elif change == "pending":
                steps[2].update(status="in_progress", conclusion=None)
            else:
                steps[2]["number"] = 6
            with self.subTest(change=change):
                self.assertFalse(self.decide(rows, {1: jobs}))

    def test_attempt_cap_includes_deploy_only_rerun_and_prior_scheduled_attempts(self):
        run = self.run_record(2, event="schedule", run_attempt=2)
        jobs = self.jobs(2) + self.jobs(2, 2)[-1:]
        self.assertTrue(self.decide(self.history(run), {2: jobs}))
        self.assertFalse(self.decide(self.history(self.run_record(), run), {1: self.jobs(), 2: jobs}))
        noop = self.jobs(2, 3, check="skipped", deploy="skipped")
        rerun = dict(run, run_attempt=3, conclusion="success")
        self.assertFalse(self.decide(self.history(self.run_record(), rerun), {1: self.jobs(), 2: jobs + noop}))
        self.assertFalse(self.decide(self.history(run), {2: self.jobs(2, 2)}))

    def test_previous_verified_upload_is_not_repeated_after_failed_rerun(self):
        jobs = self.jobs(deploy="success", upload="success", verify="success") + self.jobs(attempt=2)
        self.assertFalse(self.decide(self.history(self.run_record(run_attempt=2)), {1: jobs}))

    def test_incomplete_or_duplicate_run_or_job_page_holds(self):
        rows = self.history(self.run_record())
        for count in (1, 3, 101, True, "2", None):
            with self.subTest(count=count):
                self.assertFalse(self.decide(dict(rows, total_count=count), {}))
        self.assertFalse(self.decide(self.history(self.run_record(), self.run_record()), {}))
        self.assertFalse(self.decide(self.history(*(self.run_record(i) for i in range(100, 200))), {}))
        for count in (2, 4, 101, True, "3", None):
            with self.subTest(job_count=count):
                self.assertFalse(self.decide(rows, {1: {"total_count": count, "jobs": self.jobs()}}))
        duplicate = self.jobs()
        duplicate[0]["id"] = duplicate[1]["id"]
        self.assertFalse(self.decide(rows, {1: duplicate}))
        self.assertFalse(self.decide(rows, {1: self.jobs()[:-1]}))
        self.assertFalse(self.decide(rows, {1: self.jobs() + [dict(self.jobs()[-1], id=999)]}))

    def test_contradictory_or_missing_evidence_does_not_authorize_recovery(self):
        for fields in (dict(conclusion="success"), dict(event=None), dict(head_branch=None),
                       dict(head_sha=None), dict(run_attempt=True), dict(run_attempt=0)):
            with self.subTest(fields=fields):
                self.assertFalse(self.decide(self.history(self.run_record(**fields)), {1: self.jobs()}))
        rows = self.history(self.run_record())
        self.assertFalse(self.decide(rows, {1: self.jobs()[1:]}))
        contradictory = self.jobs()
        contradictory[1].update(conclusion="skipped")
        self.assertFalse(self.decide(rows, {1: contradictory}))
        self.assertFalse(self.decide(self.history(self.run_record(run_attempt=3)), {}))

    def test_job_identity_and_race_guards(self):
        rows = self.history(self.run_record())
        for fields in (dict(run_id=2), dict(head_sha="b" * 40), dict(run_attempt=2),
                       dict(run_attempt=True), dict(status="in_progress")):
            jobs = self.jobs()
            jobs[1].update(fields)
            with self.subTest(fields=fields):
                self.assertFalse(self.decide(rows, {1: jobs}))
        changed = self.history(self.run_record(run_attempt=2))
        self.assertFalse(self.decide(rows, {1: self.jobs()}, latest=changed))
        self.assertFalse(self.decide(rows, {1: self.jobs()}, latest=dict(rows, total_count=3)))
        self.assertFalse(self.decide(rows, {1: self.jobs()}, latest_main="b" * 40))

    def test_missing_stale_or_rerun_current_gate_holds(self):
        self.assertFalse(self.decide({"total_count": 0, "workflow_runs": []}, {}))
        self.assertFalse(self.decide(self.history(), {}, attempt="2"))
        for fields in (dict(event="push"), dict(head_branch="feature"), dict(run_attempt=2),
                       dict(status="completed"), dict(head_sha="b" * 40)):
            rows = self.history()
            rows["workflow_runs"][0].update(fields)
            with self.subTest(fields=fields):
                self.assertFalse(self.decide(rows, {}))

    def test_stale_revisions_cannot_trigger_recovery_or_deploy(self):
        with patch.dict(publication.os.environ, {
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": "a" * 40,
        }), patch.object(publication, "_json_api", return_value={"object": {"sha": "b" * 40}}):
            self.assertFalse(publication.current_main())
            self.assertFalse(publication.scheduled_recovery())

    def test_production_must_match_all_assets_headers_and_private_boundary(self):
        headers = {"Content-Security-Policy": "default-src 'self'", "Cache-Control": "no-store"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "web").mkdir()
            for name in ("data.json", "index.html", "app.js", "styles.css", "favicon.svg", "404.html"):
                (root / "web" / name).write_bytes(b"expected")
            def response(path):
                return (404, headers, b"missing") if path.startswith(("/.", "/tokenometer/")) else (200, headers, b"expected")
            with patch("tokenometer.release_guard.validate_aggregate_file"), patch.object(
                    publication, "_public_get", side_effect=response):
                publication.verify_production(root)
            for path, result in (("/data.json", (200, headers, b"old")),
                                 ("/app.js", (200, headers, b"old")),
                                 ("/data.json", (200, {}, b"expected")),
                                 ("/.git/config", (200, headers, b"expected"))):
                with self.subTest(path=path), patch("tokenometer.release_guard.validate_aggregate_file"), patch.object(
                        publication, "_public_get", side_effect=lambda p: result if p == path else response(p)):
                    with self.assertRaises(ValueError):
                        publication.verify_production(root)
