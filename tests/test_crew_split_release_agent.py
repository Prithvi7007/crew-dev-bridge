"""Offline contract tests. No production scripts, Docker, network or root process."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from host import crew_split_release_agent as a
from bridge import crew_split_release_gateway as gateway

NOW = 1_800_000_000
OLD, NEW, HEAD, TREE = "1"*40, "2"*40, "3"*40, "4"*40
SCRIPT = b"#!/bin/bash\n# synthetic; never executed\n"
PROOF = {
    "repo": a.REPOSITORY,
    "main":{"sha":NEW,"tree":TREE,"parents":[OLD,HEAD]},
    "head":{"sha":HEAD,"tree":TREE},
    "pr":{"number":42,"merged":True,"merge_commit_sha":NEW,"head_sha":HEAD,
          "base_sha":OLD,"base_ref":"main"},
    "retrieved_epoch":NOW-10,
}
PB = json.dumps(PROOF).encode()
APPROVAL = {
    "version":1, "repository":a.REPOSITORY, "approval_id":"a"*32, "pr":42,
    "previous_sha":OLD, "merged_sha":NEW, "tested_head":HEAD, "tree_sha":TREE,
    "image_id":"sha256:"+"b"*64,"acceptance_sha256":"c"*64,
    "script_sha256":a.sha256(SCRIPT),"proof_sha256":a.sha256(PB),
    "expires_epoch":NOW+800,
}


class ApprovalTests(unittest.TestCase):
    def check(self, approval=None, proof=None, script=SCRIPT, pb=PB, now=NOW, active=OLD):
        return a.validate_approval(approval if approval is not None else APPROVAL,
                                   proof if proof is not None else PROOF, script, pb, now, active)

    def test_exact_root_approval(self):
        self.assertEqual(self.check(), APPROVAL)

    def test_reject_extra_keys_and_wrong_repo(self):
        for changes in ({"shell":"bash"},{"repository":"other/repo"},{"version":True},{"pr":True}):
            with self.subTest(changes=changes), self.assertRaises(a.GateError):
                self.check({**APPROVAL,**changes})

    def test_reject_changed_script_and_proof_bytes(self):
        for kw in ({"script":SCRIPT+b" "},{"pb":PB+b" "}):
            with self.subTest(kw=kw), self.assertRaises(a.GateError):
                self.check(**kw)

    def test_reject_expiry_and_wrong_live_baseline(self):
        for kw in ({"now":NOW+801},{"active":"5"*40},
                   {"approval":{**APPROVAL,"expires_epoch":NOW+1000}}):
            with self.subTest(kw=kw), self.assertRaises(a.GateError):
                self.check(**kw)

    def test_reject_merge_identity_drift(self):
        bad=copy.deepcopy(PROOF)
        bad["main"]["parents"].reverse()
        data=json.dumps(bad).encode()
        with self.assertRaisesRegex(a.GateError,"merge_proof_mismatch"):
            self.check({**APPROVAL,"proof_sha256":a.sha256(data)},bad,pb=data)

    def test_stale_proof(self):
        bad={**PROOF,"retrieved_epoch":NOW-901}
        data=json.dumps(bad).encode()
        with self.assertRaisesRegex(a.GateError,"merge_proof_stale"):
            self.check({**APPROVAL,"proof_sha256":a.sha256(data)},bad,pb=data)

    def test_duplicate_json_key(self):
        with self.assertRaises(a.GateError):
            a.strict_json(b'{"operation":"status","operation":"start"}')


class DispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root=Path(self.temp.name)
        self.state=root/"state";self.config=root/"config"
        self.state.mkdir(mode=0o700);self.config.mkdir(mode=0o700)
        # Local unit test runs as a non-root user, so test directory trust is simulated.
        # Real file opens still verify exact owner, regular file, mode, link count and bytes.
        for target,value in (("STATE",self.state),("CONFIG",self.config),("OWNER_UID",os.getuid())):
            patcher=patch.object(a,target,value);patcher.start();self.addCleanup(patcher.stop)
        patcher=patch.object(a,"secure_dir");patcher.start();self.addCleanup(patcher.stop)
        patcher=patch.object(a.time,"time",return_value=NOW);patcher.start();self.addCleanup(patcher.stop)
        patcher=patch.object(a,"active_revision",return_value=OLD);patcher.start();self.addCleanup(patcher.stop)

    def put(self,name,data,mode=0o600):
        path=self.config/name
        path.write_bytes(data);path.chmod(mode)
        return path

    def authorize(self):
        self.put("promote.sh",SCRIPT)
        self.put("merge-proof.json",PB)
        self.put("approved.json",json.dumps(APPROVAL).encode())

    def test_payload_never_accepts_path_shell_sha_or_approval(self):
        for x in (None,[],{},{"operation":"start","script":"/tmp/x"},
                  {"operation":"start","sha":NEW},{"operation":"start","approval":APPROVAL},
                  {"operation":"prepare"},{"operation":[]},{"operation":"exec"}):
            with self.subTest(x=x):
                self.assertFalse(a.dispatch(x)["ok"])

    def test_unapproved_start_is_refused_without_worker(self):
        with patch.object(a.threading,"Thread") as thread:
            self.assertFalse(a.dispatch({"operation":"start"})["ok"])
            self.assertFalse(thread.called)
            self.assertEqual(a.dispatch({"operation":"status"}),{"ok":True,"state":"idle"})

    def test_plan_is_read_only_and_sanitized(self):
        self.authorize()
        with patch.object(a.threading,"Thread") as thread:
            p=a.dispatch({"operation":"plan"})
            self.assertTrue(p["ok"])
            self.assertEqual(p["merged_sha"],NEW)
            self.assertNotIn("script",p)
            self.assertNotIn("proof",p)
            self.assertFalse(thread.called)
            self.assertFalse(list(self.state.iterdir()))

    def test_root_private_file_modes_and_no_symlinks(self):
        f=self.put("promote.sh",SCRIPT,0o644)
        with self.assertRaisesRegex(a.GateError,"unsafe_input_mode"):
            a.read_file(f)
        f.chmod(0o600)
        self.assertEqual(a.read_file(f),SCRIPT)
        alias=self.config/"link"
        alias.symlink_to(f)
        with self.assertRaises(OSError):
            a.read_file(alias)

    def test_one_use_consumption_and_busy_block(self):
        self.authorize()
        with patch.object(a.threading,"Thread") as thread:
            r=a.dispatch({"operation":"start"})
            self.assertTrue(r["ok"])
            self.assertEqual(r["state"],"queued")
            self.assertEqual(a.current_state()["state"],"queued")
            job=self.state/("job-"+APPROVAL["approval_id"])
            self.assertEqual((job/"promote.sh").read_bytes(),SCRIPT)
            self.assertEqual((job/"merge-proof.json").read_bytes(),PB)
            self.assertFalse(a.dispatch({"operation":"start"})["ok"])
            a.save_state({"state":"passed","job_id":APPROVAL["approval_id"],"revision":NEW})
            self.assertFalse(a.dispatch({"operation":"start"})["ok"])
            self.assertEqual(thread.call_count,1)

    def test_failed_and_interrupted_journal_blocks(self):
        self.authorize()
        for state in ("failed","interrupted","running","queued"):
            a.save_state({"state":state})
            self.assertEqual(a.dispatch({"operation":"start"})["error"],
                             "release_busy_or_reconciliation_required")

    def test_missing_journal_with_claimed_job_blocks(self):
        (self.state/("job-"+"a"*32)).mkdir()
        self.assertEqual(a.dispatch({"operation":"start"})["error"],"journal_missing")

    def test_worker_invokes_fixed_args_and_checks_health(self):
        self.authorize()
        with patch.object(a.threading,"Thread"):
            r=a.dispatch({"operation":"start"})
        job=self.state/("job-"+r["job_id"])
        proc=MagicMock()
        proc.wait.return_value=0
        with patch.object(a,"active_revision",side_effect=[OLD,NEW]), \
             patch.object(a.subprocess,"Popen",return_value=proc) as popen, \
             patch.object(a,"healthy") as health:
            a.run_job(r["job_id"],APPROVAL,job/"promote.sh",job/"merge-proof.json")
            self.assertEqual(popen.call_args.args[0],
                             ["/bin/bash",str(job/"promote.sh"),"--promote",str(job/"merge-proof.json")])
            self.assertTrue(health.called)
            self.assertEqual(a.current_state()["state"],"passed")
            self.assertTrue((job/"result.json").is_file())

    def test_failed_script_not_replayed(self):
        self.authorize()
        with patch.object(a.threading,"Thread"):
            r=a.dispatch({"operation":"start"})
        job=self.state/("job-"+r["job_id"])
        proc=MagicMock()
        proc.wait.return_value=7
        with patch.object(a.subprocess,"Popen",return_value=proc),patch.object(a,"healthy") as health:
            a.run_job(r["job_id"],APPROVAL,job/"promote.sh",job/"merge-proof.json")
            self.assertFalse(health.called)
            self.assertEqual(a.current_state()["state"],"failed")
            self.assertFalse(a.dispatch({"operation":"start"})["ok"])

    def test_gateway_refuses_arbitrary_operations(self):
        with patch.object(gateway.socket,"socket") as sock:
            self.assertFalse(gateway.call("prepare")["ok"])
            self.assertFalse(sock.called)


if __name__ == "__main__":
    unittest.main()
