"""Generic release delegation to an independently authorized GitHub Actions workflow.

No host shell, deployment credentials, arbitrary workflow paths, or app controllers.
Existing zero-argument release tools remain unchanged.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

TOKEN = Path("/run/crew-secrets/release_github_token")
JOURNAL = Path("/audit/generic-release")
QUALIFICATION = "release-qualification.yml"
WORKFLOW = "production-release.yml"
BRANCH = "main"
ENVIRONMENT = "production"
SHA = re.compile(r"[a-f0-9]{40}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}\Z")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")


class ReleaseError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ReleaseError("github_redirect_refused")


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _owner():
    owner = os.environ.get("CREW_GENERIC_RELEASE_OWNER", "")
    if not OWNER.fullmatch(owner) or not TOKEN.is_file():
        raise ReleaseError("generic_release_not_operator_configured")
    return owner


def _repo(repository):
    owner = _owner()
    if not isinstance(repository, str) or not REPO.fullmatch(repository):
        raise ReleaseError("invalid_repository")
    org, name = repository.split("/")
    if org.lower() != owner.lower() or name in (".", ".."):
        raise ReleaseError("repository_not_authorized")
    return repository.lower()


def _api(repo, endpoint, payload=None):
    # Only internal, bounded endpoint templates are passed here. No redirect,
    # caller URL or token in output. The separately provisioned GitHub token
    # restricts repository access and Actions rights independently of the tool.
    try:
        token = TOKEN.read_text().strip()
        if not token:
            raise ReleaseError("generic_release_not_operator_configured")
        req = Request(
            "https://api.github.com/repos/" + repo + endpoint,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"},
            method="GET" if payload is None else "POST",
        )
        with build_opener(NoRedirect()).open(req, timeout=20) as response:
            raw = response.read(2_097_153)
            if len(raw) > 2_097_152:
                raise ReleaseError("github_response_too_large")
            return json.loads(raw) if raw else {}
    except HTTPError as exc:
        raise ReleaseError("github_http_" + str(exc.code)) from None
    except (OSError, URLError, ValueError, UnicodeError):
        raise ReleaseError("github_request_failed") from None


def _check(condition, error):
    if not condition:
        raise ReleaseError(error)


def _workflow(repo, filename, revision):
    workflow = _api(repo, "/actions/workflows/" + filename)
    expected = ".github/workflows/" + filename
    _check(workflow.get("path") == expected and workflow.get("state") == "active"
           and type(workflow.get("id")) is int and workflow["id"] > 0,
           "required_workflow_unavailable")
    blob = _api(repo, "/contents/" + expected + "?ref=" + revision)
    _check(blob.get("type") == "file" and bool(SHA.fullmatch(str(blob.get("sha", "")))),
           "workflow_blob_unverified")
    return workflow["id"], blob["sha"]


def _id(repo, revision):
    return _hash({"repository": repo, "revision": revision})


def _journal_path(repo, revision):
    return JOURNAL / (_id(repo, revision) + ".json")


def _plan(repository):
    repo = _repo(repository)
    meta = _api(repo, "")
    _check(str(meta.get("full_name", "")).lower() == repo and meta.get("default_branch") == BRANCH
           and not meta.get("archived") and not meta.get("disabled"), "repository_unavailable")
    branch = _api(repo, "/branches/main")
    revision = branch.get("commit", {}).get("sha", "")
    _check(bool(SHA.fullmatch(str(revision))) and branch.get("protected") is True,
           "protected_main_required")
    gate, gate_blob = _workflow(repo, QUALIFICATION, revision)
    release, release_blob = _workflow(repo, WORKFLOW, revision)
    env = _api(repo, "/environments/" + ENVIRONMENT)
    _check(env.get("name") == ENVIRONMENT, "authorized_production_environment_required")
    runs = _api(repo, f"/actions/workflows/{gate}/runs?event=push&branch=main&head_sha={revision}&per_page=10")
    candidates = [r for r in runs.get("workflow_runs", [])
                  if r.get("head_sha") == revision and r.get("head_branch") == BRANCH
                  and r.get("event") == "push" and r.get("workflow_id") == gate]
    _check(bool(candidates), "qualification_missing")
    run = candidates[0]  # GitHub returns newest first; don't ignore a newer failed run.
    _check(run.get("status") == "completed" and run.get("conclusion") == "success"
           and type(run.get("id")) is int and type(run.get("run_attempt")) is int,
           "qualification_not_green")
    jobs = _api(repo, f"/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
    _check(any(j.get("name") == "release-qualification" and j.get("status") == "completed"
               and j.get("conclusion") == "success" for j in jobs.get("jobs", [])),
           "qualification_job_missing_or_failed")
    plan = {"repository": repo, "revision": revision, "environment": ENVIRONMENT,
            "qualification_run": run["id"], "qualification_attempt": run["run_attempt"],
            "qualification_blob": gate_blob, "release_workflow_id": release,
            "release_workflow_blob": release_blob, "release_id": _id(repo, revision)}
    return {**plan, "plan_digest": _hash(plan)}


def _error(exc):
    return {"ok": False, "error": str(exc) if isinstance(exc, ReleaseError)
            else "generic_release_failed_closed"}


def plan(repository):
    try:
        p = _plan(repository)
        return {"ok": True, **p, "already_requested": _journal_path(p["repository"], p["revision"]).exists()}
    except (ReleaseError, OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        return _error(exc)


def start(repository, plan_digest):
    """Consume one exact plan; uncertain dispatch is never automatically replayed."""
    try:
        _check(isinstance(plan_digest, str) and bool(DIGEST.fullmatch(plan_digest)), "invalid_plan_digest")
        p = _plan(repository)
        _check(p["plan_digest"] == plan_digest, "release_plan_changed")
        JOURNAL.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = _journal_path(p["repository"], p["revision"])
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            return {"ok": False, "error": "release_already_requested", "release_id": p["release_id"]}
        with os.fdopen(fd, "w") as f:
            json.dump({**p, "requested_at": int(time.time())}, f)
            f.flush()
            os.fsync(f.fileno())
        # Persist the directory entry before any network mutation.
        directory_fd = os.open(JOURNAL, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        # Even a timeout after the POST may have dispatched it. The journal stays.
        try:
            _api(p["repository"], f"/actions/workflows/{p['release_workflow_id']}/dispatches",
                 {"ref": BRANCH, "inputs": {"revision": p["revision"], "release_id": p["release_id"]}})
        except (ReleaseError, OSError, TypeError, ValueError):
            return {"ok": False, "error": "dispatch_outcome_unknown", "release_id": p["release_id"]}
        return {"ok": True, "state": "requested", "release_id": p["release_id"], "revision": p["revision"]}
    except (ReleaseError, OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        return _error(exc)


def status(repository, revision):
    try:
        repo = _repo(repository)
        _check(isinstance(revision, str) and bool(SHA.fullmatch(revision)), "invalid_revision")
        path = _journal_path(repo, revision)
        _check(path.is_file() and not path.is_symlink(), "release_not_requested")
        p = json.loads(path.read_text())
        _check(p["repository"] == repo and p["revision"] == revision
               and p["release_id"] == _id(repo, revision)
               and type(p["release_workflow_id"]) is int and p["release_workflow_id"] > 0,
               "release_journal_invalid")
        runs = _api(repo, f"/actions/workflows/{p['release_workflow_id']}/runs?event=workflow_dispatch&head_sha={revision}&per_page=100")
        matches = [r for r in runs.get("workflow_runs", []) if
                   r.get("display_title") == "CREW release " + p["release_id"]
                   and r.get("head_sha") == revision and r.get("head_branch") == BRANCH
                   and r.get("event") == "workflow_dispatch"
                   and r.get("workflow_id") == p["release_workflow_id"]]
        if len(matches) != 1:
            return {"ok": True, "state": "pending_or_unknown", "matches": len(matches)}
        run = matches[0]
        _check(type(run.get("id")) is int and run["id"] > 0, "release_run_unverified")
        result = {"ok": True, "run_id": run.get("id"), "revision": revision,
                  "state": run.get("status"), "conclusion": run.get("conclusion")}
        if run.get("status") != "completed":
            return result
        if run.get("conclusion") != "success":
            return {**result, "state": "failed", "rollback": "inspect_workflow_receipt"}
        # Do not confuse a green CI run with a production deployment. Require an
        # exact deployment record and a success status linked to this Actions run.
        deployments = _api(repo, f"/deployments?sha={revision}&environment={ENVIRONMENT}&per_page=100")
        link = f"https://github.com/{repo}/actions/runs/{run['id']}"
        for d in deployments:
            if d.get("sha") != revision or d.get("environment") != ENVIRONMENT:
                continue
            states = _api(repo, f"/deployments/{int(d['id'])}/statuses?per_page=1")
            if states and states[0].get("state") == "success":
                urls = (states[0].get("log_url", ""), states[0].get("target_url", ""))
                if any(isinstance(u, str) and (u.lower() == link or u.lower().startswith(link + "/")) for u in urls):
                    return {**result, "state": "deployment_reported_success", "deployment_id": d["id"],
                            "rollback": "workflow_owned"}
        return {**result, "state": "production_deployment_unverified"}
    except (ReleaseError, OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        return _error(exc)
