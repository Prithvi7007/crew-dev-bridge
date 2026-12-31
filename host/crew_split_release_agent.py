"""Fixed CREW Split release trigger. Independent root owner installs and approves.

An MCP request contains exactly one operation, never a path, shell, SHA, image,
credential, approval or script. Root-approved bytes are copied into a private
one-use job before execution. There is no enrollment or recovery write API.
"""
from __future__ import annotations

import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request

REPOSITORY = "Prithvi7007/crew-split"
CONFIG = Path("/etc/crew-split-release")
STATE = Path("/var/lib/crew-split-release")
SOCKET = Path("/run/crew-split-release/release.sock")
ACTIVE = Path("/opt/crew-split/ACTIVE_RELEASE")
BRIDGE_UID = 10001
SOCKET_GROUP = 986
OWNER_UID = 0
SHA = re.compile(r"[a-f0-9]{40}\Z")
DIGEST = re.compile(r"[a-f0-9]{64}\Z")
APPROVAL_ID = re.compile(r"[a-f0-9]{32}\Z")
IMAGE = re.compile(r"sha256:[a-f0-9]{64}\Z")
KEYS = {"version", "repository", "approval_id", "pr", "previous_sha", "merged_sha",
        "tested_head", "tree_sha", "image_id", "acceptance_sha256",
        "script_sha256", "proof_sha256", "expires_epoch"}
OPS = ("capabilities", "plan", "start", "status")
MAX_REQUEST = 4096
MAX_RESPONSE = 8192
LOCK = threading.Lock()


class GateError(Exception):
    """Only stable error codes may be returned to the MCP client."""


def need(condition, code):
    if not condition:
        raise GateError(code)


def strict_json(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            need(key not in result, "duplicate_json_key")
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique)


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def secure_dir(path, private=False):
    need(path.is_absolute() and path.resolve() == path, "unsafe_directory")
    for parent in (path, *path.parents):
        s = parent.lstat()
        need(stat.S_ISDIR(s.st_mode) and s.st_uid == OWNER_UID and not s.st_mode & 0o022,
             "unsafe_directory")
    if private:
        need(not path.stat().st_mode & 0o077, "directory_not_private")


def read_file(path, limit=1024 * 1024, private=True):
    secure_dir(path.parent, private=private)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        s = os.fstat(fd)
        need(stat.S_ISREG(s.st_mode) and s.st_uid == OWNER_UID and s.st_nlink == 1,
             "unsafe_input")
        need(not s.st_mode & (0o077 if private else 0o022), "unsafe_input_mode")
        need(0 < s.st_size <= limit, "input_size")
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read(limit + 1)
        need(len(data) == s.st_size, "input_changed")
        return data
    finally:
        os.close(fd)


def fsync_dir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_bytes(path, data):
    secure_dir(path.parent, private=True)
    fd, tmp = tempfile.mkstemp(prefix=".write-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        fsync_dir(path.parent)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_state(state):
    atomic_bytes(STATE / "current.json", (json.dumps(state, sort_keys=True) + "\n").encode())


def current_state():
    path = STATE / "current.json"
    if not path.exists() and not path.is_symlink():
        # A missing journal with claimed jobs is not an invitation to retry.
        need(not any(STATE.glob("job-*")), "journal_missing")
        return {"state": "idle"}
    x = strict_json(read_file(path, 32768))
    need(isinstance(x, dict) and x.get("state") in
         {"idle", "queued", "running", "passed", "failed", "interrupted"}, "journal_invalid")
    return x


def active_revision():
    value = read_file(ACTIVE, 256, private=False).decode("ascii").strip()
    need(match(SHA, value), "active_revision_unproved")
    return value


def validate_approval(approval, proof, script_bytes, proof_bytes, now, active):
    need(isinstance(approval, dict) and set(approval) == KEYS, "approval_schema")
    a = approval
    need(type(a["version"]) is int and a["version"] == 1 and a["repository"] == REPOSITORY,
         "approval_target")
    need(match(APPROVAL_ID, a["approval_id"]) and type(a["pr"]) is int and a["pr"] > 0,
         "approval_identity")
    need(all(match(SHA, a[k]) for k in ("previous_sha", "merged_sha", "tested_head", "tree_sha"))
         and a["previous_sha"] == active and a["merged_sha"] != active, "revision_mismatch")
    need(match(IMAGE, a["image_id"]) and all(match(DIGEST, a[k]) for k in
         ("acceptance_sha256", "script_sha256", "proof_sha256")), "artifact_pin")
    need(sha256(script_bytes) == a["script_sha256"] and sha256(proof_bytes) == a["proof_sha256"],
         "artifact_hash_mismatch")
    need(type(a["expires_epoch"]) is int and now < a["expires_epoch"] <= now + 900,
         "approval_expired_or_invalid")
    need(isinstance(proof, dict), "merge_proof_schema")
    retrieved = proof.get("retrieved_epoch")
    need(type(retrieved) is int and 0 <= now-retrieved <= 900 and
         a["expires_epoch"] <= retrieved+900, "merge_proof_stale")
    expected = {
        "repo": REPOSITORY,
        "main": {"sha": a["merged_sha"], "tree": a["tree_sha"],
                 "parents": [a["previous_sha"], a["tested_head"]]},
        "head": {"sha": a["tested_head"], "tree": a["tree_sha"]},
        "pr": {"number": a["pr"], "merged": True, "merge_commit_sha": a["merged_sha"],
               "head_sha": a["tested_head"], "base_sha": a["previous_sha"], "base_ref": "main"},
        "retrieved_epoch": retrieved,
    }
    need(proof == expected and type(proof["pr"]["number"]) is int
         and proof["pr"]["merged"] is True, "merge_proof_mismatch")
    return a


def load_approval():
    secure_dir(CONFIG, private=True)
    script = read_file(CONFIG / "promote.sh")
    proof_bytes = read_file(CONFIG / "merge-proof.json", 100000)
    approval = strict_json(read_file(CONFIG / "approved.json", 32768))
    proof = strict_json(proof_bytes)
    a = validate_approval(approval, proof, script, proof_bytes, int(time.time()), active_revision())
    claimed = STATE / ("job-" + a["approval_id"])
    need(not claimed.exists() and not claimed.is_symlink(), "approval_already_consumed")
    return a, script, proof_bytes


def public_state(x):
    return {"ok": True, **{k: x[k] for k in
        ("state", "job_id", "revision", "started_epoch", "finished_epoch",
         "exit_code", "error") if k in x}}


def healthy():
    for url in ("http://127.0.0.1:19460/api/health", "https://split.cadacrew.fun/api/health"):
        with urllib.request.urlopen(url, timeout=15) as result:
            need(result.status == 200 and result.geturl() == url and
                 strict_json(result.read(4097)) == {"status": "ok"}, "postrelease_health_unproved")


def run_job(job, a, script_path, proof_path):
    jobpath = script_path.parent
    state = {"state": "running", "job_id": job, "revision": a["merged_sha"],
             "started_epoch": int(time.time())}
    rc = None
    try:
        save_state(state)  # Durable before spawning.
        need(int(time.time()) < a["expires_epoch"], "approval_expired_before_start")
        need(active_revision() == a["previous_sha"], "revision_changed_before_start")
        need(sha256(read_file(script_path)) == a["script_sha256"]
             and sha256(read_file(proof_path)) == a["proof_sha256"], "staged_hash_changed")
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LC_ALL": "C"}
        with (jobpath / "promotion.log").open("xb") as log:
            # Both pathnames are generated from a private root-owned one-use directory.
            # No command string, shell expansion, I/O path or arguments come from MCP.
            proc = subprocess.Popen(["/bin/bash", str(script_path), "--promote", str(proof_path)],
                                    cwd="/opt/crew-split", env=env, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                rc = proc.wait(timeout=3600)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                    proc.wait(timeout=30)
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                raise GateError("timeout_operator_reconciliation_required")
        need(rc == 0, "promotion_failed_reconciliation_required")
        need(active_revision() == a["merged_sha"], "activated_revision_unproved")
        healthy()
        state.update(state="passed", finished_epoch=int(time.time()), exit_code=0)
    except Exception as exc:
        code = str(exc) if isinstance(exc, GateError) else "release_error_operator_reconciliation_required"
        state.update(state="interrupted" if code.startswith("timeout_") else "failed",
                     error=code, exit_code=rc, finished_epoch=int(time.time()))
    finally:
        # On a hard stop before this write, the durable running journal blocks replay.
        atomic_bytes(jobpath / "result.json", (json.dumps(state, sort_keys=True)+"\n").encode())
        save_state(state)


def start():
    with LOCK:
        s = current_state()
        need(s["state"] in ("idle", "passed"), "release_busy_or_reconciliation_required")
        a, script, proof = load_approval()
        job = a["approval_id"]
        jobpath = STATE / ("job-" + job)
        # mkdir is the irreversible consumption marker, even if a later step fails.
        jobpath.mkdir(mode=0o700)
        fsync_dir(STATE)
        script_path, proof_path = jobpath / "promote.sh", jobpath / "merge-proof.json"
        atomic_bytes(script_path, script)
        atomic_bytes(proof_path, proof)
        atomic_bytes(jobpath / "approved.json", (json.dumps(a, sort_keys=True)+"\n").encode())
        state = {"state": "queued", "job_id": job, "revision": a["merged_sha"]}
        save_state(state)
        threading.Thread(target=run_job, args=(job, a, script_path, proof_path), daemon=True).start()
        return public_state(state)


def dispatch(request):
    try:
        need(isinstance(request, dict) and set(request) == {"operation"}
             and request["operation"] in OPS, "invalid_request")
        op = request["operation"]
        if op == "capabilities":
            return {"ok": True, "operations": list(OPS), "repository": REPOSITORY,
                    "approval_gate": "one_use_root_reviewed_offline_release",
                    "arbitrary_commands": False}
        if op == "status":
            return public_state(current_state())
        if op == "plan":
            s = current_state()
            need(s["state"] in ("idle", "passed"), "release_busy_or_reconciliation_required")
            a, _, _ = load_approval()
            return {"ok": True, "repository": REPOSITORY, "pr": a["pr"],
                    "previous_sha": a["previous_sha"], "merged_sha": a["merged_sha"],
                    "tested_head": a["tested_head"], "tree_sha": a["tree_sha"],
                    "image_id": a["image_id"], "acceptance_sha256": a["acceptance_sha256"],
                    "expires_epoch": a["expires_epoch"], "approval_id": a["approval_id"]}
        return start()
    except GateError as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, ValueError, TypeError, UnicodeError, RuntimeError):
        return {"ok": False, "error": "release_inputs_unavailable_or_invalid"}


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(15)
            _, uid, _ = struct.unpack("3i", self.request.getsockopt(socket.SOL_SOCKET,
                                            socket.SO_PEERCRED, 12))
            if uid != BRIDGE_UID:
                response = {"ok": False, "error": "peer_not_authorized"}
            else:
                raw = self.rfile.readline(MAX_REQUEST+1)
                response = dispatch(strict_json(raw)) if raw.endswith(b"\n") and len(raw) <= MAX_REQUEST else {"ok": False, "error": "invalid_request"}
            wire = json.dumps(response, separators=(",", ":")).encode()
            self.wfile.write((wire if len(wire) <= MAX_RESPONSE else b'{"ok":false,"error":"response_too_large"}')+b"\n")
        except (OSError, ValueError, TypeError, GateError):
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 8


def main():
    need(os.geteuid() == 0, "root_installation_required")
    os.umask(0o077)
    secure_dir(CONFIG, private=True)
    secure_dir(STATE, private=True)
    secure_dir(SOCKET.parent)
    lockfd = os.open(STATE / "service.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    lockstat = os.fstat(lockfd)
    need(stat.S_ISREG(lockstat.st_mode) and lockstat.st_uid == OWNER_UID and
         lockstat.st_nlink == 1 and not lockstat.st_mode & 0o077, "unsafe_service_lock")
    fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    need(not SOCKET.is_symlink(), "unsafe_socket")
    if SOCKET.exists():
        need(stat.S_ISSOCK(SOCKET.lstat().st_mode), "unexpected_socket_path")
        SOCKET.unlink()
    state = current_state()
    if state["state"] in ("queued", "running"):
        save_state({**state, "state": "interrupted", "error": "host_restart_operator_reconciliation_required"})
    with Server(str(SOCKET), Handler) as server:
        os.chown(SOCKET, 0, SOCKET_GROUP)
        SOCKET.chmod(0o660)
        server.serve_forever(poll_interval=0.5)


if __name__ == "__main__":
    main()
