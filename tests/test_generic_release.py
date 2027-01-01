"""Offline contract tests: mocked GitHub, no deployment actions or live tests."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bridge import generic_release as g

REPO = "prithvi7007/demo"
REV = "a" * 40
QUAL_BLOB = "b" * 40
REL_BLOB = "c" * 40


class GenericReleaseTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.token = Path(self.temp.name) / "token"
        self.token.write_text("fixture-only")
        self.journal = Path(self.temp.name) / "journal"
        self.env = patch.dict(os.environ, {"CREW_GENERIC_RELEASE_OWNER": "Prithvi7007"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.paths = patch.multiple(g, TOKEN=self.token, JOURNAL=self.journal)
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.responses = {
            "": {"full_name": REPO, "default_branch": "main"},
            "/branches/main": {"commit": {"sha": REV}, "protected": True},
            "/actions/workflows/release-qualification.yml": {
                "id": 1, "state": "active", "path": ".github/workflows/release-qualification.yml"},
            "/actions/workflows/production-release.yml": {
                "id": 2, "state": "active", "path": ".github/workflows/production-release.yml"},
            f"/contents/.github/workflows/release-qualification.yml?ref={REV}": {"type": "file", "sha": QUAL_BLOB},
            f"/contents/.github/workflows/production-release.yml?ref={REV}": {"type": "file", "sha": REL_BLOB},
            "/environments/production": {"name": "production"},
            f"/actions/workflows/1/runs?event=push&branch=main&head_sha={REV}&per_page=10": {
                "workflow_runs": [{"head_sha": REV, "head_branch": "main", "event": "push",
                                   "workflow_id": 1, "id": 55, "run_attempt": 1,
                                   "status": "completed", "conclusion": "success"}]},
            "/actions/runs/55/attempts/1/jobs?per_page=100": {"jobs": [
                {"name": "release-qualification", "status": "completed", "conclusion": "success"}]},
        }
        self.calls = []
        self.fail_dispatch = False
        def api(repo, endpoint, payload=None):
            self.assertEqual(repo, REPO)
            self.calls.append((endpoint, payload))
            if endpoint == "/actions/workflows/2/dispatches":
                if self.fail_dispatch:
                    raise g.ReleaseError("github_request_failed")
                return {}
            return self.responses[endpoint]
        self.api = patch.object(g, "_api", side_effect=api)
        self.api.start()
        self.addCleanup(self.api.stop)

    def get_plan(self):
        p = g.plan(REPO)
        self.assertTrue(p["ok"], p)
        return p

    def writes(self):
        return [c for c in self.calls if c[1] is not None]

    def test_default_disabled_without_explicit_owner_credential(self):
        self.token.unlink()
        self.assertEqual(g.plan(REPO)["error"], "generic_release_not_operator_configured")
        self.assertFalse(self.calls)

    def test_wrong_owner_or_invalid_repository_never_calls_github(self):
        for repo in ("attacker/demo", "Prithvi7007/../other", "Prithvi7007/demo?x=1", None):
            self.assertFalse(g.plan(repo)["ok"])
        self.assertFalse(self.calls)

    def test_read_only_plan_binds_exact_revision_and_workflows(self):
        p = self.get_plan()
        self.assertEqual(p["revision"], REV)
        self.assertEqual(p["qualification_blob"], QUAL_BLOB)
        self.assertEqual(p["release_workflow_blob"], REL_BLOB)
        self.assertEqual(p["environment"], "production")
        self.assertFalse(self.writes())
        self.assertFalse(self.journal.exists())

    def test_unsafe_or_unqualified_main_fails(self):
        self.responses["/branches/main"]["protected"] = False
        self.assertEqual(g.plan(REPO)["error"], "protected_main_required")
        self.responses["/branches/main"]["protected"] = True
        self.responses["/actions/runs/55/attempts/1/jobs?per_page=100"]["jobs"][0]["conclusion"] = "failure"
        self.assertEqual(g.plan(REPO)["error"], "qualification_job_missing_or_failed")
        self.assertFalse(self.writes())

    def test_missing_latest_green_run_rejects_even_if_older_passed(self):
        runs = self.responses[f"/actions/workflows/1/runs?event=push&branch=main&head_sha={REV}&per_page=10"]["workflow_runs"]
        runs.insert(0, {**runs[0], "id": 56, "conclusion": "failure"})
        self.assertEqual(g.plan(REPO)["error"], "qualification_not_green")

    def test_changed_plan_rejects_dispatch(self):
        p = self.get_plan()
        self.responses[f"/contents/.github/workflows/production-release.yml?ref={REV}"]["sha"] = "d" * 40
        self.assertEqual(g.start(REPO, p["plan_digest"])["error"], "release_plan_changed")
        self.assertFalse(self.writes())

    def test_exact_plan_one_dispatch_only(self):
        p = self.get_plan()
        self.assertEqual(g.start(REPO, p["plan_digest"])["state"], "requested")
        self.assertEqual(g.start(REPO, p["plan_digest"])["error"], "release_already_requested")
        self.assertEqual(self.writes(), [("/actions/workflows/2/dispatches",
            {"ref": "main", "inputs": {"revision": REV, "release_id": p["release_id"]}})])
        self.assertTrue(self.get_plan()["already_requested"])

    def test_uncertain_dispatch_never_replayed(self):
        p = self.get_plan()
        self.fail_dispatch = True
        self.assertEqual(g.start(REPO, p["plan_digest"])["error"], "dispatch_outcome_unknown")
        self.assertEqual(g.start(REPO, p["plan_digest"])["error"], "release_already_requested")
        self.assertEqual(len(self.writes()), 1)

    def set_run(self, state="completed", conclusion="success"):
        p = self.get_plan()
        g.start(REPO, p["plan_digest"])
        self.responses[f"/actions/workflows/2/runs?event=workflow_dispatch&head_sha={REV}&per_page=100"] = {
            "workflow_runs": [{"id": 77, "display_title": "CREW release " + p["release_id"],
                "head_sha": REV, "head_branch": "main", "event": "workflow_dispatch", "workflow_id": 2,
                "status": state, "conclusion": conclusion}]}
        return p

    def test_green_workflow_does_not_prove_deployment(self):
        self.set_run()
        self.responses[f"/deployments?sha={REV}&environment=production&per_page=100"] = []
        self.assertEqual(g.status(REPO, REV)["state"], "production_deployment_unverified")

    def test_unrelated_deployment_does_not_prove_success(self):
        self.set_run()
        self.responses[f"/deployments?sha={REV}&environment=production&per_page=100"] = [
            {"id": 9, "sha": REV, "environment": "production"}]
        self.responses["/deployments/9/statuses?per_page=1"] = [
            {"state": "success", "log_url": "https://github.com/prithvi7007/demo/actions/runs/777"}]
        self.assertEqual(g.status(REPO, REV)["state"], "production_deployment_unverified")

    def test_exact_environment_deployment_verified(self):
        self.set_run()
        self.responses[f"/deployments?sha={REV}&environment=production&per_page=100"] = [
            {"id": 9, "sha": REV, "environment": "production"}]
        self.responses["/deployments/9/statuses?per_page=1"] = [
            {"state": "success", "log_url": "https://github.com/Prithvi7007/demo/actions/runs/77/job/1"}]
        self.assertEqual(g.status(REPO, REV)["state"], "deployment_reported_success")

    def test_failed_run_not_a_success_or_automatic_retry(self):
        self.set_run(conclusion="failure")
        result = g.status(REPO, REV)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["rollback"], "inspect_workflow_receipt")
        self.assertEqual(len(self.writes()), 1)

    def test_redirect_refused(self):
        with self.assertRaisesRegex(g.ReleaseError, "github_redirect_refused"):
            g.NoRedirect().redirect_request(None, None, 302, "", {}, "https://example.org")


if __name__ == "__main__":
    unittest.main()

class ExistingInterfaceTest(unittest.TestCase):
    def test_legacy_no_argument_calls_and_new_route_remain_separate(self):
        import ast
        from types import SimpleNamespace
        from unittest.mock import Mock
        source = Path(__file__).resolve().parents[1] / "bridge" / "server.py"
        tree = ast.parse(source.read_text())
        names = {"crew_release_capabilities", "crew_release_plan", "crew_release_execute", "crew_release_status"}
        functions = []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in names:
                node.decorator_list = []
                functions.append(node)
        legacy = SimpleNamespace(call=Mock(return_value={"legacy": True}))
        generic = SimpleNamespace(plan=Mock(), start=Mock(), status=Mock())
        namespace = {"release_gateway": legacy, "generic_release": generic}
        exec(compile(ast.Module(body=functions, type_ignores=[]), "<interface>", "exec"), namespace)
        for fname, op in (("crew_release_capabilities", "capabilities"), ("crew_release_plan", "plan"),
                          ("crew_release_execute", "start"), ("crew_release_status", "status")):
            self.assertEqual(namespace[fname](), {"legacy": True})
            legacy.call.assert_called_with(op)
        generic.plan.assert_not_called()
        generic.start.assert_not_called()
        generic.status.assert_not_called()
        self.assertFalse(namespace["crew_release_execute"](repository=REPO)["ok"])
        self.assertFalse(namespace["crew_release_status"](revision=REV)["ok"])
        namespace["crew_release_plan"](REPO)
        generic.plan.assert_called_once_with(REPO)
        namespace["crew_release_execute"](REPO, "a" * 64)
        generic.start.assert_called_once_with(REPO, "a" * 64)
        namespace["crew_release_status"](REPO, REV)
        generic.status.assert_called_once_with(REPO, REV)
