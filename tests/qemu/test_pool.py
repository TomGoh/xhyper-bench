"""使用隔离的本地调度文件验证作业提交、结果归属、延期清理和故障重放。"""
import json
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from xhyper_bench.files import digest, encoded, publish, read_json
from xhyper_bench.qemu.pool import PoolRunner


class PoolTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name).resolve()
        self.runner = PoolRunner({"workspace": str(self.path)})
        self.output = self.path / "out"
        self.output.mkdir()
        self.worker = "worker-" + "0" * 24
        self.slot = {"target_id": self.worker, "timeout_s": 1, "stage_timeouts": {"queue_s": 1},
                     "artifact": {"sha256": "b" * 64, "components": {"image": "c" * 64}}}
        self.operation = dict(operation_id=str(uuid4()), payload_sha256="a" * 64, slot=self.slot)
        self.request = dict(self.operation, bundle="/bundle", executable="/opt/bin/qemu-system-aarch64",
                            worker_id=self.worker, runner="pool")
        self.job = "bench-" + self.operation["operation_id"]
        self.local = self.runner.state / "jobs" / self.job / ("a1-" + self.worker)
        self.work = self.local / ".xhyper-bench-jobs" / self.job / "worker"
        self.work.mkdir(parents=True)
        self.attempt = dict(host=self.worker, n=1, local=str(self.local), state="finished", outcome="PASS", rc=0)
        self.status = dict(state="done", outcome="PASS", attempts=[self.attempt], cancel=False)
        hashes = {}
        for name in ("console.log", "events.jsonl", "stdout.txt", "environment.json", "launch.json"):
            content = name.encode() * 12000
            (self.work / name).write_bytes(content)
            hashes[name] = digest(content)
        self.result = dict(operation_id=self.operation["operation_id"], payload_sha256="a" * 64,
                           actual_artifact_sha256="b" * 64, actual_artifact_components={"image": "c" * 64},
                           actual_target_id=self.worker, cleanup_state="verified", completed=True,
                           job_id=self.job, dispatch_no=1, evidence_sha256=hashes)
        self.record = self.work / "result.json"
        publish(self.record, encoded(self.result))
        self.checkpoint = {}
        self.calls = []

    def fake_qp(self, *args, **kwargs):
        self.calls.append(args[0])
        if args[0] == "submit":
            self.assertIn("pool", self.checkpoint)
            spec = self.spec = read_json(args[1])
            self.assertIs(spec["alone"], True)
            self.assertEqual(spec["max_attempts"], 1)
            self.assertEqual(spec["hosts"], [self.worker])
            self.assertEqual(read_json(self.path / spec["inputs"][0]["path"]), self.request)
            self.assertIn(digest(encoded(self.request)), spec["run"])
            self.assertIn("/claim", spec["run"])
            self.spec["submitted_at"] = time.time()
            return self.job
        self.assertEqual(args[1], self.job)
        if args[0] == "cancel":
            self.status["cancel"] = True
            return ""
        self.assertEqual(args, ("result", self.job, "--json"))
        return json.dumps(dict(spec=self.spec, state=self.status))

    def run_job(self):
        with patch.object(self.runner, "_command", self.fake_qp):
            return self.runner.run(self.request, self.output, self.checkpoint.update)

    def cleanup(self):
        with patch.object(self.runner, "_command", self.fake_qp):
            return self.runner.cleanup(self.operation, self.checkpoint, self.output)

    def test_config_and_capacity(self):
        self.assertFalse(self.runner.available(self.slot))
        publish(self.runner.qp.with_name("config.json"), encoded({"hosts": [dict(name=self.worker, cgroup=True)]}))
        host = dict(ok=True, health="ok", quarantined=False, granted=[1], used=[], drain=None,
                    qemu=0, last_ok_age=0)
        screen = dict(hosts={self.worker: host}, at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
        with patch.object(self.runner, "_command", side_effect=lambda *_: json.dumps(screen)):
            self.assertTrue(self.runner.available(self.slot))
            host["used"] = [1]
            self.assertFalse(self.runner.available(self.slot))
            host["used"] = []
            screen["at"] = "2020-01-01T00:00:00+0000"
            self.assertFalse(self.runner.available(self.slot))

    def test_submit_copy_and_recover(self):
        self.assertEqual(self.cleanup(), "not_needed")
        self.assertEqual(self.result, self.run_job())
        self.assertEqual("verified", self.cleanup())
        for name in self.result["evidence_sha256"]:
            self.assertEqual((self.work / name).read_bytes(), (self.output / name).read_bytes())
        self.assertEqual(self.calls, ["submit", "result", "result"])

    def test_foreign_proof_or_wrong_dispatch_holds(self):
        self.run_job()
        for field, wrong in (("job_id", "foreign"), ("dispatch_no", True), ("payload_sha256", "bad"),
                             ("operation_id", "foreign"), ("actual_target_id", "x"), ("cleanup_state", "partial"),
                             ("actual_artifact_components", {}), ("actual_artifact_sha256", "d" * 64)):
            with self.subTest(field=field):
                publish(self.record, encoded({**self.result, field: wrong}), replace=True)
                self.assertEqual(self.cleanup(), "held_unknown")
        publish(self.record, encoded(self.result), replace=True)
        self.status["outcome"] = "HOST-LOST"
        self.assertEqual(self.cleanup(), "held_unknown")
        self.status["outcome"] = "PASS"
        self.attempt["local"] = str(self.path)
        self.assertEqual(self.cleanup(), "held_unknown")
        self.attempt["local"] = str(self.local)
        self.status["attempts"].append(self.attempt)
        self.assertEqual(self.cleanup(), "held_unknown")

    def test_cancel_only_owned_and_confirm_actual_release(self):
        self.run_job()
        self.status.update(state="queued", attempts=[], outcome=None)
        self.spec["setup"] = "unexpected"
        self.assertEqual(self.cleanup(), "held_unknown")
        self.assertNotIn("cancel", self.calls)
        self.spec["setup"] = ""
        self.assertEqual(self.cleanup(), "held_unknown")
        self.assertEqual(self.cleanup(), "held_unknown")
        self.assertEqual(self.calls.count("cancel"), 1)
        self.status.update(state="done", outcome="CANCELLED")
        self.assertEqual(self.cleanup(), "verified")
        self.assertEqual(self.calls.count("submit"), 1)

    def test_missing_files_and_links(self):
        path = self.work / "console.log"
        path.write_bytes(b"truncated")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.run_job()
        path.unlink()
        path.symlink_to(self.work / "stdout.txt")
        self.assertEqual(self.cleanup(), "held_unknown")
        self.assertFalse((self.output / "console.log").exists())

    def test_lost_ack_reconnects_without_resubmission(self):
        def lost(*args, **kwargs):
            self.fake_qp(*args, **kwargs)
            raise subprocess.TimeoutExpired("qp", 5)

        with patch.object(self.runner, "_command", lost), self.assertRaises(subprocess.TimeoutExpired):
            self.runner.run(self.request, self.output, self.checkpoint.update)
        self.assertEqual(self.cleanup(), "verified")
        self.assertEqual(self.calls, ["submit", "result"])
        self.assertEqual(read_json(self.output / "result.json"), self.result)

    def test_expired_queue_and_inconclusive_stop(self):
        self.status.update(state="queued", attempts=[], outcome=None)
        with patch("xhyper_bench.qemu.pool.time.monotonic", side_effect=[0, 0, 1, 1]), self.assertRaises(TimeoutError):
            self.run_job()
        self.assertEqual(self.cleanup(), "held_unknown")

    def test_replayed_evidence_and_changed_pool(self):
        self.run_job()
        (self.output / "result.json").unlink()
        self.assertEqual(self.cleanup(), "verified")
        original = self.runner
        self.runner = PoolRunner({"workspace": str(self.path / "different-workspace")})
        self.assertEqual(self.cleanup(), "held_unknown")
        self.runner = original
        self.operation["payload_sha256"] = "c" * 64
        self.assertEqual(self.cleanup(), "held_unknown")

    def test_wrapper_failure_blocks_worker_success(self):
        self.attempt.update(rc=125, outcome="FAIL")
        self.status["outcome"] = "FAIL"
        with self.assertRaisesRegex(ValueError, "did not confirm"):
            self.run_job()
        self.assertEqual(self.cleanup(), "verified")
