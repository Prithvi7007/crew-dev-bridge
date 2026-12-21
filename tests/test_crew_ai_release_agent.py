"""Offline and synthetic only; no real systemctl, GitHub, profile or host effects."""
import contextlib
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import sqlite3
import subprocess
import sys
import zipfile
import time
import unittest
from unittest.mock import patch, MagicMock
from host import crew_ai_release_agent as a

REV = "a" * 40
OLD = "b" * 40
TREE = "c" * 40
BLOB = "d" * 40
CONFIG = {"revision": REV, "version": "0.18.6", "ci_run_id": 42,
          "validated_tree": TREE, "maintenance_until_epoch": int(time.time()) + 1000}


def responses():
    return {
        "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"sha": REV}},
        "/actions/runs/42": {"id": 42, "head_sha": REV, "head_branch": "main",
          "event": "push", "path": ".github/workflows/checks.yml",
          "repository": {"full_name": a.REPO}, "head_repository": {"full_name": a.REPO},
          "status": "completed", "conclusion": "success", "run_attempt": 1},
        "/actions/runs/42/attempts/1/jobs?per_page=100": {"total_count": 3,
          "jobs": [{"name": n, "head_sha": REV, "status": "completed",
                    "conclusion": "success"} for n in a.REQUIRED_JOBS]},
        "/git/commits/" + REV: {"sha": REV, "tree": {"sha": TREE}},
        "/git/trees/" + TREE + "?recursive=1": {"sha": TREE, "truncated": False,
          "tree": [{"path": n, "type": "blob", "mode": "100644", "size": 1, "sha": BLOB}
                   for n in ("VERSION", "deploy/run_profile.py")]},
    }


class CIGateTests(unittest.TestCase):
    def test_exact_gate_passes(self):
        self.assertEqual(a.verified_tree(CONFIG, responses().__getitem__),
                         {"VERSION": (BLOB, 1), "deploy/run_profile.py": (BLOB, 1)})

    def reject(self, key, mutate, reason):
        r = responses()
        mutate(r[key])
        with self.assertRaisesRegex(a.ReleaseError, reason):
            a.verified_tree(CONFIG, r.__getitem__)

    def test_main_changed(self):
        self.reject("/git/ref/heads/main", lambda v: v["object"].update(sha=OLD),
                    "approved_revision_not_main")

    def test_incomplete_ci(self):
        self.reject("/actions/runs/42", lambda v: v.update(status="in_progress"),
                    "post_merge_ci_not_green")

    def test_pr_ci_is_not_push(self):
        self.reject("/actions/runs/42", lambda v: v.update(event="pull_request"),
                    "post_merge_ci_not_green")

    def test_wrong_workflow_not_accepted(self):
        self.reject("/actions/runs/42", lambda v: v.update(path="other.yml"),
                    "post_merge_ci_not_green")

    def test_wrong_repository(self):
        self.reject("/actions/runs/42", lambda v: v["head_repository"].update(full_name="x/y"),
                    "post_merge_ci_not_green")

    def test_failed_required_job(self):
        self.reject("/actions/runs/42/attempts/1/jobs?per_page=100",
                    lambda v: v["jobs"][0].update(conclusion="failure"),
                    "required_ci_jobs_not_green")

    def test_missing_job(self):
        self.reject("/actions/runs/42/attempts/1/jobs?per_page=100",
                    lambda v: v["jobs"].pop(), "required_ci_jobs_not_green")

    def test_wrong_validated_tree(self):
        self.reject("/git/commits/" + REV, lambda v: v["tree"].update(sha=OLD),
                    "live_validated_tree_mismatch")

    def test_truncated_git_tree(self):
        self.reject("/git/trees/" + TREE + "?recursive=1",
                    lambda v: v.update(truncated=True), "github_tree_incomplete")

    def test_git_symlink_rejected(self):
        self.reject("/git/trees/" + TREE + "?recursive=1",
                    lambda v: v["tree"][0].update(mode="120000"),
                    "unsupported_git_tree_entry")

    def test_paths_fail_closed(self):
        for bad in ("../secret", "/tmp/file", "a/../b", "a//b", ".venv/file",
                    "release.json", "a\\b", "foo\x00bar"):
            with self.subTest(bad=bad), self.assertRaises(a.ReleaseError):
                a.safe_relative(bad)

    def test_maintenance_window_required_and_bounded(self):
        for invalid in (None, int(time.time())-1, int(time.time())+7200, True):
            with self.subTest(invalid=invalid), self.assertRaises(a.ReleaseError):
                a.maintenance_ok(dict(CONFIG, maintenance_until_epoch=invalid))


class InventoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        app = Path(self.temp.name) / "app"
        releases = app / "releases"
        self.candidate = releases / REV
        self.candidate.mkdir(parents=True)
        (self.candidate / ".venv").mkdir()
        raw = b"0.18.6\n"
        (self.candidate / "VERSION").write_bytes(raw)
        self.blobs = {"VERSION": (hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest(), len(raw))}
        self.manifest = {"app": "CREW AI", "revision": REV, "version": "0.18.6",
                         "files": {"VERSION": hashlib.sha256(raw).hexdigest()}}
        (self.candidate / "release.json").write_text(json.dumps(self.manifest))
        self.patches = contextlib.ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.multiple(a, APP=app, RELEASES=releases))
        # Local synthetic tests run as a non-root uid. Keep real type, link and
        # mode checks; only substitute the synthetic owner validator.
        def file_check(path, private=False):
            s = path.lstat()
            import stat
            a.need(stat.S_ISREG(s.st_mode) and s.st_nlink == 1, "unsafe_root_file")
            return s
        def dir_check(path, private=False):
            import stat
            a.need(stat.S_ISDIR(path.lstat().st_mode), "unsafe_root_directory")
        self.patches.enter_context(patch.object(a, "root_file", side_effect=file_check))
        self.patches.enter_context(patch.object(a, "root_dir", side_effect=dir_check))
        self.patches.enter_context(patch.object(a, "verify_venv"))

    def test_exact_inventory(self):
        self.assertEqual(a.verify_release(CONFIG, self.blobs), self.candidate)

    def test_modified_same_size_source(self):
        (self.candidate / "VERSION").write_bytes(b"0.18.7\n")
        with self.assertRaisesRegex(a.ReleaseError, "source_digest_mismatch"):
            a.verify_release(CONFIG, self.blobs)

    def test_extra_source_file(self):
        (self.candidate / "extra.py").write_text("extra")
        with self.assertRaisesRegex(a.ReleaseError, "unexpected_source_file"):
            a.verify_release(CONFIG, self.blobs)

    def test_manifest_wrong_sha(self):
        self.manifest["revision"] = OLD
        (self.candidate / "release.json").write_text(json.dumps(self.manifest))
        with self.assertRaisesRegex(a.ReleaseError, "release_manifest_mismatch"):
            a.verify_release(CONFIG, self.blobs)

    def test_source_symlink(self):
        p = self.candidate / "VERSION"
        p.unlink()
        p.symlink_to("/etc/passwd")
        with self.assertRaisesRegex(a.ReleaseError, "unsafe_root_file"):
            a.verify_release(CONFIG, self.blobs)

    def test_source_missing(self):
        (self.candidate / "VERSION").unlink()
        with self.assertRaisesRegex(a.ReleaseError, "release_source_incomplete"):
            a.verify_release(CONFIG, self.blobs)


class StageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        releases = root / "releases"
        state = root / "state"
        self.inbox = state / "inbox"
        releases.mkdir()
        self.inbox.mkdir(parents=True)
        self.target = releases / REV
        self.archive = self.inbox / ("crew-ai-0.18.6-" + REV[:12] + ".zip")
        self.raw = b"0.18.6\n"
        self.blobs = {"VERSION": (hashlib.sha1(b"blob " + str(len(self.raw)).encode()
                      + b"\0" + self.raw).hexdigest(), len(self.raw))}
        self.manifest = {"app":"CREW AI", "revision":REV, "version":"0.18.6",
                         "files":{"VERSION":hashlib.sha256(self.raw).hexdigest()}}
        self.patches = contextlib.ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.multiple(a, RELEASES=releases, STATE=state))
        self.patches.enter_context(patch.object(a, "root_dir"))
        self.patches.enter_context(patch.object(a, "root_file", side_effect=lambda p, **kw:p.lstat()))

    def make_zip(self, extra=None, source=None, symbolic=False):
        with zipfile.ZipFile(self.archive, "w") as z:
            info = zipfile.ZipInfo("VERSION")
            if symbolic:
                info.external_attr = 0o120777 << 16
            z.writestr(info, self.raw if source is None else source)
            z.writestr("release.json", json.dumps(self.manifest))
            if extra:
                z.writestr(extra, "unexpected")
        self.archive.with_suffix(".zip.sha256").write_text(
            a.file_sha256(self.archive) + "  " + self.archive.name + "\n")

    def test_stage_verified_source_only(self):
        self.make_zip()
        self.assertEqual(a.stage_package(CONFIG, self.blobs), self.target)
        self.assertEqual((self.target/"VERSION").read_bytes(), self.raw)
        self.assertFalse((self.target/".venv").exists())

    def test_stage_never_overwrites(self):
        self.make_zip()
        self.target.mkdir()
        with self.assertRaisesRegex(a.ReleaseError, "release_already_staged"):
            a.stage_package(CONFIG, self.blobs)

    def test_stage_rejects_traversal_extra(self):
        self.make_zip(extra="../outside")
        with self.assertRaisesRegex(a.ReleaseError, "package_inventory_mismatch"):
            a.stage_package(CONFIG, self.blobs)
        self.assertFalse(self.target.exists())
        self.assertFalse((self.target.parent/"outside").exists())

    def test_stage_rejects_symlink(self):
        self.make_zip(symbolic=True)
        with self.assertRaisesRegex(a.ReleaseError, "unsupported_package_entry"):
            a.stage_package(CONFIG, self.blobs)
        self.assertFalse(self.target.exists())

    def test_stage_rejects_checksum_mismatch(self):
        self.make_zip()
        self.archive.with_suffix(".zip.sha256").write_text("0"*64+"  "+self.archive.name)
        with self.assertRaisesRegex(a.ReleaseError, "package_checksum_mismatch"):
            a.stage_package(CONFIG, self.blobs)

    def test_stage_rejects_changed_bytes_even_with_new_package_checksum(self):
        self.make_zip(source=b"0.18.7\n")
        with self.assertRaisesRegex(a.ReleaseError, "source_digest_mismatch"):
            a.stage_package(CONFIG, self.blobs)
        self.assertFalse(self.target.exists())


class SQLiteBackupTests(unittest.TestCase):
    def test_real_sqlite_backup_retains_rows_and_integrity(self):
        with tempfile.TemporaryDirectory() as t:
            src = Path(t)/"original.db"
            dst = Path(t)/"snapshot.db"
            with sqlite3.connect(src) as c:
                c.execute("CREATE TABLE sample (value TEXT)")
                c.execute("INSERT INTO sample VALUES ('synthetic')")
            with dst.open("wb") as stream:
                subprocess.run([sys.executable,"-I","-c",a.SQLITE_COPY,str(src)],
                               check=True, stdout=stream, timeout=10)
            with sqlite3.connect(dst) as c:
                self.assertEqual(c.execute("SELECT value FROM sample").fetchall(),[("synthetic",)])
                self.assertEqual(c.execute("PRAGMA quick_check").fetchall(),[("ok",)])


class ActivationTests(unittest.TestCase):
    def run_case(self, backup_failure=False, new_health_failure=False,
                 rollback_failure=False, interrupted=False):
        with tempfile.TemporaryDirectory() as t, contextlib.ExitStack() as stack:
            state = Path(t) / "state"
            backups = Path(t) / "backups"
            state.mkdir()
            backups.mkdir()
            candidate, previous = Path(t)/REV, Path(t)/OLD
            current = [previous]
            stack.enter_context(patch.multiple(a, STATE=state, BACKUPS=backups))
            stack.enter_context(patch.object(a, "plan", return_value=(candidate, previous, {})))
            stack.enter_context(patch.object(a, "verify_backup_space"))
            stack.enter_context(patch.object(a, "model_lock", side_effect=contextlib.nullcontext))
            stack.enter_context(patch.object(a, "probe"))
            stack.enter_context(patch.object(a, "assert_durable_idle"))
            stack.enter_context(patch.object(a, "old_release", side_effect=lambda: current[0]))
            stack.enter_context(patch.object(a, "verified_tree"))
            stack.enter_context(patch.object(a, "verify_release"))
            phase = stack.enter_context(patch.object(a, "phase"))
            sysctl = stack.enter_context(patch.object(a, "systemctl", return_value=b"inactive\n"))
            backup = stack.enter_context(patch.object(a, "backup_profiles",
                side_effect=a.ReleaseError("backup_failed") if backup_failure else None))
            switch = stack.enter_context(patch.object(a, "switch",
                side_effect=lambda target: current.__setitem__(0, target)))
            def health(rev, *args):
                if (rev == REV and new_health_failure) or (rev == OLD and rollback_failure):
                    raise a.ReleaseError("profile_health_gate_failed")
            stack.enter_context(patch.object(a, "wait_probe", side_effect=health))
            if interrupted:
                (state / "status.json").write_text("{}")
                stack.enter_context(patch.object(a, "read_json", return_value={"phase":"switching"}))
            fail = backup_failure or new_health_failure or interrupted
            if fail:
                with self.assertRaises(a.ReleaseError):
                    a.activate(CONFIG)
            else:
                a.activate(CONFIG)
            return ([x.args[1] for x in phase.call_args_list],
                    [x.args[0].name for x in switch.call_args_list],
                    [x.args for x in sysctl.call_args_list], backup.called)

    def test_success_switch_after_backup(self):
        phases, switches, calls, backup = self.run_case()
        self.assertEqual(switches, [REV])
        self.assertTrue(backup)
        self.assertLess(phases.index("backing_up"), phases.index("switching"))
        self.assertEqual(phases[-1], "passed")
        self.assertEqual(calls[0], ("stop", *a.UNITS))

    def test_backup_failure_never_switches(self):
        phases, switches, calls, backup = self.run_case(backup_failure=True)
        self.assertEqual(switches, [])
        self.assertTrue(backup)
        self.assertEqual(phases[-1], "rolled_back")
        self.assertEqual(calls[-1], ("start", *a.UNITS))

    def test_new_health_failure_rolls_back_code(self):
        phases, switches, _, _ = self.run_case(new_health_failure=True)
        self.assertEqual(switches, [REV, OLD])
        self.assertEqual(phases[-1], "rolled_back")

    def test_rollback_failure_is_not_success(self):
        phases, switches, _, _ = self.run_case(new_health_failure=True, rollback_failure=True)
        self.assertEqual(switches, [REV, OLD])
        self.assertEqual(phases[-1], "manual_recovery_required")

    def test_interrupted_record_blocks_new_release(self):
        phases, switches, calls, backup = self.run_case(interrupted=True)
        self.assertEqual((phases, switches, calls, backup), ([], [], [], False))


if __name__ == "__main__":
    unittest.main()
