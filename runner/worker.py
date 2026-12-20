"""Offline test worker. Never receives the GitHub token or production mounts."""
from __future__ import annotations
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time

QUEUE = Path('/queue')
ALLOWED = {'pytest', 'react_build', 'bridge_syntax', 'wedding_syntax', 'career_test', 'career_syntax', 'bolt_api_tests', 'bolt_desktop_syntax', 'crew_ai_backend_tests', 'crew_ai_js_tests'}
# Bound the one compiled JS entry, not general source files or other assets.
FRONTEND_ARTIFACT_MAX = {'app/static/react/player.js': 450_000,
                         'app/static/react/player.css': 250_000}
TEST_UID = 10002
TEST_GID = 10002


def _drop_test_privileges():
    """Executed in the child immediately before launching untrusted repository code."""
    os.setgroups([])
    os.setgid(TEST_GID)
    os.setuid(TEST_UID)


def _assign_to_test_user(root: Path):
    # Copies are fresh ordinary files from a server-controlled snapshot.
    for folder, dirs, files in os.walk(root, followlinks=False):
        os.chown(folder, TEST_UID, TEST_GID, follow_symlinks=False)
        for name in files:
            os.chown(os.path.join(folder, name), TEST_UID, TEST_GID, follow_symlinks=False)
        for name in dirs:
            target = os.path.join(folder, name)
            if os.path.islink(target):
                os.lchown(target, TEST_UID, TEST_GID)


def _run_check(cmd, cwd, env):
    process = subprocess.Popen(
        cmd, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, preexec_fn=_drop_test_privileges,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=210)
        return process.returncode, output[-18000:]
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        output, _ = process.communicate()
        return 124, 'Time limit exceeded (210 seconds). ' + output[-1500:]



def execute(ticket: dict) -> dict:
    job_id = ticket['job_id']
    kind = ticket['kind']
    if kind not in ALLOWED or not isinstance(job_id, str) or len(job_id) != 32 or any(c not in '0123456789abcdef' for c in job_id):
        raise ValueError('Invalid job')
    repository = ticket.get('repository', 'Prithvi7007/crew_games')
    checks_by_repo = {
        'Prithvi7007/crew_games': {'pytest', 'react_build'},
        'Prithvi7007/crew-dev-bridge': {'pytest', 'bridge_syntax'},
        'Prithvi7007/Wedding_Website_Final': {'pytest', 'wedding_syntax'},
        'Prithvi7007/Career-intelligence': {'career_test', 'career_syntax'},
        'Prithvi7007/Bolt_ai': {'bolt_api_tests', 'bolt_desktop_syntax'},
        'Prithvi7007/crew-ai': {'crew_ai_backend_tests', 'crew_ai_js_tests'},
    }
    if repository not in checks_by_repo:
        raise ValueError('Unsupported repository')
    if kind not in checks_by_repo[repository]:
        raise ValueError('Check kind does not match repository')
    snapshot = QUEUE / 'snapshots' / job_id
    if not snapshot.is_dir():
        raise ValueError('Missing source snapshot')
    with tempfile.TemporaryDirectory(prefix='crew-check-') as tmp:
        root = Path(tmp)
        # Keep the top-level temporary directory owned by the supervisor.
        # The unprivileged test process only needs traversal permission.
        os.chmod(root, 0o711)
        working = root / 'source'
        home = root / 'home'
        home.mkdir(mode=0o700)
        os.chown(home, TEST_UID, TEST_GID)
        # Running builds/tests only inside the unprivileged, network-disabled worker.
        shutil.copytree(snapshot, working, symlinks=False)
        env = {'HOME': str(home), 'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
               'LANG': 'C.UTF-8', 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': str(working),
               'CI': '1', 'CREW_ENV': 'development'}
        if kind == 'pytest':
            python = '/opt/wedding-venv/bin/python' if repository == 'Prithvi7007/Wedding_Website_Final' else 'python'
            cmd, cwd = [python, '-m', 'pytest', '-q'], working
        elif kind == 'wedding_syntax':
            cmd, cwd = ['/opt/wedding-venv/bin/python', '-m', 'compileall', '-q', 'app', 'tests', 'wsgi.py'], working
        elif kind == 'bridge_syntax':
            cmd, cwd = ['python', '-m', 'compileall', '-q', 'bridge', 'host', 'runner', 'tests'], working
        elif kind == 'bolt_api_tests':
            env['PYTHONPATH'] = str(working / 'services' / 'api')
            cmd, cwd = ['/opt/bolt-venv/bin/python', '-m', 'pytest', '-q', 'services/api/tests'], working
        elif kind == 'bolt_desktop_syntax':
            cmd, cwd = ['node', '--check', 'apps/desktop/electron/main.cjs'], working
        elif kind == 'crew_ai_backend_tests':
            cmd, cwd = ['/opt/crew-ai-venv/bin/python', '-m', 'pytest', '-q'], working
        elif kind == 'crew_ai_js_tests':
            cmd, cwd = ['node', '--test', 'tests/test_history_races.mjs', 'tests/test_workspace_races.mjs', 'tests/test_disclosure.mjs'], working
        elif kind == 'career_test':
            cmd, cwd = ['node', '--test'], working
        elif kind == 'career_syntax':
            cmd, cwd = ['node', '--check', 'server.mjs'], working
        else:
            frontend = working / 'frontend'
            (frontend / 'node_modules').symlink_to('/opt/frontend/node_modules', target_is_directory=True)
            cmd, cwd = ['npm', 'run', 'build'], frontend
        # The queue is mounted /queue with permissions 2770, owned by
        # 10001:10001. The child is 10002:10002 and cannot traverse it.
        # Only this temp checkout is given to the test UID.
        _assign_to_test_user(working)
        code, output = _run_check(cmd, cwd, env)

        if kind == 'react_build' and code == 0:
            # Only the supervisor copies bounded, known outputs out of the
            # unprivileged, network-disabled build checkout.
            import hashlib
            import stat
            import uuid
            allowed = ('app/static/react/player.js', 'app/static/react/player.css')
            export_root = QUEUE / 'artifacts' / job_id
            export_root.mkdir(parents=True, exist_ok=False)
            # Supervisor is 0:10001; bridge is 10001:10001.
            # Do not rely on host umask or inherited directory modes.
            os.chown(export_root, 0, 10001)
            os.chmod(export_root, 0o750)
            manifest = {}
            try:
                for rel in allowed:
                    path = working / rel
                    st = path.lstat()
                    if not stat.S_ISREG(st.st_mode) or st.st_size > FRONTEND_ARTIFACT_MAX[rel]:
                        raise ValueError('Unsafe or oversized frontend artifact')
                    raw = path.read_bytes()
                    raw.decode('utf-8')
                    if len(raw) > FRONTEND_ARTIFACT_MAX[rel]:
                        raise ValueError('Oversized frontend artifact')
                    dest = export_root / Path(rel).name
                    dest.write_bytes(raw)
                    os.chown(dest, 0, 10001)
                    os.chmod(dest, 0o640)
                    manifest[rel] = hashlib.sha256(raw).hexdigest()
                manifest_file = export_root / 'manifest.json'
                manifest_file.write_text(json.dumps(manifest))
                os.chown(manifest_file, 0, 10001)
                os.chmod(manifest_file, 0o640)
            except Exception:
                shutil.rmtree(export_root, ignore_errors=True)
                raise
        return {'job_id': job_id, 'branch': ticket['branch'], 'fingerprint': ticket['fingerprint'],
                'repository': repository,
                'kind': kind, 'state': 'passed' if code == 0 else 'failed',
                'exit_code': code, 'output': output}


def main():
    if os.geteuid() != 0 or os.getegid() != 10001:
        raise RuntimeError('Runner supervisor must be 0:10001 to drop test privileges')
    os.umask(0o007)
    (QUEUE / 'results').mkdir(parents=True, exist_ok=True)
    while True:
        for job_path in sorted((QUEUE / 'jobs').glob('*.json')):
            if job_path.name.endswith('.tmp'):
                continue
            job_id = job_path.stem
            result_path = QUEUE / 'results' / (job_id + '.json')
            if result_path.exists():
                job_path.unlink(missing_ok=True)
                continue
            try:
                ticket = json.loads(job_path.read_text())
                result = execute(ticket)
            except Exception as exc:
                result = {'job_id': job_id, 'kind': 'unknown', 'state': 'failed',
                          'exit_code': 125, 'output': f'Worker failed: {type(exc).__name__}'}
            tmp = result_path.with_suffix('.tmp')
            tmp.write_text(json.dumps(result))
            os.replace(tmp, result_path)
            job_path.unlink(missing_ok=True)
            snapshot = QUEUE / 'snapshots' / job_id
            shutil.rmtree(snapshot, ignore_errors=True)
        time.sleep(2)

if __name__ == '__main__':
    main()
