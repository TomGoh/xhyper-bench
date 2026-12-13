"""本地工作进程的启动、终止和设备写前登记均使用隔离的临时目录。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_engine import Engine, Scripted, plan
from xhyper_bench.local import LocalAdapter, supervisor


class LocalRecoveryTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.state = self.root / "state"
        self.plugin = self.root / "plugin.py"
        self.device = self.root / "device"
        self.device.write_text("private-before")
        self.called = self.root / "called"
        self.plugin.write_text(f"""
import os
from pathlib import Path
device = Path({str(self.device)!r})
called = Path({str(self.called)!r})

def probe(slot):
    return dict(actual_target_id=slot["target_id"], artifact_sha256="a" * 64,
                facts={{"unpublished": device.read_text()}}, other=device.read_text())

def exercise(op):
    called.touch()
    return dict(completed=True, metrics=[])
""")
        self.engine = Engine(self.state)
        self.plan = self._plan()

    def _plan(self):
        p = plan()
        p["slots"][0].update(artifact={"sha256": "a" * 64})
        return p

    def extend(self, code):
        with self.plugin.open("a") as module:
            module.write(code)

    def adapters(self):
        return {"test": LocalAdapter(self.state, self.plugin)}

    def run_plan(self):
        return self.engine.run(self.plan, self.adapters())

    def resume(self):
        return self.engine.resume(self.plan["plan_id"], self.adapters())

    def crash_prepare(self):
        child = os.fork()
        if child == 0:
            try:
                self.run_plan()
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 37)
        self.assertEqual(self.device.read_text(), "private-after")

    def assert_held(self, snapshot):
        self.assertEqual(snapshot["attempts"][0]["cleanup_state"], "held_unknown")
        self.assertEqual(snapshot["state"], "draining")
        self.assertEqual(self.engine.run(self._plan(), {"test": Scripted(None)})["attempts"], [])

    def test_unregistered_write_cannot_be_confirmed_by_empty_proof(self):
        self.extend("""
def prepare(slot, *, checkpoint):
    device.write_text("private-after")
    os._exit(37)

def restore(slot, applied):
    for item in applied.values():
        device.write_text(item["previous"])
    return dict(cleanup_state="verified", checks=[])
""")
        self.crash_prepare()
        self.assert_held(self.resume())
        self.assertEqual(self.device.read_text(), "private-after")

    def test_crashed_write_uses_first_private_value_and_verified_readback(self):
        self.extend("""
def prepare(slot, *, checkpoint):
    for desired in ("first", "private-after"):
        entry = dict(previous=device.read_text(), applied=desired)
        checkpoint({"applied": {"device": entry}})
        entry["previous"] = "mutated"
        device.write_text(desired)
    os._exit(37)

def restore(slot, applied):
    entry = applied["device"]
    if device.read_text() == entry["applied"]:
        device.write_text(entry["previous"])
    ok = device.read_text() == entry["previous"]
    return dict(cleanup_state="verified",
                checks=[dict(key="restore.device", status="verified", value=ok)])
""")
        self.crash_prepare()
        s = self.resume()
        self.assertEqual(self.device.read_text(), "private-before")
        self.assertEqual(s["state"], "closed")
        self.assertEqual(s["attempts"][0]["observation_end"], "interrupted")
        self.assertEqual(s["attempts"][0]["cleanup_state"], "verified")
        self.assertNotIn("private-", json.dumps(s))
        journal = next(self.state.rglob("private_preset.json"))
        self.assertEqual(journal.stat().st_mode & 0o777, 0o600)

    def test_recovery_checks_target_and_private_record_before_restore(self):
        swapped = self.root / "swapped"
        self.extend(f"""
original_probe = probe
def probe(slot):
    observed = original_probe(slot)
    if Path({str(swapped)!r}).exists():
        observed["actual_target_id"] = "other"
    return observed

def prepare(slot, *, checkpoint):
    checkpoint({{"applied": {{"device": {{"previous": device.read_text(), "applied": "private-after"}}}}}})
    device.write_text("private-after")
    os._exit(37)

def restore(slot, applied):
    called.touch()
    device.write_text(applied["device"]["previous"])
    return dict(cleanup_state="verified", checks=[dict(key="restore.device", status="verified", value=True)])
""")
        self.crash_prepare()
        swapped.touch()
        self.assert_held(self.resume())
        self.assertFalse(self.called.exists())
        swapped.unlink()
        private = next(self.state.rglob("private_preset.json"))
        original = private.read_bytes()
        private.write_text("{}")
        self.assert_held(self.resume())
        self.assertFalse(self.called.exists())
        private.write_bytes(original)
        self.assertEqual(self.resume()["state"], "closed")
        self.assertEqual(self.device.read_text(), "private-before")

    def test_checkpoint_requires_all_readbacks(self):
        self.extend("""
def prepare(slot, *, checkpoint):
    checkpoint({"applied": {k: {"previous": 0, "applied": 1} for k in ["a", "b"]}})

def restore(slot, applied):
    return dict(cleanup_state="verified",
                checks=[dict(key="restore.a", status="verified", value=True)])
""")
        self.assert_held(self.run_plan())

    def test_empty_restore_and_not_needed_cannot_confirm_written_device(self):
        for i, response in enumerate(({}, None, {"cleanup_state": "not_needed"})):
            with self.subTest(response=response):
                self.state = self.root / f"state-{i}"
                self.engine = Engine(self.state)
                self.plan = self._plan()
                self.extend(f"""
def prepare(slot, *, checkpoint):
    checkpoint(dict(applied=dict(device=dict(previous=device.read_text(), applied="private-after"))))
    device.write_text("private-after")

def restore(slot, applied):
    return {response!r}
""")
                snapshot = self.run_plan()
                self.assert_held(snapshot)
                self.assertNotIn("private-", json.dumps(snapshot))
                self.assertNotIn("private-", next(self.state.rglob("preflight.json")).read_text())

    def test_denied_initial_identity_prevents_workload(self):
        with patch.object(supervisor, "proc_identity", side_effect=supervisor.ProcUnobservableError()):
            s = self.run_plan()
        self.assertFalse(self.called.exists())
        self.assertEqual(s["attempts"][0]["start_state"], "not_started")
        self.assertEqual(s["attempts"][0]["reason_code"], "worker_identity_unavailable")

    def test_stops_descendant_in_separate_process_group(self):
        self.extend("""
def exercise(op):
    import subprocess, sys
    code = "import time;time.sleep(5)"
    child = subprocess.Popen([sys.executable, "-c", code], preexec_fn=os.setpgrp)
    called.write_text(str(child.pid))
    return dict(completed=True, metrics=[])
""")
        s = self.run_plan()
        self.assertEqual(s["attempts"][0]["cleanup_state"], "verified")
        self.assertIsNone(supervisor.proc_start_ticks(int(self.called.read_text())))

    def test_untrusted_worker_record_does_not_authorize_release(self):
        (self.root / "receipt.json").write_text('{"completed": true}')
        for meta in ({"pid": 0}, {"pid": 99999999, "start_ticks": None},
                     {"pid": 99999999, "pgid": 99999998, "start_ticks": 0}):
            with self.subTest(meta=meta), patch("os.killpg") as killpg:
                (self.root / "worker.json").write_text(json.dumps(meta))
                self.assertEqual(supervisor.kill_recorded_worker(self.root), "held_unknown")
                killpg.assert_not_called()

    def test_bounded_stop_budget_is_enforced_and_rechecked_on_resume(self):
        self.plan["slots"][0]["stage_timeouts"] = {"stop_s": 1}
        real_wait = subprocess.Popen.wait

        def exhausted(child, timeout=None):
            real_wait(child, timeout=2)
            self.assertIsNotNone(timeout)
            self.assertLessEqual(timeout, 1)
            raise subprocess.TimeoutExpired("test", timeout)

        with patch.object(subprocess.Popen, "wait", exhausted):
            s = self.run_plan()
        self.assert_held(s)
        self.assertEqual(self.resume()["state"], "closed")

    def test_worker_environment_requires_explicit_inheritance(self):
        self.extend("""
def exercise(op):
    called.write_text(os.getenv("BENCH_DATA", "") + "/" + os.getenv("BENCH_PRIVATE", ""))
    return dict(completed=True, metrics=[])
""")
        with patch.dict(os.environ, {"BENCH_PRIVATE": "private", "BENCH_DATA": "public"}):
            s = self.run_plan()
            self.assertTrue(s["attempts"][0]["completed"])
            self.assertEqual(self.called.read_text(), "/")
            adapter = LocalAdapter(self.state, self.plugin, worker_env_keys=["BENCH_DATA"])
            s = self.engine.run(self._plan(), {"test": adapter})
            self.assertTrue(s["attempts"][0]["completed"])
            self.assertEqual(self.called.read_text(), "public/")

    def test_local_worker_cannot_report_different_slot(self):
        self.extend("""
def exercise(op):
    return dict(completed=True, metrics=[], slot_id="different")
""")
        self.assert_held(self.run_plan())
        self.assertEqual(self.resume()["state"], "closed")

    def test_prepare_requires_explicit_keyword_only_checkpoint(self):
        for signature in ("slot", "slot, **kwargs", "slot, checkpoint", "slot, *, checkpoint=None"):
            with self.subTest(signature=signature):
                self.extend(f"""
def prepare({signature}):
    device.write_text("must not run")
""")
                with self.assertRaisesRegex(ValueError, "checkpoint"):
                    self.adapters()["test"].probe(self.plan["slots"][0])
                self.assertEqual(self.device.read_text(), "private-before")

    def test_prepare_return_cannot_replace_write_ahead_registration(self):
        self.extend("""
def prepare(slot, *, checkpoint):
    return dict(device=dict(previous="private-before", applied="private-after"))
""")
        s = self.run_plan()
        self.assert_held(s)
        self.assertEqual(s["attempts"][0]["reason_code"], "apply_preset_error")
        self.assertFalse(self.called.exists())
        self.assertFalse(list(self.state.rglob("private_preset.json")))
        self.assertNotIn("private-", json.dumps(s))

    def test_prepare_return_cannot_change_registered_restore_values(self):
        self.extend("""
def prepare(slot, *, checkpoint):
    checkpoint(dict(applied=dict(device=dict(previous=device.read_text(), applied="private-after"))))
    device.write_text("private-after")
    return dict(device=dict(previous="wrong", applied="wrong"))

def restore(slot, applied):
    info = applied["device"]
    if device.read_text() == info["applied"]:
        device.write_text(info["previous"])
    return dict(cleanup_state="verified",
                checks=[dict(key="restore.device", status="verified", value=device.read_text() == info["previous"])])
""")
        s = self.run_plan()
        self.assertEqual(s["attempts"][0]["reason_code"], "apply_preset_error")
        self.assertEqual(s["attempts"][0]["cleanup_state"], "verified")
        self.assertEqual(self.device.read_text(), "private-before")
        self.assertFalse(self.called.exists())

    def test_shared_worker_blocks_other_target_before_preset(self):
        from uuid import uuid4
        from xhyper_bench import isolation

        self.plan["slots"][0]["resources"] = ["worker:local"]
        op = str(uuid4())
        with patch.object(isolation, "_directory", return_value=self.root / "shared-locks"):
            claim = {"mode": "exclusive", "cpus": [0]}
            self.assertTrue(isolation.acquire(op, claim, "other"))
            self.assertFalse(self.run_plan()["attempts"])
            self.assertFalse(self.called.exists())
            isolation.release(op, "other")
            with patch.object(isolation, "other_emulators", return_value=False):
                self.assertEqual(self.resume()["state"], "closed")
            self.assertTrue(isolation.available(claim))
