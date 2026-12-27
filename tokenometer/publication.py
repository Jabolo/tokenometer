"""Bounded deployment recovery and public, aggregate-only production checks."""
from __future__ import annotations

import argparse
import base64
import subprocess
import tempfile
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PRODUCTION = "https://aimilage.michaljablonski.dev"
MAX_ATTEMPTS = 3
MAX_RESPONSE_BYTES = 16 * 1024 * 1024


class PublicationError(ValueError):
    """An operator-visible fixed failure code; never request or response data."""


def recovery_needed(runs: list[dict], *, sha: str, current_run: int) -> bool:
    """Evaluate prefiltered attempts only. Raw API runs require scheduled_recovery."""
    previous = [run for run in runs if run["id"] != current_run
                and run["head_sha"] == sha and run["event"] != "pull_request"]
    if any(run["status"] != "completed" for run in previous):
        return False
    if any(run["conclusion"] == "success" for run in previous):
        return False
    return sum(run.get("run_attempt", 1) for run in previous) < MAX_ATTEMPTS


def _page(result: dict, key: str) -> list[dict]:
    """Only a complete, single-page snapshot can authorize a retry."""
    rows, count = result[key], result["total_count"]
    if (type(count) is not int or not isinstance(rows, list) or not len(rows) == count <= 100
            or any(type(row["id"]) is not int or row["id"] < 1 for row in rows)
            or len({row["id"] for row in rows}) != count):
        raise PublicationError("incomplete_action_history")
    return rows


def _deployment(jobs: dict, event: str) -> str:
    """Distinguish a known failure or skip from a possibly completed upload."""
    recovery = jobs["recovery"]["conclusion"]
    check = jobs["check"]["conclusion"]
    deploy = jobs["deploy"]
    failed = {"failure", "cancelled", "timed_out"}
    # Both jobs use needs. A failed prerequisite prevents every downstream
    # job from running. Only a successful scheduled gate can choose a no-op.
    if recovery != "success":
        if recovery in failed and check == deploy["conclusion"] == "skipped":
            return "retry"
        return "unknown"
    if check == "skipped":
        return "noop" if event == "schedule" and deploy["conclusion"] == "skipped" else "unknown"
    if check in failed:
        return "retry" if deploy["conclusion"] == "skipped" else "unknown"
    if check != "success" or deploy["conclusion"] == "skipped":
        return "unknown"

    # A superseded head can have a green deploy job with both steps skipped.
    names = ("Skip superseded revisions before uploading",
             "Publish static assets to Cloudflare Pages",
             "Verify production content and privacy boundary")
    steps = [s for s in deploy["steps"] if s["name"] in names]
    numbers = [s["number"] for s in deploy["steps"]]
    if (tuple(s["name"] for s in steps) != names
            or any(s["status"] != "completed" for s in steps)
            or any(type(n) is not int or n < 1 for n in numbers)
            or len(set(numbers)) != len(numbers)
            or not steps[0]["number"] < steps[1]["number"] < steps[2]["number"]):
        return "unknown"
    guard, upload, verify = (s["conclusion"] for s in steps)
    # A setup or revision check failure can skip both release steps.
    # An attempted upload or green job always requires a successful guard.
    if guard != "success" and not (deploy["conclusion"] in failed
                                   and guard in failed | {"skipped"}
                                   and upload == verify == "skipped"):
        return "unknown"
    if upload == verify == "success":
        return "verified"
    if upload == verify == "skipped":
        return "retry"
    if deploy["conclusion"] == "failure" and (upload, verify) in {
            ("failure", "skipped"), ("success", "failure")}:
        return "retry"
    return "unknown"


def _retry_allowed(runs: list[dict], *, sha: str, current_run: int, read_jobs) -> bool:
    """Count real main attempts, including reruns hidden by a later no-op."""
    previous = [r for r in runs if r["id"] != current_run and r["event"] != "pull_request"]
    if any(r["event"] not in {"push", "workflow_dispatch", "schedule"}
           or not re.fullmatch(r"[a-f0-9]{40}", r["head_sha"])
           or not isinstance(r["head_branch"], str) or not r["head_branch"] for r in previous):
        return False
    main = [r for r in previous if r["head_sha"] == sha and r["head_branch"] == "main"]
    terminal = {"success", "failure", "cancelled", "timed_out"}
    if any(r["status"] != "completed" or r["conclusion"] not in terminal
           or not 1 <= r["run_attempt"] <= 100 for r in main):
        return False
    if sum(r["run_attempt"] for r in main if r["event"] != "schedule") >= MAX_ATTEMPTS:
        return False

    # Inspect likely proof first, independent of API order and wall clocks.
    # A green push can still have skipped the upload. Only job evidence
    # can distinguish it from a verified deployment.
    def priority(run):
        return run["conclusion"] != "success" or run["event"] == "schedule"

    attempts = 0
    seen_jobs = set()
    for run in sorted(main, key=priority):
        count = run["run_attempt"]
        groups = {i: {} for i in range(1, count + 1)}
        for job in _page(read_jobs(run["id"]), "jobs"):
            number, name = job["run_attempt"], job["name"]
            if (type(number) is not int or number not in groups or name in groups[number]
                    or type(job["run_id"]) is not int or job["run_id"] != run["id"]
                    or job["id"] in seen_jobs or job.get("head_branch", "main") != "main"
                    or job["head_sha"] != sha or job["status"] != "completed"
                    or name not in {"recovery", "check", "deploy"} or job["conclusion"] not in terminal | {"skipped"}
                    or not isinstance(job["steps"], list)
                    or any(step["status"] != "completed" or step["conclusion"] not in terminal | {"skipped"}
                           for step in job["steps"])
                    or (job["conclusion"] == "skipped" and job["steps"])):
                return False
            seen_jobs.add(job["id"])
            groups[number][name] = job
        for number, jobs in groups.items():
            # A partial rerun may omit only a successful prefix of the chain.
            # Rerunning recovery invalidates any earlier check result.
            if number > 1 and "recovery" not in jobs:
                prior = groups[number - 1]
                if prior["recovery"]["conclusion"] != "success":
                    return False
                jobs["recovery"] = prior["recovery"]
                prior_check = prior["check"]["conclusion"]
                if "check" not in jobs:
                    if prior_check != "success":
                        return False
                    jobs["check"] = prior["check"]
                elif (jobs["check"]["conclusion"] == "skipped") != (prior_check == "skipped"):
                    # Reusing the same schedule gate cannot change its decision.
                    return False
            if jobs.keys() != {"recovery", "check", "deploy"}:
                return False
            if number == count:
                green = all(j["conclusion"] in {"success", "skipped"} for j in jobs.values())
                if green != (run["conclusion"] == "success"):
                    return False
            outcome = _deployment(jobs, run["event"])
            if outcome in {"verified", "unknown"}:
                return False
            if outcome == "retry":
                attempts += 1
                if attempts >= MAX_ATTEMPTS:
                    return False
    return True


def _json_api(path: str) -> dict:
    request = Request("https://api.github.com/" + path, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json", "User-Agent": "tokenometer-publication",
    })
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def workflow_context() -> tuple[str, str]:
    repo, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        raise ValueError("invalid_workflow_context")
    return repo, sha


def current_main() -> bool:
    repo, sha = workflow_context()
    return _json_api(f"repos/{repo}/git/ref/heads/main")["object"]["sha"] == sha


def scheduled_recovery() -> bool:
    repo, sha = workflow_context()
    if not current_main():
        return False
    if os.environ.get("GITHUB_RUN_ATTEMPT", "1") != "1":
        return False
    current = int(os.environ["GITHUB_RUN_ID"])
    path = f"repos/{repo}/actions/workflows/check.yml/runs?head_sha={sha}&branch=main&per_page=100"

    def read_jobs(run_id: int) -> dict:
        return _json_api(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=all&per_page=100")

    def read_history():
        runs = _page(_json_api(path), "workflow_runs")
        if any(type(r["run_attempt"]) is not int for r in runs):
            raise PublicationError("invalid_run_attempt")
        # The URL scopes the workflow. Reject inconsistent response identities.
        if any("workflow_id" in r for r in runs):
            if (any(type(r["workflow_id"]) is not int or r["workflow_id"] < 1 for r in runs)
                    or len({r["workflow_id"] for r in runs}) != 1):
                raise PublicationError("invalid_workflow_identity")
        # Compare complete snapshots independent of API row order.
        return sorted(runs, key=lambda run: run["id"])

    try:
        runs = read_history()
        gate = next((r for r in runs if r["id"] == current), None)
        if (not gate or gate["event"] != "schedule" or gate["head_branch"] != "main"
                or gate["head_sha"] != sha or gate["status"] != "in_progress"
                or gate["conclusion"] is not None or gate["run_attempt"] != 1):
            return False
        if not _retry_allowed(runs, sha=sha, current_run=current, read_jobs=read_jobs):
            return False
        # A new attempt or main change while reading jobs invalidates the decision.
        return runs == read_history() and current_main()
    except (KeyError, TypeError, PublicationError):
        return False


def verify_writer(root: Path, sha: str, policy: str) -> int:
    """Authorize a bounded chain from an externally approved revision.

    The deploy job owns the policy. Git signs both the tree and the parent.
    Every intervening commit must be a signed, regular aggregate change.
    This gate does not approve data quality or protect the Git ref itself.
    """
    from .release_guard import MAX_FILE_BYTES, validate_aggregate_file

    match = re.fullmatch(
        r"v1 ([0-9a-f]{40}) ([1-9][0-9]{0,2}) ([1-9][0-9]{9}) ssh-ed25519 ([A-Za-z0-9+/]{68})",
        policy,
    )
    if not match or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise PublicationError("writer_policy_invalid")
    anchor, count, expires, key = match.groups()
    if (int(count) > 168 or int(expires) <= time.time()
            or not base64.b64decode(key, validate=True).startswith(
                b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20")):
        raise PublicationError("writer_policy_inactive")
    if sha == anchor:
        raise PublicationError("writer_update_missing")

    def git(*args: str) -> bytes:
        try:
            return subprocess.run(
                ["git", "--no-replace-objects", *args], cwd=root, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=10,
                env={k: v for k, v in os.environ.items() if k not in {"GH_TOKEN", "MILEAGE_WRITER_POLICY"}},
            ).stdout
        except (OSError, subprocess.SubprocessError):
            raise PublicationError("writer_verification_failed") from None

    if (git("rev-parse", "--verify", "HEAD").strip() != sha.encode()
            or git("status", "--porcelain", "--untracked-files=all", "--ignored", "--", "web")):
        raise PublicationError("writer_checkout_mismatch")
    with tempfile.TemporaryDirectory() as folder:
        allowed = Path(folder).resolve() / "allowed"
        allowed.write_text(f"publisher ssh-ed25519 {key}\n", encoding="ascii")
        revision = sha
        for depth in range(1, int(count) + 1):
            headers = git("cat-file", "commit", revision).split(b"\n\n", 1)[0].splitlines()
            parents = [line[7:] for line in headers if line.startswith(b"parent ")]
            signatures = [line for line in headers if line.startswith(b"gpgsig")]
            if (len(parents) != 1 or not re.fullmatch(b"[0-9a-f]{40}", parents[0])
                    or signatures != [b"gpgsig -----BEGIN SSH SIGNATURE-----"]):
                raise PublicationError("writer_history_invalid")
            parent = parents[0].decode("ascii")
            git("-c", "gpg.format=ssh", "-c", f"gpg.ssh.allowedSignersFile={allowed}",
                "-c", "gpg.minTrustLevel=fully", "verify-commit", revision)
            change = git("diff-tree", "-r", "--raw", "--no-abbrev", "--no-renames",
                         "--no-commit-id", "-z", parent, revision)
            if not re.fullmatch(rb":100644 100644 [0-9a-f]{40} [0-9a-f]{40} M\x00web/data\.json\x00", change):
                raise PublicationError("writer_scope_invalid")
            blob = revision + ":web/data.json"
            if int(git("cat-file", "-s", blob)) > MAX_FILE_BYTES:
                raise PublicationError("writer_aggregate_too_large")
            candidate = allowed.with_name("data.json")
            candidate.write_bytes(git("cat-file", "blob", blob))
            validate_aggregate_file(candidate)
            if parent == anchor:
                break
            revision = parent
        else:
            raise PublicationError("writer_anchor_missing")
    validate_aggregate_file(root / "web/data.json")
    if (git("show", sha + ":web/data.json") != (root / "web/data.json").read_bytes()
            or git("rev-parse", "--verify", "HEAD").strip() != sha.encode()
            or int(expires) <= time.time()):
        raise PublicationError("writer_checkout_mismatch")
    return depth


def authorize_upload(root: Path) -> int:
    repo, sha = workflow_context()
    if (repo != "Jabolo/tokenometer" or os.environ.get("GITHUB_REF") != "refs/heads/main"
            or os.environ.get("GITHUB_EVENT_NAME") not in {"push", "workflow_dispatch", "schedule"}):
        raise PublicationError("writer_route_invalid")
    depth = verify_writer(root, sha, os.environ.get("MILEAGE_WRITER_POLICY", ""))
    if not current_main():
        raise PublicationError("writer_superseded")
    return depth


def _public_get(path: str) -> tuple[int, object, bytes]:
    request = Request(PRODUCTION + path, headers={"Cache-Control": "no-cache",
                                                "User-Agent": "tokenometer-publication"})
    try:
        response = urlopen(request, timeout=20)
    except HTTPError as error:
        response = error
    with response:
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise PublicationError("response_too_large")
        return response.code, response.headers, body


def verify_production(root: Path) -> None:
    """Compare served data and assets with the committed public tree."""
    from .release_guard import validate_aggregate_file
    validate_aggregate_file(root / "web/data.json")
    for name in ("data.json", "index.html", "app.js", "styles.css", "favicon.svg", "404.html"):
        status, headers, body = _public_get("/" + name)
        if status != 200 or body != (root / "web" / name).read_bytes():
            raise PublicationError("public_content_mismatch_" + name.replace(".", "_"))
        if "default-src 'self'" not in headers.get("Content-Security-Policy", ""):
            raise PublicationError("public_csp_missing_" + name.replace(".", "_"))
        if name == "data.json" and "no-store" not in headers.get("Cache-Control", ""):
            raise PublicationError("public_data_cache_policy_invalid")
    for path in ("/.local/", "/.git/config", "/tokenometer/automation.py"):
        if _public_get(path)[0] != 404:
            raise PublicationError("private_path_not_404")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("recovery-needed", "current-main", "authorize-upload", "verify"))
    parser.add_argument("--root", type=Path, default=Path("."))
    args = parser.parse_args()
    try:
        if args.command == "authorize-upload":
            depth = authorize_upload(args.root)
            print(f"Verified aggregate writer at update {depth}")
        elif args.command in {"recovery-needed", "current-main"}:
            needed = scheduled_recovery() if args.command == "recovery-needed" else current_main()
            key = "needed" if args.command == "recovery-needed" else "current"
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write(key + "=" + str(needed).lower() + "\n")
            print("Publication gate: " + ("proceed" if needed else "skipped"))
        else:
            # Allow bounded propagation time. No data collection or Git writes.
            for attempt in range(6):
                try:
                    verify_production(args.root)
                    print("Production content, headers and private-path checks: PASS")
                    return 0
                except (ValueError, URLError, TimeoutError) as error:
                    if attempt == 5:
                        if isinstance(error, PublicationError):
                            raise
                        raise PublicationError("production_verification_failed") from None
                    time.sleep(10)
        return 0
    except PublicationError as error:
        print("Publication check failed: " + str(error))
        return 1
    except (OSError, ValueError, KeyError, TypeError):
        # Do not print API bodies, request headers or exception text.
        print("Publication check failed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
