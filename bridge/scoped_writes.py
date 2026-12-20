"""Opt-in exact-target edits for the separately reviewed CREW AI write relay.

All scope, branch, revision and file-precondition checks happen under the
same workspace lock as the legacy Bridge's supported mutation operations.
No GitHub write, checkout, command execution or production operation occurs.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

from . import core

ENV = 'CREW_SCOPED_WRITE_TARGETS_JSON'
REPOSITORIES = frozenset({'crew_games', 'crew-dev-bridge', 'wedding', 'career-intelligence', 'bolt-ai', 'crew-ai'})
PATH_PART = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
HEAD = re.compile(r'[0-9a-f]{40}')
SHA = re.compile(r'[0-9a-f]{64}')
SENSITIVE = frozenset({'secrets', 'credentials', 'node_modules', 'venv', '__pycache__',
                       'id_rsa', 'id_ed25519', 'github_token', 'authorized_keys'})


def validate_target(repository, branch, path):
    if not isinstance(repository, str) or repository not in REPOSITORIES:
        raise core.BridgeError('Invalid scoped repository')
    core.validate_branch(branch)
    if (not isinstance(path, str) or not path or len(path) > 220 or
        any(not PATH_PART.fullmatch(part) or part.lower() in SENSITIVE or
            part.lower().endswith(('.pem', '.key', '.p12', '.pfx', '.db', '.sqlite', '.sqlite3'))
            for part in path.split('/'))):
        raise core.BridgeError('Invalid scoped source path')
    return repository, branch, path


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError()
        result[key] = value
    return result


def targets():
    """Operator-owned allowlist; disabled by default; malformed config denies all."""
    try:
        raw = os.getenv(ENV, '[]')
        if len(raw.encode()) > 65536:
            raise ValueError()
        values = json.loads(raw, object_pairs_hook=_pairs)
        if not isinstance(values, list) or len(values) > 64:
            raise ValueError()
        result = set()
        for item in values:
            if not isinstance(item, dict) or set(item) != {'repository', 'branch', 'path'}:
                raise ValueError()
            target = validate_target(item['repository'], item['branch'], item['path'])
            if target in result:
                raise ValueError()
            result.add(target)
        return result
    except (ValueError, TypeError, KeyError, RecursionError, core.BridgeError):
        raise core.BridgeError('Scoped source-write catalog invalid') from None


def _checked_target(repository, branch, head, path):
    """Must run under core.locked() and the selected repository context."""
    if validate_target(repository, branch, path) not in targets():
        raise core.BridgeError('Scoped source target is not operator approved')
    if not isinstance(head, str) or not HEAD.fullmatch(head):
        raise core.BridgeError('Exact expected branch HEAD required')
    if core.branch() != branch or core._git('rev-parse', 'HEAD') != head:
        raise core.BridgeError('Scoped branch or HEAD changed; stop and review again')
    target = core.safe_path(path)
    if not target.parent.is_dir():
        raise core.BridgeError('Scoped writes require an existing parent directory')
    return target


def _state(target: Path, path: str):
    if target.is_symlink():
        raise core.BridgeError('Symlink is not a scoped source file')
    if not target.exists():
        return 'NEW', 0o644
    st = target.lstat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise core.BridgeError('Only regular, single-link source files may be edited')
    raw = target.read_bytes()
    core.enforce_verified_artifact_limit(path, len(raw))
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        raise core.BridgeError('Only UTF-8 source files may be edited') from None
    if b'\x00' in raw:
        raise core.BridgeError('Only text source files may be edited')
    return hashlib.sha256(raw).hexdigest(), stat.S_IMODE(st.st_mode) & 0o777


def _receipt(repository, branch, head, path, sha256):
    return {'repository': repository, 'branch': branch, 'head': head,
            'path': path, 'sha256': sha256, 'production_access': False}


def verify_file(repository: str, branch: str, head: str, path: str) -> dict:
    """Independently observe the exact scoped target without returning source text."""
    validate_target(repository, branch, path)
    with core.repository_context(repository), core.locked():
        target = _checked_target(repository, branch, head, path)
        actual, _ = _state(target, path)
        return _receipt(repository, branch, head, path, actual)


def write_file(repository: str, branch: str, head: str, path: str,
               content: str, expected_sha256: str) -> dict:
    """Compare and atomically replace just one scoped text file; never commits."""
    if (not isinstance(expected_sha256, str) or
        (expected_sha256 != 'NEW' and not SHA.fullmatch(expected_sha256))):
        raise core.BridgeError('Expected file SHA-256 or NEW is required')
    if not isinstance(content, str) or '\x00' in content:
        raise core.BridgeError('Only UTF-8 text source is accepted')
    try:
        raw = content.encode('utf-8')
    except UnicodeError:
        raise core.BridgeError('Only UTF-8 text source is accepted') from None
    validate_target(repository, branch, path)
    core.enforce_verified_artifact_limit(path, len(raw))
    desired = hashlib.sha256(raw).hexdigest()
    with core.repository_context(repository), core.locked():
        target = _checked_target(repository, branch, head, path)
        current, mode = _state(target, path)
        if current != expected_sha256:
            raise core.BridgeError('Scoped file changed; stop and review again')
        core.audit('scoped_write_intent', branch=branch, head=head, path=path,
                   before_sha256=current, after_sha256=desired)
        if current != desired:
            temp = target.with_name('.bridge-' + uuid.uuid4().hex)
            try:
                with temp.open('xb') as handle:
                    handle.write(raw)
                    os.fchmod(handle.fileno(), mode)
                    handle.flush()
                    os.fsync(handle.fileno())
                # Recheck exact scope, revision and file precondition immediately
                # before publication, including the path's symlink checks.
                if _checked_target(repository, branch, head, path) != target or _state(target, path)[0] != current:
                    raise core.BridgeError('Scoped target changed before publication')
                os.replace(temp, target)
                fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temp.unlink(missing_ok=True)
        # An error after publication is uncertain, never a retry recommendation.
        observed = _checked_target(repository, branch, head, path)
        actual, _ = _state(observed, path)
        if actual != desired:
            raise core.BridgeError('Scoped write verification failed; reconcile before further writes')
        core.audit('scoped_write_verified', branch=branch, head=head, path=path,
                   before_sha256=current, after_sha256=actual)
        return {**_receipt(repository, branch, head, path, actual),
                'before_sha256': current, 'changed': current != actual}
