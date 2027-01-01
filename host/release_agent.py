"""Reusable, fixed-target CREW release worker. Install as root-owned host code only.

No client-supplied shell, path, commit, database, or action flags. The target is
the GitHub-verified origin/main head with a successful quality-gate check.
"""
from __future__ import annotations

import hashlib
import grp
import json
import os
import pwd
from pathlib import Path
import re
import shlex
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import threading
import tempfile
import time
from urllib import request as urllib_request
from urllib.parse import urlsplit, urlunsplit, unquote

ROOT = Path("/opt/crew")
BACKUPS = Path("/var/backups/crew")
STATE_DIR = Path("/var/lib/crew-release")
WORKTREE = STATE_DIR / "worktrees" / "candidate"
STATE_FILE = STATE_DIR / "status.json"
ENV_FILE = Path("/etc/crew/crew.env")
SOCKET = Path("/run/crew-release/release.sock")
HOST_UID = int(os.environ.get("CREW_RELEASE_BRIDGE_UID", "10001"))
ORIGIN = "https://github.com/Prithvi7007/crew_games.git"
REPO_API = "https://api.github.com/repos/Prithvi7007/crew_games"
EXPECTED_CHECK = "test-and-audit"
DB_PROD = "crew_prod"
DB_SCRATCH = "crew_release_verify"
VALID_SHA = re.compile(r"[a-f0-9]{40}\Z")
VALID_REV = re.compile(r"v[a-z0-9_]+\Z")
STATUS_LIMIT = 4096
OPERATOR_CONFIG = Path("/etc/crew-release/operator.json")
TARGET = re.compile(r"[a-z][a-z0-9-]{0,35}\Z")
PLAN_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_lock = threading.Lock()
_active = False


def _reply(ok, **fields):
    return {"ok": bool(ok), **fields}


class ReleaseError(Exception):
    pass


def _credential_drop_capabilities():
    """Report only whether the service has the two fixed identity-drop caps.

    Capability state is read from the worker itself; no host paths, command
    output or arbitrary process details are returned to the MCP bridge.
    """
    try:
        status = Path("/proc/self/status").read_text(encoding="ascii")
        matched = re.search(r"^CapEff:\s*([0-9a-fA-F]+)$", status, re.M)
        effective = int(matched.group(1), 16) if matched else 0
        # Linux CAP_SETGID=6, CAP_SETUID=7.
        return {"setgid_effective": bool(effective & (1 << 6)),
                "setuid_effective": bool(effective & (1 << 7))}
    except (OSError, ValueError):
        return {"setgid_effective": False, "setuid_effective": False}


def _failure_reason(stderr):
    """Classify subprocess failure without returning command output or secrets."""
    message = (stderr or "").lower()
    if "runuser:" in message:
        return "user_switch_failed"
    if "dubious ownership" in message or "unsafe repository" in message:
        return "unsafe_repository_ownership"
    if "not a git repository" in message:
        return "not_git_repository"
    if "authentication failed" in message or "permission denied (publickey)" in message or "could not read username" in message:
        return "remote_authentication_failed"
    if "could not resolve host" in message or "temporary failure in name resolution" in message:
        return "remote_dns_failed"
    if "permission denied" in message:
        return "permission_denied"
    if "could not read from remote repository" in message:
        return "remote_unreachable"
    return "unknown"


def _drop_identity(user):
    """Drop privileges natively, without invoking a PAM/setuid wrapper.

    The service retains only the host capabilities required to switch to the
    fixed application/database identities. No caller can choose an arbitrary
    user, shell command or executable through MCP.
    """
    if user not in ("crew", "postgres"):
        raise ReleaseError("unapproved_host_identity")
    try:
        account = pwd.getpwnam(user)
        groups = os.getgrouplist(user, account.pw_gid)
    except (KeyError, OSError) as exc:
        raise ReleaseError("host_identity_unavailable:" + user) from exc
    return {"user": account.pw_uid, "group": account.pw_gid,
            "extra_groups": groups}


def _run(argv, *, env=None, timeout=90, user=None, failure_stage=None, umask=None):
    """No shell and no PAM; redact subprocess failures before returning via MCP."""
    cmd = [str(a) for a in argv]
    identity = _drop_identity(user) if user else {}
    try:
        p = subprocess.run(
            cmd, env=env or {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
            capture_output=True, text=True, timeout=timeout, check=False,
            stdin=subprocess.DEVNULL, umask=umask if umask is not None else -1,
            **identity,
        )
    except FileNotFoundError as exc:
        raise ReleaseError("required_host_executable_missing:" +
                           Path(exc.filename or cmd[0]).name) from exc
    except PermissionError as exc:
        raise ReleaseError("host_process_permission_denied") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError("command_timed_out:" +
                           Path(cmd[0]).name) from exc
    if p.returncode:
        if failure_stage is not None:
            raise ReleaseError(f"{failure_stage}_failed:{_failure_reason(p.stderr)}")
        raise ReleaseError("command_failed:" + Path(cmd[0]).name)
    return p.stdout.strip()


def _git(*args, cwd=ROOT, timeout=60):
    # Reports which fixed Git operation failed; never includes stderr or argv.
    stages = {
        "remote": "git_origin_url",
        "status": "git_worktree_status",
        "rev-parse": "git_revision",
        "ls-remote": "git_remote_main",
        "fetch": "git_fetch",
        "merge-base": "git_ancestry",
        "worktree": "git_worktree",
        "diff": "git_diff",
        "reset": "git_code_update",
    }
    stage = stages.get(args[0], "git_operation") if args else "git_operation"
    return _run(["git", "-c", "core.hooksPath=/dev/null",
                 "-c", "core.fsmonitor=false", "-c", "safe.directory=" + str(cwd),
                 "-C", str(cwd), *args], user="crew", timeout=timeout,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8",
                     "HOME": "/tmp", "GIT_TERMINAL_PROMPT": "0",
                     "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
                failure_stage=stage, umask=0o022)


def _load_env():
    st = ENV_FILE.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise ReleaseError("unsafe_environment_file")
    config = {}
    for line in ENV_FILE.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            raise ReleaseError("invalid_environment_file")
        key, value = line.split("=", 1)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ReleaseError("invalid_environment_file")
        value = value.strip()
        if value.startswith(("'", '"')):
            try:
                parts = shlex.split(value, comments=False, posix=True)
            except ValueError as exc:
                raise ReleaseError("invalid_environment_file") from exc
            if len(parts) != 1:
                raise ReleaseError("invalid_environment_file")
            value = parts[0]
        config[key] = value
    url = config.get("DATABASE_URL", "")
    parsed = urlsplit(url)
    if parsed.scheme not in ("postgres", "postgresql", "postgresql+psycopg"):
        raise ReleaseError("unsupported_db_url")
    if unquote(parsed.path.lstrip("/")) != DB_PROD or parsed.hostname not in (
        "127.0.0.1", "localhost", "::1", "/var/run/postgresql",
    ) or (parsed.port or 5432) != 5432 or unquote(parsed.username or "") != "crew_app":
        raise ReleaseError("database_scope_mismatch")
    if not parsed.password:
        raise ReleaseError("missing_db_password")
    base = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": "/tmp",
            **config, "AUTO_DB_MIGRATE": "false",
            "PGHOST": parsed.hostname, "PGPORT": str(parsed.port or 5432),
            "PGUSER": "crew_app", "PGPASSWORD": unquote(parsed.password),
            "PGCONNECT_TIMEOUT": "5"}
    return base, parsed


def _env_for_db(base, parsed, db, *, rehearsal=False):
    e = dict(base)
    e["PGDATABASE"] = db
    e["DATABASE_URL"] = urlunsplit((parsed.scheme, parsed.netloc, "/" + db,
                                     parsed.query, parsed.fragment))
    if rehearsal:
        e["CREW_ENV"] = "development"
        e["SESSION_COOKIE_SECURE"] = "false"
    return e


def _counts(env):
    statement = ("SELECT (SELECT count(*) FROM profiles)::text || ':' || "
                 "(SELECT count(*) FROM game_completions)::text || ':' || "
                 "(SELECT count(*) FROM user_stats)::text || ':' || "
                 "(SELECT count(*) FROM badge_awards)::text")
    return _run(["psql", "-X", "-Atq", "-v", "ON_ERROR_STOP=1",
                 "-c", statement], env=env, timeout=20)


def _counts_preserved(before, after):
    """Allow new player activity during rehearsals, never missing saved records."""
    try:
        older = [int(value) for value in before.split(":")]
        newer = [int(value) for value in after.split(":")]
    except (ValueError, AttributeError):
        return False
    return len(older) == len(newer) == 4 and all(n >= o for o, n in zip(older, newer))


def _revision(env):
    return _run(["psql", "-X", "-Atq", "-v", "ON_ERROR_STOP=1",
                 "-c", "SELECT version_num FROM alembic_version"],
                env=env, timeout=15)


def _target():
    if _git("remote", "get-url", "origin") not in (ORIGIN, ORIGIN[:-4], "git@github.com:Prithvi7007/crew_games.git"):
        raise ReleaseError("unexpected_git_remote")
    if _git("status", "--porcelain"):
        raise ReleaseError("dirty_production_checkout")
    current = _git("rev-parse", "HEAD")
    if not VALID_SHA.fullmatch(current):
        raise ReleaseError("invalid_current_sha")
    remote = _git("ls-remote", "origin", "refs/heads/main").split()
    if len(remote) != 2 or remote[1] != "refs/heads/main" or not VALID_SHA.fullmatch(remote[0]):
        raise ReleaseError("unverified_main")
    return current, remote[0]


def _ci_verified(sha):
    req = urllib_request.Request(
        f"{REPO_API}/commits/{sha}/check-runs?per_page=100",
        headers={"Accept": "application/vnd.github+json",
                 "User-Agent": "crew-release-agent",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    with urllib_request.urlopen(req, timeout=12) as response:
        data = json.load(response)
    checks = data.get("check_runs", [])
    return any(c.get("name") == EXPECTED_CHECK and
               c.get("conclusion") == "success" and
               c.get("status") == "completed" for c in checks)


def _expected_revision(worktree):
    data = (worktree / "app/migrations.py").read_text()
    matches = re.findall(r'^HEAD_REVISION\s*=\s*"([^"]+)"\s*$', data, flags=re.M)
    if len(matches) != 1 or not VALID_REV.fullmatch(matches[0]):
        raise ReleaseError("invalid_release_schema")
    return matches[0]


def _check_additive_migrations(worktree, existing_revision):
    """Fail closed on destructive migration primitives in pending scripts.

    Rehearsal and preserved-table counts provide additional independent guards.
    """
    versions = worktree / "alembic/versions"
    migration_files = list(versions.glob("*.py"))
    graph = {}
    for path in migration_files:
        contents = path.read_text()
        rev = re.search(r'^revision\s*=\s*"([^"]+)"', contents, re.M)
        parent = re.search(r'^down_revision\s*=\s*"([^"]+)"', contents, re.M)
        if rev and parent:
            graph[rev[1]] = (parent[1], contents)
    head = _expected_revision(worktree)
    pending = []
    while head != existing_revision:
        if head not in graph or len(pending) > 50:
            raise ReleaseError("invalid_migration_chain")
        parent, code = graph[head]
        upgrade_only = code.split("def upgrade()", 1)[-1].split("def downgrade()", 1)[0]
        if re.search(r'\b(drop_table|drop_column|drop_index|execute|alter_column|DROP\s+TABLE|DELETE\s+FROM|TRUNCATE)\b', upgrade_only, re.I):
            raise ReleaseError("non_additive_migration_requires_operator_review")
        pending.append(head)
        head = parent
    return pending


def _check_release_files(old_sha, target_sha):
    """Compiled React bundles are committed; runtime dependencies stay pinned."""
    for rel in ("requirements.txt", "frontend/package.json", "frontend/package-lock.json"):
        source = ROOT / rel
        candidate = WORKTREE / rel
        if source.exists() != candidate.exists() or (
                source.exists() and source.read_bytes() != candidate.read_bytes()):
            raise ReleaseError("dependency_change_requires_operator_review")
    changed = _git("diff", "--name-only", old_sha, target_sha).splitlines()
    if any(name.startswith("frontend/") for name in changed):
        if not any(name in ("app/static/react/player.js", "app/static/react/player.css")
                   for name in changed):
            raise ReleaseError("frontend_assets_not_committed")


def _check_stage_permissions():
    """Verify fixed staging and Git metadata directories as unprivileged crew.

    This is checked in both the read-only plan and before adding a worktree.
    It never creates a worktree or writes to the production checkout.
    """
    if WORKTREE.exists() or WORKTREE.is_symlink():
        raise ReleaseError("stale_release_worktree")
    locations = (
        (ROOT / ".git", "git_directory"),
        (ROOT / ".git" / "worktrees", "git_worktree_registry"),
        (WORKTREE.parent, "release_worktree_parent"),
    )
    for path, label in locations:
        if path.is_symlink() or not path.is_dir():
            raise ReleaseError("staging_directory_unavailable:" + label)
        for test_flag in ("-w", "-x"):
            try:
                _run(["/usr/bin/test", test_flag, str(path)], user="crew", timeout=8)
            except ReleaseError as exc:
                raise ReleaseError("staging_permission_denied:" + label) from exc


def _stage(commit):
    _check_stage_permissions()
    _git("fetch", "--no-tags", "origin", "refs/heads/main", timeout=100)
    fetched = _git("rev-parse", "FETCH_HEAD")
    if fetched != commit:
        raise ReleaseError("remote_main_changed")
    _git("merge-base", "--is-ancestor", "HEAD", commit)
    _git("worktree", "add", "--detach", str(WORKTREE), commit, timeout=100)
    if _git("rev-parse", "HEAD", cwd=WORKTREE) != commit:
        raise ReleaseError("staging_sha_mismatch")


def _remove_stage():
    if WORKTREE.exists():
        _git("worktree", "remove", "--force", str(WORKTREE), timeout=30)


def _backup(env):
    BACKUPS.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    tmp = BACKUPS / ("crew_release_" + stamp + ".dump.tmp")
    final = BACKUPS / ("crew_release_" + stamp + ".dump")
    if final.exists() or tmp.exists():
        raise ReleaseError("backup_collision")
    try:
        _run(["pg_dump", "-Fc", "--no-owner", "--no-acl",
              "-f", str(tmp)], env=env, timeout=150)
        _run(["pg_restore", "--list", str(tmp)], timeout=20)
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        tmp.chmod(0o600)
        tmp.replace(final)
        (final.parent / (final.name + ".sha256")).write_text(digest + "  " + final.name + "\n")
        (final.parent / (final.name + ".sha256")).chmod(0o600)
        return final
    finally:
        tmp.unlink(missing_ok=True)


def _postgres(*argv):
    return _run(list(argv), user="postgres", timeout=80,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})


def _flask_in(worktree, env):
    cmd = [str(ROOT / ".venv/bin/python"), "-m", "flask",
           "--app", "run.py", "db-upgrade"]
    try:
        result = subprocess.run(
            cmd, cwd=worktree, env=env, stdin=subprocess.DEVNULL,
            text=True, capture_output=True, timeout=180,
            **_drop_identity("crew"),
        )
    except FileNotFoundError as exc:
        raise ReleaseError("required_host_executable_missing:" +
                           Path(exc.filename or cmd[0]).name) from exc
    except PermissionError as exc:
        raise ReleaseError("migration_permission_denied") from exc
    except subprocess.TimeoutExpired as exc:
        raise ReleaseError("migration_timed_out") from exc
    if result.returncode:
        raise ReleaseError("migration_failed")


def _ensure_public_react_assets():
    """Normalize only two known public files without following symlinks.

    Git subprocesses use 022; this also repairs unchanged files created by an
    older release subprocess using the root worker's restrictive 077 umask.
    """
    crew_uid = pwd.getpwnam("crew").pw_uid
    web_gid = grp.getgrnam("www-data").gr_gid
    directory = ROOT / "app" / "static" / "react"
    directory_fd = None
    try:
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        directory_stat = os.fstat(directory_fd)
        if not stat.S_ISDIR(directory_stat.st_mode) or directory_stat.st_uid != crew_uid:
            raise ReleaseError("public_asset_directory_not_trusted")
        # This directory contains public, committed React build files.
        os.fchmod(directory_fd, 0o755)
        for filename in ("player.js", "player.css"):
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW,
                         dir_fd=directory_fd)
            try:
                file_stat = os.fstat(fd)
                if (not stat.S_ISREG(file_stat.st_mode)
                        or file_stat.st_uid != crew_uid
                        or file_stat.st_size <= 0):
                    raise ReleaseError("public_asset_not_trusted:" + filename)
                os.fchown(fd, -1, web_gid)
                os.fchmod(fd, 0o644)
            finally:
                os.close(fd)
    except (FileNotFoundError, PermissionError, NotADirectoryError, OSError) as exc:
        if isinstance(exc, ReleaseError):
            raise
        raise ReleaseError("public_asset_permission_repair_failed") from exc
    finally:
        if directory_fd is not None:
            os.close(directory_fd)


def _health():
    """Allow service startup grace time before considering rollback.

    Only probes the fixed local UNIX socket; no network, shell or user inputs.
    """
    for attempt in range(12):
        try:
            result = _run(["curl", "--fail", "--silent", "--show-error",
                           "--max-time", "5", "--unix-socket", "/run/crew/crew.sock",
                           "-H", "Host: cadacrew.fun",
                           "http://localhost/health/ready"], timeout=8)
            response = json.loads(result)
            if isinstance(response, dict) and response.get("status") == "ok":
                return
        except (ReleaseError, ValueError):
            pass
        if attempt < 11:
            time.sleep(2)
    raise ReleaseError("health_check_failed_after_retries")


def _save(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, sort_keys=True))
    tmp.chmod(0o600)
    tmp.replace(STATE_FILE)


def _read():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {"state": "idle"}


def _update(job, step, **extra):
    data = {"job_id": job, "state": "running", "step": step, **extra}
    _save(data)


def _run_release(job):
    global _active
    stage_added = False
    scratch_created = False
    code_updated = False
    old_commit = ""
    before_counts = ""
    expected_rev = ""
    backup = None
    try:
        _update(job, "verify_main_and_ci")
        old_commit, target = _target()
        if old_commit == target:
            raise ReleaseError("already_deployed")
        if not _ci_verified(target):
            raise ReleaseError("quality_gate_not_green")
        _update(job, "stage_merged_release", target=target)
        _stage(target)
        stage_added = True
        _check_release_files(old_commit, target)
        base, parsed = _load_env()
        prod_env = _env_for_db(base, parsed, DB_PROD)
        scratch_env = _env_for_db(base, parsed, DB_SCRATCH, rehearsal=True)
        before_revision = _revision(prod_env)
        pending = _check_additive_migrations(WORKTREE, before_revision)
        expected_rev = _expected_revision(WORKTREE)
        before_counts = _counts(prod_env)
        _update(job, "verified_backup", target=target, migrations=pending)
        backup = _backup(prod_env)
        if hashlib.sha256(backup.read_bytes()).hexdigest() not in (
                (backup.parent / (backup.name + ".sha256")).read_text()):
            raise ReleaseError("backup_hash_mismatch")
        _update(job, "rehearse_migration", target=target, migrations=pending)
        existing = _postgres("psql", "-X", "-Atq", "-d", "postgres",
                             "-c", f"SELECT count(*) FROM pg_database WHERE datname='{DB_SCRATCH}'")
        if existing != "0":
            raise ReleaseError("scratch_db_already_exists")
        _postgres("createdb", "--owner=crew_app", DB_SCRATCH)
        scratch_created = True
        _run(["pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
              "-d", DB_SCRATCH, str(backup)], env=scratch_env, timeout=160)
        snapshot_counts = _counts(scratch_env)
        if _revision(scratch_env) != before_revision or not _counts_preserved(before_counts, snapshot_counts):
            raise ReleaseError("rehearsal_backup_inconsistent")
        if pending:
            _flask_in(WORKTREE, scratch_env)
        if _revision(scratch_env) != expected_rev or _counts(scratch_env) != snapshot_counts:
            raise ReleaseError("rehearsal_invariant_failed")
        _postgres("dropdb", DB_SCRATCH)
        scratch_created = False
        _update(job, "migrate_production", target=target, migrations=pending)
        # Revalidate target and counts before changing the live database.
        current, remote = _target()
        if current != old_commit or remote != target or not _counts_preserved(snapshot_counts, _counts(prod_env)):
            raise ReleaseError("production_changed_during_rehearsal")
        if pending:
            _flask_in(WORKTREE, prod_env)
        if _revision(prod_env) != expected_rev or not _counts_preserved(snapshot_counts, _counts(prod_env)):
            raise ReleaseError("production_migration_invariant_failed")
        _update(job, "deploy_code", target=target, migrations=pending)
        _git("reset", "--hard", target)
        code_updated = True
        _ensure_public_react_assets()
        _update(job, "restart_and_health", target=target, migrations=pending)
        _run(["systemctl", "restart", "crew.service"], timeout=60)
        _health()
        if _git("rev-parse", "HEAD") != target:
            raise ReleaseError("deployed_sha_mismatch")
        _save({"job_id": job, "state": "passed", "step": "complete",
               "target": target, "database_revision": expected_rev,
               "backup_created": True})
    except Exception as exc:
        error = str(exc) if isinstance(exc, ReleaseError) else type(exc).__name__
        if code_updated:
            try:
                _git("reset", "--hard", old_commit)
                _ensure_public_react_assets()
                _run(["systemctl", "restart", "crew.service"], timeout=60)
                _health()
                error += ":code_rolled_back"
            except Exception:
                error += ":manual_recovery_required"
        _save({"job_id": job, "state": "failed", "step": "halted",
               "error": error[:160], "backup_created": bool(backup),
               "database_revision": expected_rev or None})
    finally:
        if scratch_created:
            try:
                _postgres("dropdb", DB_SCRATCH)
            except Exception:
                pass
        if stage_added:
            try:
                _remove_stage()
            except Exception:
                pass
        with _lock:
            _active = False


def plan():
    try:
        current, target = _target()
        _check_stage_permissions()
        base, parsed = _load_env()
        revision = _revision(_env_for_db(base, parsed, DB_PROD))
        return _reply(True, production_commit=current, target_commit=target,
                      db_revision=revision, update_pending=current != target,
                      ci_passed=_ci_verified(target),
                      release_agent="reusable_v1", mode="additive_migrations")
    except Exception as exc:
        return _reply(False, error=str(exc) if isinstance(exc, ReleaseError)
                      else "preflight_unavailable")


def _protected(path, private=False, limit=2*1024*1024):
    if path.resolve() != path:
        raise ReleaseError("unsafe_operator_path")
    for parent in path.parents:
        info=parent.lstat()
        if info.st_uid!=0 or not stat.S_ISDIR(info.st_mode) or info.st_mode&0o022:
            raise ReleaseError("unsafe_operator_parent")
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as f:
        info=os.fstat(f.fileno())
        if info.st_uid!=0 or not stat.S_ISREG(info.st_mode) or info.st_nlink!=1 or info.st_mode&(0o077 if private else 0o022) or not 0<info.st_size<=limit:
            raise ReleaseError("unsafe_operator_file")
        raw=f.read(limit+1)
        if len(raw)!=info.st_size:
            raise ReleaseError("operator_file_changed")
        return raw


def _operator_config():
    cfg=json.loads(_protected(OPERATOR_CONFIG,True,16384))
    if type(cfg) is not dict or set(cfg)!={"version","python","operator","operator_sha256","targets"} or cfg["version"]!="crew-bridge-delivery/v1":
        raise ReleaseError("invalid_operator_configuration")
    if not re.fullmatch(r"/opt/crew-operator-[a-f0-9]{8}/crew-operator\.pyz",cfg["operator"]) or not re.fullmatch(r"/opt/crew-operator-[a-f0-9]{8}/venv/bin/python",cfg["python"]):
        raise ReleaseError("invalid_existing_operator_identity")
    if hashlib.sha256(_protected(Path(cfg["operator"]))).hexdigest()!=cfg["operator_sha256"]:
        raise ReleaseError("existing_operator_drift")
    interpreter=Path(cfg["python"])
    for parent in interpreter.parents:
        i=parent.lstat()
        if i.st_uid!=0 or not stat.S_ISDIR(i.st_mode) or i.st_mode&0o022:
            raise ReleaseError("unsafe_operator_interpreter")
    real=interpreter.resolve(strict=True)
    _protected(real,limit=64*1024*1024)
    if type(cfg["targets"]) is not list or len(cfg["targets"])>32 or any(type(v) is not str or not TARGET.fullmatch(v) for v in cfg["targets"]) or len(cfg["targets"])!=len(set(cfg["targets"])):
        raise ReleaseError("invalid_operator_allowlist")
    return cfg


def _operator_call(cfg, action, target, plan_digest=None):
    if action not in ("inspect","delivery-plan","deliver","status") or target not in cfg["targets"]:
        raise ReleaseError("operator_request_not_allowed")
    argv=[cfg["python"],"-I",cfg["operator"],action,target]
    if plan_digest is not None:
        if not PLAN_DIGEST.fullmatch(plan_digest):
            raise ReleaseError("invalid_plan_digest")
        argv.extend(["--expected-plan",plan_digest])
    # Fixed argv; no shell, paths, credentials, approval text or commands from MCP.
    p=subprocess.run(argv,cwd="/",env={"PATH":"/usr/sbin:/usr/bin:/sbin:/bin","LANG":"C","HOME":"/root"},
                     stdin=subprocess.DEVNULL,capture_output=True,timeout=950 if action=="deliver" else 90)
    if p.returncode or len(p.stdout)>32768:
        raise ReleaseError("operator_blocked_or_failed")
    obj=json.loads(p.stdout)
    if type(obj) is not dict:
        raise ReleaseError("invalid_operator_response")
    return obj


def _operator_state():
    path=STATE_DIR/"operator-status.json"
    if not path.exists() and not path.is_symlink():return {"state":"idle"}
    obj=json.loads(_protected(path,True,32768))
    if type(obj) is not dict or obj.get("state") not in ("idle","queued","running","passed","failed","interrupted","awaiting-oauth"):
        raise ReleaseError("invalid_operator_journal")
    return obj


def _save_operator(state):
    with tempfile.NamedTemporaryFile(dir=STATE_DIR,delete=False) as f:
        tmp=Path(f.name)
        os.fchmod(f.fileno(),0o600)
        f.write(json.dumps(state,sort_keys=True,separators=(",",":")).encode())
        f.flush();os.fsync(f.fileno())
    try:
        os.replace(tmp,STATE_DIR/"operator-status.json")
        fd=os.open(STATE_DIR,os.O_DIRECTORY|os.O_NOFOLLOW)
        try:os.fsync(fd)
        finally:os.close(fd)
    finally:
        if tmp.exists():tmp.unlink()


def _operator_busy():
    return _operator_state().get("state") in ("queued","running","interrupted","awaiting-oauth")


def _run_operator(job,target,digest,cfg):
    global _active
    state={"job_id":job,"target":target,"plan_digest":digest,"state":"running"}
    try:
        _save_operator(state)
        if _operator_config()!=cfg:
            raise ReleaseError("operator_configuration_changed")
        r=_operator_call(cfg,"deliver",target,digest)
        phase=r.get("phase")
        rev=r.get("revision")
        if phase not in ("healthy","awaiting-oauth") or type(rev) is not str or not VALID_SHA.fullmatch(rev):
            raise ReleaseError("operator_health_unproved")
        _save_operator({**state,"state":"passed" if phase=="healthy" else "awaiting-oauth","revision":rev})
    except Exception:
        # Consult the same root journal on a known failure. Never replay a
        # mutation; only a proven terminal failure permits a later new release.
        try:
            if _operator_config()!=cfg:
                raise ReleaseError("operator_configuration_changed")
            observed=_operator_call(cfg,"status",target,digest)
            phase=observed.get("phase")
            if phase in ("enrolled","stage-failed","rolled-back","withdrawn"):
                _save_operator({**state,"state":"failed","operator_phase":phase})
            else:
                _save_operator({**state,"state":"interrupted","error":"inspect_existing_operator_journal"})
        except Exception:
            _save_operator({**state,"state":"interrupted","error":"inspect_existing_operator_journal"})
    finally:
        with _lock:_active=False


def _dispatch_operator(data):
    global _active
    op,target=data.get("operation"),data.get("target")
    fields={"operation","target"}|({"plan_digest"} if op=="start" else set())
    if set(data)!=fields or op not in ("capabilities","plan","start","status") or type(target) is not str or not TARGET.fullmatch(target):
        return _reply(False,error="invalid_operator_request")
    try:
        cfg=_operator_config()
        if target not in cfg["targets"]:
            raise ReleaseError("target_not_enrolled")
        if op=="capabilities":
            v=_operator_call(cfg,"inspect",target)
            return _reply(True,target=target,plan_digest=v["plan"],release_agent="existing_operator")
        if op=="status":
            state=_operator_state()
            # Status of other targets must not be disclosed.
            if state.get("target")!=target:return _reply(True,target=target,state="idle")
            if state["state"] in ("interrupted","awaiting-oauth"):
                # Exact journal reconciliation only; no mutation is replayed.
                with _lock:
                    observed=_operator_call(cfg,"status",target,state["plan_digest"])
                    phase=observed.get("phase")
                    rev=observed.get("revision")
                    if phase=="healthy" and type(rev) is str and VALID_SHA.fullmatch(rev):
                        state={**state,"state":"passed","revision":rev}
                        state.pop("error",None)
                        _save_operator(state)
                    elif phase in ("stage-failed","rolled-back","withdrawn"):
                        state={**state,"state":"failed","operator_phase":phase}
                        _save_operator(state)
            return _reply(True,**state)
        with _lock:
            if _active or _operator_busy() or _read().get("state") in ("running","interrupted"):
                return _reply(False,error="release_already_running_or_interrupted")
            current=_operator_call(cfg,"inspect",target)
            digest=current.get("plan")
            if type(digest) is not str or not PLAN_DIGEST.fullmatch(digest):
                raise ReleaseError("invalid_operator_plan")
            if op=="plan":
                r=_operator_call(cfg,"delivery-plan",target,digest)
                if r.get("phase")!="awaiting-owner-approval" or r.get("approval_binding",{}).get("plan")!=digest:
                    raise ReleaseError("operator_plan_unproved")
                return _reply(True,target=target,plan_digest=digest,**r)
            if data["plan_digest"]!=digest:
                return _reply(False,error="reviewed_plan_changed")
            job=hashlib.sha256(os.urandom(32)).hexdigest()[:32]
            _save_operator({"job_id":job,"target":target,"plan_digest":digest,"state":"queued"})
            _active=True
            threading.Thread(target=_run_operator,args=(job,target,digest,cfg),daemon=True).start()
        return _reply(True,job_id=job,state="queued",target=target,plan_digest=digest)
    except (OSError, ValueError, ReleaseError, KeyError, TypeError, subprocess.SubprocessError):
        return _reply(False,error="enrolled_operator_unavailable")


def dispatch(data):
    global _active
    if isinstance(data,dict) and "target" in data:
        return _dispatch_operator(data)
    if not isinstance(data, dict) or set(data) != {"operation"}:
        return _reply(False, error="invalid_request")
    op = data["operation"]
    if op == "capabilities":
        return _reply(True, operations=["capabilities", "plan", "start", "status"],
                      release_agent="reusable_v1",
                      approval_gate="merged_main_and_successful_github_ci",
                      credential_drop_capabilities=_credential_drop_capabilities())
    if op == "plan":
        return plan()
    if op == "status":
        return _reply(True, **_read())
    if op == "start":
        with _lock:
            if _active or _read().get("state") == "running" or _operator_busy():
                return _reply(False, error="release_already_running_or_interrupted")
            _active = True
            job = hashlib.sha256(os.urandom(32)).hexdigest()[:20]
            _update(job, "queued")
            threading.Thread(target=_run_release, args=(job,), daemon=True).start()
        return _reply(True, job_id=job, state="queued")
    return _reply(False, error="operation_not_allowed")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            self.request.settimeout(20)
            peer = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            _, uid, _ = struct.unpack("3i", peer)
            if uid != HOST_UID:
                result = _reply(False, error="peer_not_authorized")
            else:
                raw = self.rfile.readline(4097)
                if not raw.endswith(b"\n") or len(raw) > 4096:
                    result = _reply(False, error="invalid_request")
                else:
                    result = dispatch(json.loads(raw))
            wire = json.dumps(result, separators=(",", ":")).encode()
            self.wfile.write((wire if len(wire) <= STATUS_LIMIT else
                              b'{"ok":false,"error":"response_too_large"}') + b"\n")
        except (OSError, ValueError, TypeError):
            pass


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    request_queue_size = 8


def main():
    if os.geteuid() != 0:
        raise RuntimeError("release agent requires root-owned host installation")
    if SOCKET.is_symlink():
        raise RuntimeError("unsafe_release_socket")
    if SOCKET.exists():
        if not stat.S_ISSOCK(SOCKET.stat().st_mode):
            raise RuntimeError("unexpected_release_socket")
        SOCKET.unlink()
    if _read().get("state") == "running":
        _save({**_read(), "state": "interrupted",
               "error": "host_service_restart_during_release"})
    os.umask(0o077)
    prior=_operator_state()
    if prior.get("state") in ("queued","running"):
        _save_operator({**prior,"state":"interrupted","error":"host_service_restart_during_delivery"})
    with Server(str(SOCKET), Handler) as server:
        SOCKET.chmod(0o660)
        server.serve_forever(poll_interval=.5)


if __name__ == "__main__":
    main()
