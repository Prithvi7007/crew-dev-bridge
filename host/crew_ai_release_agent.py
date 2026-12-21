"""Operator-installed, activation-only CREW AI release worker.

The worker is never installed or invoked by the source-development bridge.
No application code runs as root; repository bytes and GitHub data are data.
"""
import argparse
import base64
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import time
import urllib.error
import urllib.request
import uuid
import zipfile

REPO = "Prithvi7007/crew-ai"
API = "https://api.github.com/repos/" + REPO
APP = Path("/opt/crew-ai")
RELEASES = APP / "releases"
CURRENT = APP / "current"
CONFIG = Path("/etc/crew-ai-release/approved.json")
STATE = Path("/var/lib/crew-ai-release")
BACKUPS = Path("/var/backups/crew-ai-release")
MODEL_LOCK = Path("/run/crew-ai-inference/model.lock")
PROFILES = {"primary": 8091, "secondary": 8092}
UNITS = tuple("crew-ai-profile@" + p + ".service" for p in PROFILES)
SHA = re.compile(r"[0-9a-f]{40}\Z")
SHA256 = re.compile(r"[0-9a-f]{64}\Z")
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+\Z")
REQUIRED_JOBS = {"verify", "python-isolation", "windows-recovery"}
RESTRICTED_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}
LIMIT = 16 * 1024 * 1024
DB_NAMES = ("chat.db", "chat.graph.sqlite3")
PHASES_TERMINAL = {"passed", "rolled_back", "failed_before_stop"}


class ReleaseError(Exception):
    """Only fixed, non-secret reason codes are exposed to the operator."""


def need(condition, reason):
    if not condition:
        raise ReleaseError(reason)


def exact_sha(value):
    need(isinstance(value, str) and SHA.fullmatch(value), "invalid_revision")
    return value


def safe_relative(name):
    need(isinstance(name, str) and name and "\\" not in name and "\x00" not in name,
         "invalid_source_path")
    p = PurePosixPath(name)
    need(not p.is_absolute() and str(p) == name and ".." not in p.parts
         and "." not in p.parts and p.parts[0] not in {".venv", "release.json"},
         "invalid_source_path")
    return p


def root_dir(path, private=False):
    s = path.lstat()
    need(stat.S_ISDIR(s.st_mode) and s.st_uid == 0 and not s.st_mode & 0o022,
         "unsafe_root_directory")
    if private:
        need(stat.S_IMODE(s.st_mode) == 0o700, "private_directory_permissions")


def root_file(path, private=False):
    s = path.lstat()
    need(stat.S_ISREG(s.st_mode) and s.st_uid == 0 and s.st_nlink == 1
         and not s.st_mode & 0o022, "unsafe_root_file")
    if private:
        need(stat.S_IMODE(s.st_mode) == 0o600, "private_file_permissions")
    return s


def read_json(path, private=False):
    s = root_file(path, private)
    need(s.st_size <= LIMIT, "metadata_too_large")
    with path.open("rb") as stream:
        return json.load(stream)


def atomic_json(path, data):
    temp = path.parent / (".write-" + uuid.uuid4().hex)
    b = (json.dumps(data, sort_keys=True, indent=2) + "\n").encode()
    try:
        with temp.open("xb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(b)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        fsync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_approval():
    root_dir(CONFIG.parent, private=True)
    cfg = read_json(CONFIG, private=True)
    need(type(cfg) is dict and set(cfg) == {
        "revision", "version", "ci_run_id", "validated_tree", "maintenance_until_epoch"
    }, "invalid_approval_fields")
    exact_sha(cfg["revision"])
    exact_sha(cfg["validated_tree"])
    need(isinstance(cfg["version"], str) and VERSION.fullmatch(cfg["version"]),
         "invalid_version")
    need(type(cfg["ci_run_id"]) is int and 0 < cfg["ci_run_id"] < 10**16,
         "invalid_ci_run")
    need(cfg["maintenance_until_epoch"] is None
         or type(cfg["maintenance_until_epoch"]) is int, "invalid_maintenance_window")
    return cfg


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ReleaseError("github_redirect_rejected")


def github(path):
    # Fixed public repository: no credentials, environment proxy, arbitrary host or redirects.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(API + path, headers={
        "User-Agent": "CREW-AI-release-agent/1", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with opener.open(req, timeout=20) as response:
            data = response.read(LIMIT + 1)
            need(response.status == 200 and len(data) <= LIMIT, "github_response_invalid")
            return json.loads(data)
    except (OSError, urllib.error.URLError, ValueError) as exc:
        raise ReleaseError("github_gate_unavailable") from None


def verified_tree(cfg, get=github):
    rev = exact_sha(cfg["revision"])
    main = get("/git/ref/heads/main")
    need(main.get("ref") == "refs/heads/main"
         and main.get("object", {}).get("sha") == rev, "approved_revision_not_main")
    run = get("/actions/runs/" + str(cfg["ci_run_id"]))
    need(run.get("id") == cfg["ci_run_id"] and run.get("head_sha") == rev
         and run.get("head_branch") == "main" and run.get("event") == "push"
         and run.get("path") == ".github/workflows/checks.yml"
         and run.get("repository", {}).get("full_name") == REPO
         and run.get("head_repository", {}).get("full_name") == REPO
         and run.get("status") == "completed" and run.get("conclusion") == "success",
         "post_merge_ci_not_green")
    attempt = run.get("run_attempt")
    need(type(attempt) is int and attempt > 0, "invalid_ci_attempt")
    jobs = get("/actions/runs/" + str(cfg["ci_run_id"]) + "/attempts/" + str(attempt)
               + "/jobs?per_page=100")
    rows = jobs.get("jobs", [])
    need(jobs.get("total_count") == len(REQUIRED_JOBS) == len(rows)
         and {j.get("name") for j in rows} == REQUIRED_JOBS
         and all(j.get("head_sha") == rev and j.get("status") == "completed"
                 and j.get("conclusion") == "success" for j in rows),
         "required_ci_jobs_not_green")
    commit = get("/git/commits/" + rev)
    tree = exact_sha(commit.get("tree", {}).get("sha"))
    need(commit.get("sha") == rev and tree == cfg["validated_tree"],
         "live_validated_tree_mismatch")
    listing = get("/git/trees/" + tree + "?recursive=1")
    need(listing.get("sha") == tree and listing.get("truncated") is False,
         "github_tree_incomplete")
    blobs = {}
    for entry in listing.get("tree", []):
        if entry.get("type") == "tree":
            safe_relative(entry.get("path"))
            continue
        name = str(safe_relative(entry.get("path")))
        need(entry.get("type") == "blob" and entry.get("mode") in {"100644", "100755"}
             and name not in blobs and type(entry.get("size")) is int and entry["size"] >= 0,
             "unsupported_git_tree_entry")
        blobs[name] = (exact_sha(entry.get("sha")), entry["size"])
    need("VERSION" in blobs and "deploy/run_profile.py" in blobs, "not_crew_ai_tree")
    return blobs


def digest_file(path, expected_size):
    s = root_file(path)
    need(s.st_size == expected_size, "source_size_mismatch")
    h = hashlib.sha1(b"blob " + str(s.st_size).encode() + b"\0")
    h256 = hashlib.sha256()
    with path.open("rb") as f:
        for data in iter(lambda: f.read(1024 * 1024), b""):
            h.update(data)
            h256.update(data)
    return h.hexdigest(), h256.hexdigest()


def walk_error(_error):
    raise ReleaseError('release_inventory_unreadable')


def verify_release(cfg, blobs):
    root_dir(APP)
    root_dir(RELEASES)
    candidate = RELEASES / exact_sha(cfg["revision"])
    root_dir(candidate)
    manifest = read_json(candidate / "release.json")
    need(manifest.get("app") == "CREW AI" and manifest.get("revision") == cfg["revision"]
         and manifest.get("version") == cfg["version"]
         and type(manifest.get("files")) is dict
         and set(manifest["files"]) == set(blobs), "release_manifest_mismatch")
    permitted_dirs = {str(parent) for name in blobs for parent in PurePosixPath(name).parents}
    # Verify inventory before opening any paths; reject symlinks, extras and writable ancestors.
    seen = set()
    for folder, dirs, files in os.walk(candidate, followlinks=False, onerror=walk_error):
        here = Path(folder)
        root_dir(here)
        for d in list(dirs):
            path = here / d
            name = path.relative_to(candidate).as_posix()
            root_dir(path)
            if name == ".venv":
                dirs.remove(d)
            else:
                need(name in permitted_dirs, "unexpected_source_directory")
        for f in files:
            path = here / f
            name = path.relative_to(candidate).as_posix()
            root_file(path)
            if name == "release.json":
                continue
            need(name in blobs, "unexpected_source_file")
            git_sha, size = blobs[name]
            actual_git, actual_sha256 = digest_file(path, size)
            need(actual_git == git_sha
                 and manifest["files"][name] == actual_sha256, "source_digest_mismatch")
            seen.add(name)
    need(seen == set(blobs), "release_source_incomplete")
    need((candidate / "VERSION").read_text().strip() == cfg["version"], "version_mismatch")
    verify_venv(candidate / ".venv")
    return candidate


def stage_package(cfg, blobs):
    """Extract the CI package from a fixed private inbox; never overwrite a release."""
    root_dir(RELEASES)
    inbox = STATE / "inbox"
    root_dir(inbox, private=True)
    filename = "crew-ai-" + cfg["version"] + "-" + cfg["revision"][:12] + ".zip"
    archive = inbox / filename
    checksum = inbox / (filename + ".sha256")
    need(root_file(archive, private=True).st_size <= 512 * 1024 * 1024
         and root_file(checksum, private=True).st_size <= 256, "package_size_invalid")
    parts = checksum.read_text().strip().split()
    need(len(parts) == 2 and SHA256.fullmatch(parts[0]) and parts[1] == filename
         and file_sha256(archive) == parts[0], "package_checksum_mismatch")
    target = RELEASES / exact_sha(cfg["revision"])
    need(not target.exists() and not target.is_symlink(), "release_already_staged")
    temp = RELEASES / (".prepare-" + uuid.uuid4().hex)
    temp.mkdir(mode=0o700)
    try:
        with zipfile.ZipFile(archive) as z:
            info = z.infolist()
            names = [i.filename for i in info]
            need(len(names) == len(set(names)) and set(names) == set(blobs) | {"release.json"},
                 "package_inventory_mismatch")
            for i in info:
                mode = (i.external_attr >> 16) & 0o170000
                need(not i.is_dir() and mode in (0, stat.S_IFREG)
                     and not (i.flag_bits & 1), "unsupported_package_entry")
                if i.filename == "release.json":
                    need(i.file_size <= LIMIT, "metadata_too_large")
                else:
                    safe_relative(i.filename)
                    need(i.file_size == blobs[i.filename][1] and i.file_size <= 128 * 1024 * 1024,
                         "package_entry_size_mismatch")
            need(sum(i.file_size for i in info) <= 512 * 1024 * 1024,
                 "package_expanded_too_large")
            manifest_raw = z.read("release.json")
            manifest = json.loads(manifest_raw)
            need(manifest.get("app") == "CREW AI" and manifest.get("version") == cfg["version"]
                 and manifest.get("revision") == cfg["revision"]
                 and type(manifest.get("files")) is dict and set(manifest["files"]) == set(blobs),
                 "release_manifest_mismatch")
            for name, (git_sha, size) in blobs.items():
                # Read verified sizes only; no extractall, path traversal, links or special files.
                data = z.read(name)
                need(len(data) == size
                     and hashlib.sha1(b"blob " + str(size).encode() + b"\0" + data).hexdigest() == git_sha
                     and hashlib.sha256(data).hexdigest() == manifest["files"][name],
                     "source_digest_mismatch")
                dest = temp / str(safe_relative(name))
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as f:
                    f.write(data)
                    os.fchmod(f.fileno(), 0o644)
                    f.flush()
                    os.fsync(f.fileno())
            with (temp / "release.json").open("xb") as f:
                f.write(manifest_raw)
                os.fchmod(f.fileno(), 0o644)
                f.flush()
                os.fsync(f.fileno())
            for folder, dirs, _ in os.walk(temp, topdown=False, onerror=walk_error):
                for d in dirs:
                    (Path(folder) / d).chmod(0o755)
                fsync_dir(Path(folder))
            temp.chmod(0o755)
            need(not target.exists() and not target.is_symlink(), "release_already_staged")
            os.rename(temp, target)
            fsync_dir(RELEASES)
        return target
    except (zipfile.BadZipFile, RuntimeError):
        raise ReleaseError("invalid_package_archive") from None
    finally:
        if temp.exists():
            shutil.rmtree(temp)

def verify_venv(venv):
    root_dir(venv)
    need((venv / "pyvenv.cfg").is_file(), "venv_not_prepared")
    for folder, dirs, files in os.walk(venv, followlinks=False, onerror=walk_error):
        here = Path(folder)
        root_dir(here)
        for name in dirs + files:
            p = here / name
            s = p.lstat()
            if stat.S_ISLNK(s.st_mode):
                # Standard Python venv's lib64 and interpreter links only, or internal links.
                target = p.resolve(strict=True)
                external_python = (target.parent == Path("/usr/bin")
                                   and re.fullmatch(r"python3(?:\.12)?", target.name))
                need(s.st_uid == 0 and (target.is_relative_to(venv) or external_python),
                     "unsafe_venv_symlink")
                if external_python:
                    need(target.stat().st_uid == 0 and not target.stat().st_mode & 0o022,
                         "unsafe_system_python")
            elif stat.S_ISDIR(s.st_mode):
                root_dir(p)
            else:
                root_file(p)
    python = venv / "bin/python"
    need(python.is_file() and os.access(python, os.X_OK), "venv_python_missing")


def old_release():
    s = CURRENT.lstat()
    need(stat.S_ISLNK(s.st_mode) and s.st_uid == 0, "current_not_root_symlink")
    target = CURRENT.resolve(strict=True)
    need(target.parent == RELEASES and SHA.fullmatch(target.name), "unexpected_current_target")
    root_dir(target)
    manifest = read_json(target / "release.json")
    need(manifest.get("app") == "CREW AI" and manifest.get("revision") == target.name,
         "previous_release_identity_mismatch")
    return target


def command(args, *, timeout=90, user=None, cwd=None, stdout=subprocess.PIPE):
    kwargs = {}
    if user is not None:
        kwargs = {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": []}
    try:
        result = subprocess.run(args, check=True, timeout=timeout, cwd=cwd,
                                env=RESTRICTED_ENV, stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=subprocess.DEVNULL, **kwargs)
        return result.stdout
    except (OSError, subprocess.SubprocessError):
        raise ReleaseError("fixed_host_operation_failed") from None


def systemctl(*args):
    return command(["/usr/bin/systemctl", *args])


def service_properties(profile):
    unit = "crew-ai-profile@" + profile + ".service"
    raw = systemctl("show", "--property=User,Group,WorkingDirectory,ExecStart,MainPID,ActiveState", unit)
    fields = dict(x.split("=", 1) for x in raw.decode().splitlines() if "=" in x)
    need(fields.get("User") == "crew-ai-" + profile
         and fields.get("Group") == "crew-ai-" + profile
         and fields.get("WorkingDirectory") == str(CURRENT)
         and str(CURRENT / ".venv/bin/python") in fields.get("ExecStart", "")
         and "deploy.run_profile " + profile in fields.get("ExecStart", "")
         and fields.get("ActiveState") == "active",
         "unexpected_profile_service_configuration")
    pid = int(fields.get("MainPID", "0"))
    need(pid > 1, "profile_pid_missing")
    return pid


def profile_credentials(profile):
    # Read only the actual authenticated service process. Never log credentials.
    pid = service_properties(profile)
    user = pwd.getpwnam("crew-ai-" + profile)
    proc = Path("/proc") / str(pid)
    # Linux proc directory ownership can be root for non-dumpable processes; check effective UID.
    status = (proc / "status").read_text()
    uid = next((x.split()[2] for x in status.splitlines() if x.startswith("Uid:")), None)
    need(uid == str(user.pw_uid), "profile_process_uid_mismatch")
    env = {}
    for row in (proc / "environ").read_bytes().split(b"\0"):
        if b"=" in row:
            k, v = row.split(b"=", 1)
            if k in (b"CREW_AI_USER", b"CREW_AI_PASSWORD"):
                env[k] = v
    name, password = env.get(b"CREW_AI_USER", b""), env.get(b"CREW_AI_PASSWORD", b"")
    need(1 <= len(name) <= 128 and b":" not in name and 8 <= len(password) <= 256
         and all(33 <= x <= 126 for x in name + password), "profile_auth_unavailable")
    return "Basic " + base64.b64encode(name + b":" + password).decode("ascii")


def local_get(port, path, authorization, expected=200):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers={"Authorization": authorization,
                                          "Accept": "application/json"})
        result = conn.getresponse()
        need(result.status == expected, "profile_http_probe_failed")
        if expected != 200:
            return None
        data = result.read(LIMIT + 1)
        need(len(data) <= LIMIT, "profile_response_too_large")
        return json.loads(data)
    except (OSError, ValueError, http.client.HTTPException):
        raise ReleaseError("profile_http_probe_failed") from None
    finally:
        conn.close()


def probe(revision, auth, *, require_idle=False, version=None):
    for name, port in PROFILES.items():
        service_properties(name)
        status = local_get(port, "/api/status", auth[name])
        need(status.get("app") == "CREW AI" and status.get("revision") == revision
             and status.get("provider") == "betelgeuse"
             and (version is None or status.get("version") == version),
             "profile_revision_mismatch")
        models = local_get(port, "/api/models", auth[name])
        need(isinstance(models, list) and any(m.get("name") == "qwen4:latest" for m in models),
             "qwen4_model_unavailable")
        local_get(port, "/api/status", auth["secondary" if name == "primary" else "primary"],
                  expected=401)
        if require_idle:
            health = local_get(port, "/api/health", auth[name]).get("inference", {})
            need(health.get("state") == "idle" and health.get("active") is None
                 and health.get("queued") == [], "profile_busy")


def wait_probe(revision, auth, version=None):
    deadline = time.monotonic() + 120
    while True:
        try:
            probe(revision, auth, version=version)
            return
        except ReleaseError:
            if time.monotonic() >= deadline:
                raise ReleaseError("profile_health_gate_failed") from None
            time.sleep(3)


@contextlib.contextmanager
def model_lock():
    s = MODEL_LOCK.lstat()
    need(stat.S_ISREG(s.st_mode) and s.st_uid == 0 and s.st_nlink == 1,
         "unexpected_inference_lock")
    root_dir(MODEL_LOCK.parent)
    need(not s.st_mode & 0o007, 'unsafe_inference_lock_permissions')
    fd = os.open(MODEL_LOCK, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        actual = os.fstat(fd)
        need((actual.st_dev, actual.st_ino) == (s.st_dev, s.st_ino),
             "inference_lock_replaced")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError("inference_busy") from None
        yield
    finally:
        os.close(fd)


# Query only fixed counts, unprivileged, without returning any user records.
DURABLE_IDLE = """
import pathlib, sqlite3, sys, time
p = pathlib.Path(sys.argv[1])
with sqlite3.connect(p.as_uri()+'?mode=ro', uri=True, timeout=5) as c:
    c.execute('PRAGMA query_only=ON')
    busy = c.execute("SELECT count(*) FROM analysis_runs WHERE state IN ('queued','running')").fetchone()[0]
    busy += c.execute("SELECT count(*) FROM scheduled_tasks WHERE enabled=1 AND deleted=0 AND next_run_at <= ?", (time.time()+120,)).fetchone()[0]
    busy += c.execute("SELECT count(*) FROM scheduled_task_occurrences WHERE status IN ('pending','waiting_provider','retrying') AND next_attempt_at <= ?", (time.time()+120,)).fetchone()[0]
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'mcp_write_proposals' in tables:
        busy += c.execute("SELECT count(*) FROM mcp_write_proposals WHERE state='dispatching'").fetchone()[0]
    if busy:
        raise RuntimeError('durable work active')
"""


def assert_durable_idle(profile):
    user = pwd.getpwnam("crew-ai-" + profile)
    state = Path("/var/lib") / ("crew-ai-" + profile)
    command(["/usr/bin/python3", "-I", "-c", DURABLE_IDLE, str(state / "chat.db")],
            user=user, timeout=15)


def verify_backup_space():
    estimate = 0
    for profile in PROFILES:
        user = pwd.getpwnam("crew-ai-" + profile)
        state = Path("/var/lib") / ("crew-ai-" + profile)
        size = command(["/usr/bin/du", "-sb", "--one-file-system", str(state)],
                       user=user, timeout=60)
        estimate += int(size.split()[0])
    # The state tar plus two standalone SQLite copies may approach twice apparent size.
    need(shutil.disk_usage(BACKUPS).free > 2 * estimate + 512 * 1024 * 1024,
         "insufficient_backup_space")


SQLITE_COPY = """
import pathlib, sqlite3, sys, tempfile, shutil
src = pathlib.Path(sys.argv[1])
with tempfile.TemporaryDirectory(prefix='crew-ai-db-backup-') as temp:
    dst = pathlib.Path(temp) / 'backup.db'
    with sqlite3.connect(src.as_uri()+'?mode=ro', uri=True) as source:
        with sqlite3.connect(dst) as target:
            source.backup(target)
            if target.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise RuntimeError('quick_check failed')
    with dst.open('rb') as f:
        shutil.copyfileobj(f, sys.stdout.buffer)
"""


def backup_profiles(backup):
    root_dir(backup, private=True)
    receipts = {}
    for profile in PROFILES:
        user = pwd.getpwnam("crew-ai-" + profile)
        state = Path("/var/lib") / ("crew-ai-" + profile)
        info = state.lstat()
        need(stat.S_ISDIR(info.st_mode) and info.st_uid == user.pw_uid
             and stat.S_IMODE(info.st_mode) == 0o700, "unsafe_profile_state")
        for db in DB_NAMES:
            src = state / db
            s = src.lstat()
            need(stat.S_ISREG(s.st_mode) and s.st_uid == user.pw_uid and s.st_nlink == 1
                 and not s.st_mode & 0o077, "unsafe_profile_database")
            dest = backup / (profile + "-" + db)
            with dest.open("xb") as out:
                command(["/usr/bin/python3", "-I", "-c", SQLITE_COPY, str(src)],
                        user=user, timeout=300, stdout=out)
                out.flush()
                os.fsync(out.fileno())
            need(dest.stat().st_size > 0, "empty_sqlite_backup")
            receipts[dest.name] = file_sha256(dest)
        # Snapshot all other persisted state without dereferencing symlinks, as the profile UID.
        dest = backup / (profile + "-state.tar")
        with dest.open("xb") as out:
            command(["/usr/bin/tar", "--one-file-system", "--numeric-owner",
                     "--format=pax", "-cf", "-", "."], user=user, cwd=state,
                    timeout=600, stdout=out)
            out.flush()
            os.fsync(out.fileno())
        need(dest.stat().st_size > 0, "empty_state_backup")
        receipts[dest.name] = file_sha256(dest)
    atomic_json(backup / "sha256.json", receipts)
    fsync_dir(backup)


def file_sha256(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def switch(target):
    need(target.parent == RELEASES and SHA.fullmatch(target.name), "unsafe_release_target")
    root_dir(target)
    tmp = APP / (".current-" + uuid.uuid4().hex)
    try:
        tmp.symlink_to(target)
        os.replace(tmp, CURRENT)
        fsync_dir(APP)
    finally:
        tmp.unlink(missing_ok=True)


def roots():
    need(os.geteuid() == 0, "operator_root_required")
    os.umask(0o077)
    for parent in (Path('/opt'), Path('/var'), Path('/var/lib'), Path('/var/backups'), APP, RELEASES, STATE, BACKUPS):
        root_dir(parent, private=parent in {STATE, BACKUPS})


def phase(journal, name):
    journal["phase"] = name
    atomic_json(STATE / "status.json", journal)
    print(json.dumps({"phase": name, "revision": journal["revision"]}), flush=True)


def plan(cfg):
    blobs = verified_tree(cfg)
    candidate = verify_release(cfg, blobs)
    previous = old_release()
    auth = {p: profile_credentials(p) for p in PROFILES}
    probe(previous.name, auth, require_idle=True)
    for profile in PROFILES:
        assert_durable_idle(profile)
    verify_backup_space()
    return candidate, previous, auth


def maintenance_ok(cfg):
    until = cfg["maintenance_until_epoch"]
    need(type(until) is int and time.time() < until <= time.time() + 3600,
         "operator_maintenance_window_missing_or_expired")


def activate(cfg):
    maintenance_ok(cfg)
    lockfile = STATE / "release.lock"
    fd = os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError("release_already_running") from None
        status = STATE / "status.json"
        if status.exists():
            prior = read_json(status, private=True)
            need(prior.get("phase") in PHASES_TERMINAL, "interrupted_release_requires_operator")
        candidate, previous, auth = plan(cfg)
        verify_backup_space()
        if candidate == previous:
            print(json.dumps({"phase": "already_active", "revision": candidate.name}))
            return
        # The operator must gate external ingress before signing the finite window.
        # Gate again just before cutover so stale approvals/CI never authorize a later release.
        maintenance_ok(cfg)
        backup = BACKUPS / (candidate.name + "-" + uuid.uuid4().hex)
        backup.mkdir(mode=0o700)
        journal = {"revision": candidate.name, "previous": previous.name, "backup": backup.name}
        phase(journal, "prepared")
        stopped = False
        switched = False
        try:
            with model_lock():
                probe(previous.name, auth, require_idle=True)
                for profile in PROFILES:
                    assert_durable_idle(profile)
                need(old_release() == previous, "production_changed_during_preflight")
                # Mark before the command: partial stop is handled by rollback too.
                stopped = True
                phase(journal, "stopping_profiles")
                systemctl("stop", *UNITS)
                for unit in UNITS:
                    need(systemctl("show", "--property=ActiveState", "--value", unit).decode().strip()
                         == "inactive", "profile_stop_not_confirmed")
                phase(journal, "backing_up")
                backup_profiles(backup)
                maintenance_ok(cfg)
                verify_release(cfg, verified_tree(cfg))
                need(old_release() == previous, "production_changed_during_backup")
                phase(journal, "switching")
                switched = True
                switch(candidate)
            phase(journal, "starting_profiles")
            systemctl("start", *UNITS)
            wait_probe(candidate.name, auth, cfg["version"])
            need(old_release() == candidate, "production_target_mismatch")
            phase(journal, "passed")
        except (Exception, KeyboardInterrupt):
            if not stopped:
                phase(journal, "failed_before_stop")
                raise
            try:
                if switched:
                    phase(journal, "rolling_back")
                    systemctl("stop", *UNITS)
                    switch(previous)
                systemctl("start", *UNITS)
                wait_probe(previous.name, auth)
                need(old_release() == previous, "rollback_target_mismatch")
                phase(journal, "rolled_back")
            except (Exception, KeyboardInterrupt):
                phase(journal, "manual_recovery_required")
            # Never overwrite live databases from a backup after a code rollback.
            raise ReleaseError("activation_failed_check_status") from None
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("stage", "plan", "activate", "status"))
    args = parser.parse_args()
    try:
        roots()
        if args.operation == "status":
            path = STATE / "status.json"
            print(json.dumps(read_json(path, private=True) if path.exists()
                             else {"phase": "not_started"}))
        else:
            cfg = read_approval()
            if args.operation == "stage":
                candidate = stage_package(cfg, verified_tree(cfg))
                print(json.dumps({"phase": "source_staged", "revision": candidate.name,
                                  "venv_required": True}))
            elif args.operation == "plan":
                candidate, previous, _ = plan(cfg)
                print(json.dumps({"ready": True, "revision": candidate.name,
                                  "previous": previous.name, "ci_run_id": cfg["ci_run_id"]}))
            else:
                activate(cfg)
        return 0
    except ReleaseError as error:
        print(json.dumps({"ok": False, "reason": str(error)}))
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        # Never include arbitrary exception text, paths, credentials or remote responses.
        print(json.dumps({"ok": False, "reason": "release_preflight_or_io_error"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
