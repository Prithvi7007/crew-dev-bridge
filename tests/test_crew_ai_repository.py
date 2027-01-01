"""CREW AI private checkout, authorization and offline test isolation."""
import base64
import json
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

from bridge import core
from runner import worker


class CrewAIRepositoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.game = root / 'games'
        self.app = root / 'app'
        for checkout in (self.game, self.app):
            checkout.mkdir()
            for args in (('init', '-q', '-b', 'feature/test-repository'),
                         ('config', 'user.name', 'Test'), ('config', 'user.email', 'test@example.invalid')):
                subprocess.run(['git', '-C', str(checkout), *args], check=True, capture_output=True)
            (checkout / 'README.md').write_text('hello\n')
            subprocess.run(['git', '-C', str(checkout), 'add', '.'], check=True, capture_output=True)
            subprocess.run(['git', '-C', str(checkout), 'commit', '-qm', 'Initial'], check=True, capture_output=True)
        self.token = root / 'crew-ai-token'
        self.token.write_text('test-crew-ai-token')
        self.other_token = root / 'other-token'
        self.other_token.write_text('test-other-token')
        self.queue = root / 'queue'
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in [('WORKSPACE', self.game), ('CREW_AI_WORKSPACE', self.app),
                            ('CREW_AI_TOKEN_FILE', self.token), ('TOKEN_FILE', self.other_token),
                            ('QUEUE', self.queue), ('LOCK', self.queue / 'lock'), ('AUDIT', root / 'audit' / 'events')]:
            self.stack.enter_context(patch.object(core, name, value))

    def test_alias_and_independent_checkout(self):
        for alias in ('crew-ai', 'crew_ai', 'Prithvi7007/crew-ai'):
            with core.repository_context(alias):
                self.assertEqual(core.status()['repository'], core.CREW_AI_REPO)
                self.assertFalse(core.status()['production_access'])
                self.assertEqual(core._workspace(), self.app)
        with core.repository_context('crew-ai'):
            core.write_file('test-only.txt', 'test-only', 'NEW')
        self.assertTrue((self.app / 'test-only.txt').is_file())
        self.assertFalse((self.game / 'test-only.txt').exists())
        self.assertEqual(core._repo(), core.REPO)

    def test_checks_scoped_to_exact_source(self):
        with core.repository_context('crew-ai'):
            for kind in ('crew_ai_backend_tests', 'crew_ai_js_tests'):
                result = core.start_check(kind)
                record = json.loads((core.QUEUE / 'jobs' / (result['job_id'] + '.json')).read_text())
                self.assertEqual(record['repository'], core.CREW_AI_REPO)
                self.assertEqual(record['fingerprint'], core.fingerprint())
            with self.assertRaisesRegex(core.BridgeError, 'Unsupported check'):
                core.start_check('react_build')
            core.write_file('new.txt', 'test', 'NEW')
            with self.assertRaisesRegex(core.BridgeError, 'Both crew_ai_backend_tests and crew_ai_js_tests'):
                core.commit_and_push('test: both checks required')
        with core.repository_context('crew_games'):
            with self.assertRaisesRegex(core.BridgeError, 'different repository'):
                core.check_status(result['job_id'])
            with self.assertRaisesRegex(core.BridgeError, 'Unsupported check'):
                core.start_check('crew_ai_backend_tests')

    def test_legacy_pytest_alias_cannot_replace_js_gate(self):
        with core.repository_context('crew-ai'):
            result = core.start_check('pytest')
            self.assertEqual(result['kind'], 'crew_ai_backend_tests')
            ticket = json.loads((core.QUEUE / 'jobs' / (result['job_id'] + '.json')).read_text())
            self.assertEqual(ticket['kind'], 'crew_ai_backend_tests')
            core.write_file('new.txt', 'compatibility', 'NEW')
            # A legacy/backend pass alone must not allow a commit.
            with patch.object(core, '_check_passed', side_effect=lambda kind, _: kind == 'crew_ai_backend_tests'):
                with self.assertRaisesRegex(core.BridgeError, 'Both crew_ai_backend_tests and crew_ai_js_tests'):
                    core.commit_and_push('test: backend alone is not enough')

    def test_live_private_fetch_transport_is_hardened(self):
        with patch.object(core.subprocess, 'run', return_value=Mock(returncode=0, stdout='')) as run:
            with core.repository_context('crew-ai'):
                core._fetch_feature_branch('feature/test-private')
                argv = run.call_args.args[0]
                env = run.call_args.kwargs['env']
                self.assertIn('protocol.allow=never', argv)
                self.assertIn('protocol.https.allow=always', argv)
                self.assertEqual(env['GIT_CONFIG_GLOBAL'], '/dev/null')
                self.assertEqual(env['PATH'], '/usr/bin:/bin')
                self.assertEqual(env['GIT_CONFIG_KEY_0'], 'http.' + core.CREW_AI_REMOTE + '.extraHeader')

    def test_dedicated_github_token(self):
        response = Mock(status_code=200, content=b'{}')
        response.json.return_value = {}
        with patch.object(core.httpx, 'request', return_value=response) as req:
            with core.repository_context('crew-ai'):
                core.github_request('GET', 'git/ref/heads/main')
            self.assertEqual(req.call_args.args[1], 'https://api.github.com/repos/Prithvi7007/crew-ai/git/ref/heads/main')
            self.assertEqual(req.call_args.kwargs['headers']['Authorization'], 'Bearer test-crew-ai-token')
            with core.repository_context('crew_games'):
                core.github_request('GET', 'git/ref/heads/main')
            self.assertEqual(req.call_args.kwargs['headers']['Authorization'], 'Bearer test-other-token')

    def test_private_fetch_credential_only_for_exact_remote(self):
        with patch.object(core.subprocess, 'run', return_value=Mock(returncode=0, stdout='')) as run:
            with core.repository_context('crew-ai'):
                core._fetch_feature_branch('feature/test-private')
                argv = run.call_args.args[0]
                env = run.call_args.kwargs['env']
                self.assertIn(core.CREW_AI_REMOTE, argv)
                self.assertIn('refs/heads/feature/test-private', argv)
                self.assertIn('http.followRedirects=false', argv)
                self.assertNotIn('test-crew-ai-token', ' '.join(argv))
                self.assertEqual(env['GIT_CONFIG_KEY_0'], 'http.' + core.CREW_AI_REMOTE + '.extraHeader')
                self.assertEqual(env['GIT_CONFIG_VALUE_0'], 'Authorization: Basic ' + base64.b64encode(b'x-access-token:test-crew-ai-token').decode())
                core._git('status')
                self.assertNotIn('GIT_CONFIG_VALUE_0', run.call_args.kwargs['env'])
                with self.assertRaisesRegex(core.BridgeError, 'exact CREW AI remote'):
                    core._git('fetch', 'https://example.invalid', 'refs/heads/feature/test-private', private_crewai_fetch=True)
            with core.repository_context('crew_games'):
                core._fetch_feature_branch('feature/test-public')
                self.assertNotIn('GIT_CONFIG_VALUE_0', run.call_args.kwargs['env'])
                self.assertIn('origin', run.call_args.args[0])

    def test_credential_error_does_not_leak(self):
        with patch.object(core.subprocess, 'run', return_value=Mock(returncode=1, stderr='test-crew-ai-token')):
            with core.repository_context('crew-ai'):
                with self.assertRaises(core.BridgeError) as cm:
                    core._fetch_feature_branch('feature/test-private')
                self.assertNotIn('test-crew-ai-token', str(cm.exception))

    def test_offline_runner_rejects_cross_repository(self):
        ticket = {'job_id': 'a' * 32, 'repository': core.CREW_AI_REPO, 'kind': 'react_build'}
        with self.assertRaisesRegex(ValueError, 'Check kind does not match'):
            worker.execute(ticket)
        ticket.update(repository=core.BOLT_REPO, kind='crew_ai_js_tests')
        with self.assertRaisesRegex(ValueError, 'Check kind does not match'):
            worker.execute(ticket)

    def test_runner_uses_pinned_environment_and_js_suite(self):
        job = 'b' * 32
        snap = self.queue / 'snapshots' / job
        snap.mkdir(parents=True)
        (snap / 'README.md').write_text('test')
        ticket = {'job_id': job, 'repository': core.CREW_AI_REPO,
                  'branch': 'feature/test-private', 'fingerprint': 'abc'}
        with patch.object(worker, 'QUEUE', self.queue), patch.object(worker.os, 'chown'), patch.object(worker, '_assign_to_test_user'), patch.object(worker, '_run_check', return_value=(0, 'ok')) as run:
            result = worker.execute({**ticket, 'kind': 'crew_ai_backend_tests'})
            self.assertEqual(run.call_args.args[0], ['/opt/crew-ai-venv/bin/python', '-m', 'pytest', '-q'])
            self.assertEqual(result['state'], 'passed')
            result = worker.execute({**ticket, 'kind': 'crew_ai_js_tests'})
            self.assertEqual(run.call_args.args[0], ['node', '--test', 'tests/test_history_races.mjs', 'tests/test_workspace_races.mjs', 'tests/test_disclosure.mjs'])
            self.assertEqual(result['state'], 'passed')
            self.assertNotIn('GIT_CONFIG_VALUE_0', run.call_args.args[2])


if __name__ == '__main__':
    unittest.main()
