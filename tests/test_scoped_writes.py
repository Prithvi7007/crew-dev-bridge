import hashlib
import json
from contextlib import contextmanager

import pytest

from bridge import core, scoped_writes
from test_core import workspace, git

SCOPE = {'repository': 'crew_games', 'branch': 'feature/test-badges', 'path': 'README.md'}


@pytest.fixture
def approved(workspace, monkeypatch):
    monkeypatch.setenv(scoped_writes.ENV, json.dumps([SCOPE]))
    return {**SCOPE, 'head': git(workspace, 'rev-parse', 'HEAD')}


def write(approved, content='new text\n', expected=None):
    if expected is None:
        expected = hashlib.sha256(b'hello\n').hexdigest()
    return scoped_writes.write_file(**approved, content=content, expected_sha256=expected)


def test_disabled_by_default(workspace, monkeypatch):
    monkeypatch.delenv(scoped_writes.ENV, raising=False)
    scope = {**SCOPE, 'head': git(workspace, 'rev-parse', 'HEAD')}
    with pytest.raises(core.BridgeError, match='not operator approved'):
        write(scope)
    assert (workspace / 'README.md').read_text() == 'hello\n'


def test_exact_scope_write_and_independent_verification(workspace, approved):
    receipt = write(approved)
    assert receipt == {**approved, 'sha256': hashlib.sha256(b'new text\n').hexdigest(),
                       'before_sha256': hashlib.sha256(b'hello\n').hexdigest(),
                       'production_access': False, 'changed': True}
    assert scoped_writes.verify_file(**approved) == {**approved, 'sha256': receipt['sha256'], 'production_access': False}
    assert (workspace / 'README.md').read_bytes() == b'new text\n'
    assert git(workspace, 'rev-parse', 'HEAD') == approved['head']
    assert git(workspace, 'branch', '--show-current') == approved['branch']
    events = [json.loads(line) for line in core.AUDIT.read_text().splitlines()]
    assert [e['event'] for e in events] == ['scoped_write_intent', 'scoped_write_verified']
    assert all('new text' not in json.dumps(e) for e in events)
    with pytest.raises(core.BridgeError, match='changed'):
        write(approved)
    assert (workspace / 'README.md').read_bytes() == b'new text\n'


@pytest.mark.parametrize('override', [
    {'repository': 'wedding'}, {'branch': 'feature/wrong'}, {'branch': 'main'},
    {'head': 'a'*40}, {'head': 'HEAD'}, {'path': 'different.md'},
    {'path': '../README.md'}, {'path': '.github/workflows/ci.yml'}, {'path': 'secrets/token'},
    {'path': 'README.md/'}, {'path': 'README.md//anything'}, {'path': 'private.pem'},
])
def test_wrong_target_or_revision_cannot_mutate(workspace, approved, override):
    with pytest.raises(core.BridgeError):
        write({**approved, **override})
    assert (workspace / 'README.md').read_bytes() == b'hello\n'
    assert not core.AUDIT.exists()


def test_scope_config_rejects_duplicates_and_invalid_entries(workspace, approved, monkeypatch):
    for cfg in ([SCOPE, SCOPE], [SCOPE, {**SCOPE, 'branch':'main'}], [SCOPE, {**SCOPE, 'path':'.env'}], {'targets':[SCOPE]}):
        monkeypatch.setenv(scoped_writes.ENV, json.dumps(cfg))
        with pytest.raises(core.BridgeError, match='catalog invalid'):
            write(approved)
    assert (workspace / 'README.md').read_bytes() == b'hello\n'


def test_branch_and_head_checked_inside_workspace_lock(workspace, approved, monkeypatch):
    original = core.locked
    @contextmanager
    def branch_changed():
        with original():
            git(workspace, 'checkout', '-qb', 'feature/other')
            yield
    monkeypatch.setattr(core, 'locked', branch_changed)
    with pytest.raises(core.BridgeError, match='branch or HEAD changed'):
        write(approved)
    assert (workspace / 'README.md').read_bytes() == b'hello\n'


def test_head_advance_on_same_branch_denied(workspace, approved):
    git(workspace, 'commit', '--allow-empty', '-m', 'Advance')
    with pytest.raises(core.BridgeError, match='branch or HEAD changed'):
        write(approved)
    assert (workspace / 'README.md').read_bytes() == b'hello\n'


def test_symlink_and_hardlink_denied(workspace, approved, tmp_path):
    victim = tmp_path / 'victim'
    victim.write_bytes(b'hello\n')
    (workspace / 'README.md').unlink()
    (workspace / 'README.md').symlink_to(victim)
    with pytest.raises(core.BridgeError):
        write(approved)
    (workspace / 'README.md').unlink()
    (workspace / 'README.md').hardlink_to(victim)
    with pytest.raises(core.BridgeError):
        write(approved)
    assert victim.read_bytes() == b'hello\n'


def test_new_file_and_nonexistent_parent(workspace, approved, monkeypatch):
    new = {**approved, 'path': 'new.md'}
    monkeypatch.setenv(scoped_writes.ENV, json.dumps([{**SCOPE, 'path': 'new.md'}]))
    assert scoped_writes.verify_file(**new)['sha256'] == 'NEW'
    assert write(new, expected='NEW')['sha256'] == hashlib.sha256(b'new text\n').hexdigest()
    with pytest.raises(core.BridgeError):
        write(new, expected='NEW')
    bad = {**approved, 'path': 'absent/new.md'}
    monkeypatch.setenv(scoped_writes.ENV, json.dumps([{**SCOPE, 'path':'absent/new.md'}]))
    with pytest.raises(core.BridgeError, match='existing parent'):
        write(bad, expected='NEW')
    assert not (workspace / 'absent').exists()


def test_file_precondition_and_binary_denied(workspace, approved):
    with pytest.raises(core.BridgeError):
        write(approved, expected='NEW')
    with pytest.raises(core.BridgeError):
        write(approved, expected='b'*64)
    with pytest.raises(core.BridgeError):
        write(approved, content='bad\x00content')
    binary = b'\xff\x00'
    (workspace / 'README.md').write_bytes(binary)
    with pytest.raises(core.BridgeError):
        write(approved, expected=hashlib.sha256(binary).hexdigest())
    assert (workspace / 'README.md').read_bytes() == binary


def test_concurrent_same_precondition_at_most_one_write(workspace, approved):
    from concurrent.futures import ThreadPoolExecutor
    def attempt(content):
        try:
            return write(approved, content=content)
        except core.BridgeError:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(attempt, ['first\n', 'second\n']))
    successful = [r for r in receipts if r]
    assert len(successful) == 1
    assert scoped_writes.verify_file(**approved)['sha256'] == successful[0]['sha256']


def test_revoked_before_publication_is_denied(workspace, approved, monkeypatch):
    check = scoped_writes._checked_target
    count = 0
    def revoke(*args):
        nonlocal count
        count += 1
        if count == 2:
            monkeypatch.setenv(scoped_writes.ENV, '[]')
        return check(*args)
    monkeypatch.setattr(scoped_writes, '_checked_target', revoke)
    with pytest.raises(core.BridgeError, match='not operator approved'):
        write(approved)
    assert (workspace / 'README.md').read_bytes() == b'hello\n'
    assert not list(workspace.glob('.bridge-*'))


def test_restored_bai_tool_registrations_use_existing_exact_scope_gate(workspace, monkeypatch):
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / 'bridge' / 'server.py').read_text()
    module = ast.parse(source)
    names = {'crew_write_file_scoped', 'crew_verify_file_scoped'}
    functions = [node for node in module.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in functions} == names
    for node in functions:
        assert any(ast.unparse(d) == 'mcp.tool()' for d in node.decorator_list)
        node.decorator_list = []
    namespace = {'scoped_writes': scoped_writes}
    exec(compile(ast.Module(body=functions, type_ignores=[]), '<scoped registrations>', 'exec'), namespace)
    monkeypatch.delenv(scoped_writes.ENV, raising=False)
    scope = {**SCOPE, 'head': git(workspace, 'rev-parse', 'HEAD')}
    before = (workspace / 'README.md').read_bytes()
    with pytest.raises(core.BridgeError, match='not operator approved'):
        namespace['crew_write_file_scoped'](**scope, content='unauthorized', expected_sha256=hashlib.sha256(before).hexdigest())
    with pytest.raises(core.BridgeError, match='not operator approved'):
        namespace['crew_verify_file_scoped'](**scope)
    assert (workspace / 'README.md').read_bytes() == before
