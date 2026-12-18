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
    def run_record(self, ident=1, **fields):
        return {"id": ident, "head_sha": "a" * 40, "event": "push",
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

    def test_scheduled_noop_success_is_not_a_successful_deployment(self):
        scheduled = self.run_record(2, event="schedule", conclusion="success")
        with patch.dict(publication.os.environ, {
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "3",
        }), patch.object(publication, "_json_api", side_effect=[
            {"object": {"sha": "a" * 40}},
            {"total_count": 3, "workflow_runs": [self.run_record(), scheduled, self.run_record(3)]},
            {"jobs": [{"name": "check", "conclusion": "skipped"}]},
        ]):
            self.assertTrue(publication.scheduled_recovery())

    def test_scheduled_recovery_counts_previous_real_recovery(self):
        with patch.dict(publication.os.environ, {
            "GITHUB_REPOSITORY": "owner/repo", "GITHUB_SHA": "a" * 40, "GITHUB_RUN_ID": "3",
        }), patch.object(publication, "_json_api", side_effect=[
            {"object": {"sha": "a" * 40}},
            {"total_count": 2, "workflow_runs": [self.run_record(2, event="schedule", run_attempt=3)]},
            {"jobs": [{"name": "check", "conclusion": "failure"}]},
        ]):
            self.assertFalse(publication.scheduled_recovery())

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
