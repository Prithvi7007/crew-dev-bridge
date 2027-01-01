"""Existing-agent manifest dispatch; synthetic host/GitHub only."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from bridge import release_gateway as gateway
from host import release_agent as agent

DIGEST = "a" * 64
REV = "b" * 40
TARGET = "example-app"
CFG = {"targets": [TARGET, "other-app"], "python": "/trusted/python",
       "operator": "/trusted/operator", "operator_sha256": DIGEST}

class DeliveryGatewayTests(unittest.TestCase):
    def test_legacy_wire_unchanged(self):
        client = Mock()
        client.__enter__ = Mock(return_value=client)
        client.__exit__ = Mock(return_value=False)
        client.recv.return_value = b'{"ok":true}\n'
        with patch.object(gateway.socket, "socket", return_value=client):
            self.assertTrue(gateway.call("start")["ok"])
            self.assertEqual(json.loads(client.sendall.call_args.args[0]), {"operation": "start"})
            self.assertTrue(gateway.call("start", TARGET, DIGEST)["ok"])
            self.assertEqual(json.loads(client.sendall.call_args.args[0]),
                             {"operation": "start", "target": TARGET, "plan_digest": DIGEST})

    def test_gateway_rejects_caller_paths_and_wrong_plan(self):
        with patch.object(gateway.socket, "socket") as sock:
            for args in [("start", "../etc", DIGEST), ("start", TARGET, "no"),
                         ("plan", TARGET, DIGEST), ("start", None, DIGEST), ("shell", TARGET)]:
                self.assertFalse(gateway.call(*args)["ok"])
            sock.assert_not_called()

class AgentTests(unittest.TestCase):
    def setUp(self):
        self.stack = __import__("contextlib").ExitStack()
        self.addCleanup(self.stack.close)
        self.temp = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.stack.enter_context(patch.object(agent, "STATE_DIR", Path(self.temp)))
        self.stack.enter_context(patch.object(agent, "STATE_FILE", Path(self.temp) / "legacy.json"))
        self.stack.enter_context(patch.object(agent, "_active", False))
        # The real protected file checks are covered separately; tests run unprivileged.
        self.stack.enter_context(patch.object(agent, "_operator_state", side_effect=self.state))
        self.config = self.stack.enter_context(patch.object(agent, "_operator_config", return_value=CFG))
        self.call = self.stack.enter_context(patch.object(agent, "_operator_call", side_effect=self.operator))
        self.thread = self.stack.enter_context(patch.object(agent.threading, "Thread"))

    def state(self):
        p = Path(self.temp) / "operator-status.json"
        return json.loads(p.read_text()) if p.exists() else {"state": "idle"}

    def operator(self, cfg, action, target, digest=None):
        if action == "inspect":
            return {"plan": DIGEST}
        if action == "delivery-plan":
            return {"phase": "awaiting-owner-approval", "approval_binding": {"plan": DIGEST}}
        if action == "deliver":
            return {"phase": "healthy", "revision": REV}
        if action == "status":
            return {"phase": "healthy", "revision": REV}
        raise AssertionError(action)

    def dispatch(self, op, target=TARGET, **kw):
        return agent.dispatch({"operation": op, "target": target, **kw})

    def test_not_enrolled_and_injected_fields(self):
        for data in ({"operation":"start","target":TARGET,"command":"bash","plan_digest":DIGEST},
                     {"operation":"start","target":TARGET,"approval":True,"plan_digest":DIGEST},
                     {"operation":"plan","target":"../etc"}, {"operation":"plan","target":"unknown"}):
            self.assertFalse(agent.dispatch(data)["ok"])
        self.call.assert_not_called()

    def test_exact_plan_and_queue(self):
        p = self.dispatch("plan")
        self.assertTrue(p["ok"])
        self.assertEqual(p["plan_digest"], DIGEST)
        self.assertFalse(self.dispatch("start", plan_digest="f"*64)["ok"])
        self.thread.assert_not_called()
        q = self.dispatch("start", plan_digest=DIGEST)
        self.assertEqual(q["state"], "queued")
        self.assertEqual(self.state()["plan_digest"], DIGEST)
        self.thread.return_value.start.assert_called_once()
        self.assertFalse(self.dispatch("start", plan_digest=DIGEST)["ok"])
        self.assertFalse(agent.dispatch({"operation":"start"})["ok"])
        self.assertEqual(self.dispatch("status", "other-app")["state"], "idle")

    def test_terminal_result_preserved(self):
        agent._run_operator("job", TARGET, DIGEST, CFG)
        self.assertEqual(self.state()["state"], "passed")
        self.assertEqual(self.state()["revision"], REV)
        self.assertEqual(self.dispatch("status")["state"], "passed")

    def test_unknown_outcome_never_replayed(self):
        def fail(cfg, action, target, digest=None):
            if action == "deliver":
                raise agent.ReleaseError("timeout")
            return {"phase": "merge-intent"}
        self.call.side_effect = fail
        agent._run_operator("job", TARGET, DIGEST, CFG)
        self.assertEqual(self.state()["state"], "interrupted")
        self.assertFalse(self.dispatch("start", plan_digest=DIGEST)["ok"])
        self.assertEqual(self.dispatch("status")["state"], "interrupted")
        self.assertEqual([c.args[1] for c in self.call.call_args_list].count("deliver"), 1)

    def test_rollback_reconciles_only_known_terminal(self):
        def fail(cfg, action, target, digest=None):
            if action == "deliver":
                raise agent.ReleaseError("failed")
            return {"phase": "rolled-back"}
        self.call.side_effect = fail
        agent._run_operator("job", TARGET, DIGEST, CFG)
        self.assertEqual(self.state()["operator_phase"], "rolled-back")
        self.assertEqual(self.state()["state"], "failed")

    def test_oauth_pending_keeps_gate(self):
        self.call.side_effect = lambda *a: {"phase":"awaiting-oauth","revision":REV}
        agent._run_operator("job", TARGET, DIGEST, CFG)
        self.assertEqual(self.state()["state"], "awaiting-oauth")
        self.assertFalse(self.dispatch("start", plan_digest=DIGEST)["ok"])
        self.call.side_effect = self.operator
        self.assertEqual(self.dispatch("status")["state"], "passed")

    def test_configuration_drift_blocks_execution(self):
        self.config.return_value = {**CFG, "operator_sha256":"f"*64}
        self.call.side_effect = lambda *a: {"phase":"enrolled"}
        agent._run_operator("job", TARGET, DIGEST, CFG)
        self.assertEqual(self.state()["state"], "interrupted")
        self.call.assert_not_called()

class AgentInvocationTests(unittest.TestCase):
    def test_fixed_argv_not_shell(self):
        with patch.object(agent.subprocess, "run", return_value=Mock(returncode=0, stdout=b'{"phase":"healthy"}')) as run:
            agent._operator_call(CFG, "deliver", TARGET, DIGEST)
            self.assertEqual(run.call_args.args[0], [CFG["python"], "-I", CFG["operator"], "deliver", TARGET, "--expected-plan", DIGEST])
            self.assertNotIn("shell", run.call_args.kwargs)
            with self.assertRaises(agent.ReleaseError):
                agent._operator_call(CFG, "bash", TARGET, DIGEST)
            with self.assertRaises(agent.ReleaseError):
                agent._operator_call(CFG, "deliver", "../etc", DIGEST)
            self.assertEqual(run.call_count, 1)

if __name__ == "__main__":
    unittest.main()
