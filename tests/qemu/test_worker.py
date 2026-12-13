"""黑盒协议测试。假串口只在独立 Python 子进程中模拟，不调用真实模拟器。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from xhyper_bench.qemu.console import ProtocolError
from xhyper_bench.qemu.lifecycle import _load_result, exercise
from xhyper_bench.qemu.worker import run

_BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
_GUEST = "70844240-c280-4148-be26-ea010a750198"
_GUEST2 = "cb01f5ea-e5e9-45ec-a44b-4f2008f2dba4"
_SERIAL = r"""
import os, subprocess, sys
mode = sys.argv[1]
def emit(text):
    sys.stdout.write(text.replace("\n", "\r\n"))
    sys.stdout.flush()
emit("Please press Enter to activate this console.")
assert sys.stdin.readline() == "\n"
emit("/ # ")
command = sys.stdin.readline()
emit(command)
if mode == "echo":
    sys.exit(0)
response = subprocess.check_output(["/bin/sh", "-c", command], text=True)
if mode == "wrong":
    emit(response.replace("XHB ", "XHB 1"))
    sys.exit(0)
emit(response)
buffer = ""
for line in sys.stdin:
    emit("/ # " + line)
    buffer += line
    if "XHB BEGIN" not in line:
        continue
    if mode == "drop":
        buffer = buffer.replace("bad-chunk", "bad-chun")
    if mode == "replay":
        buffer = buffer.replace('"$xbhash"\n', '"%s"\n' % ("a" * 64))
    buffer = buffer.replace('LC_ALL=C /bin/sh -c "$xbcmd"', 'LC_ALL=C /bin/sh -c "pidof() { return 1; }; $xbcmd"')
    response = subprocess.check_output(["/bin/sh", "-c", buffer], text=True)
    if mode == "timeout":
        import time
        time.sleep(30)
    if mode == "corrupt":
        response = response.replace("XHB END", "damage\nXHB END")
    emit("[31.2] kernel notice\n")
    emit(response)
    buffer = ""
"""


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.request = {
            "operation_id": "job1", "payload_sha256": "b" * 64, "worker_id": "fixture",
            "actual_artifact_sha256": "a" * 64, "actual_artifact_components": {},
            "slot": {"case_id": "host.boot", "timeout_s": 3, "stage_timeouts": {"boot_s": 3}},
            "argv": [sys.executable, "-B", "-c", _SERIAL, "ok"],
        }

    def test_host_response_and_stopped(self):
        result = run(self.request, self.root)
        self.assertTrue(result["completed"], result)
        self.assertEqual(result["cleanup_state"], "verified")
        self.assertEqual(result["host_boot_id"], _BOOT)
        self.assertGreater(result["values"]["host.boot.exec_to_response_ns"], 0)
        self.assertEqual(json.loads((self.root / "result.json").read_text()), result)
        events = [json.loads(x) for x in (self.root / "events.jsonl").read_text().splitlines()]
        self.assertIn("placement_before", [e["kind"] for e in events])
        self.assertEqual(events[-1]["kind"], "emulator_stop")
        with self.assertRaises(FileExistsError):
            run(self.request, self.root)

    def test_resources(self):
        self.request["slot"]["case_id"] = "host.resources"
        result = run(self.request, self.root)
        self.assertTrue(result["completed"], result)
        self.assertGreater(result["values"]["host.memory.total_bytes"], 0)

    def test_reject_echo_stale_frame_and_missing_status(self):
        for mode in ("echo", "wrong", "timeout"):
            with self.subTest(mode=mode):
                self.request["argv"][-1] = mode
                self.request["slot"]["timeout_s"] = .2
                result = run(self.request, self.root / mode)
                self.assertFalse(result["completed"])
                self.assertEqual(result["values"], {})
                self.assertEqual(result["cleanup_state"], "verified")
                self.assertEqual(result["reason_code"], "timeout" if mode == "timeout" else "console_closed")

    def test_reassembled_command_and_response_must_match(self):
        marker = self.root / "called"
        self.request["slot"]["case_id"] = "host.cpu.fixed"
        self.request["command"] = f'echo bad-chunk > {marker}'
        for mode in ("drop", "replay"):
            self.request["argv"][-1] = mode
            result = run(self.request, self.root / mode)
            self.assertFalse(result["completed"])
            self.assertEqual(result["reason_code"], "command_digest_mismatch")
            self.assertFalse(marker.exists())

    def test_corrupt_response_is_rejected(self):
        self.request["argv"][-1] = "corrupt"
        result = run(self.request, self.root)
        self.assertFalse(result["completed"])
        self.assertEqual(result["reason_code"], "output_digest_mismatch")
        self.assertEqual(result["values"], {})

    def test_command_quoting_and_exit_status(self):
        self.request["slot"]["case_id"] = "host.cpu.fixed"
        payload = "a'b\" cd" * 80
        self.request["command"] = ["printf", "%s", payload]
        result = run(self.request, self.root / "ok")
        self.assertTrue(result["completed"], result)
        self.assertEqual((self.root / "ok/stdout.txt").read_text(), payload)
        self.request["command"] = "(echo 42; exit 17) 2>&1"
        result = run(self.request, self.root / "error")
        self.assertFalse(result["completed"])
        self.assertEqual(result["reason_code"], "host_command_failed")
        self.assertIn("42", (self.root / "error/console.log").read_text())

    def test_thread_affinity_checked_in_place(self):
        cpu = min(os.sched_getaffinity(0))
        self.request["cpus"] = [cpu]
        result = run(self.request, self.root / "pinned")
        self.assertTrue(result["completed"])
        self.assertEqual(result["facts"]["worker.cpus"], [cpu])
        def outside(pid):
            return {"threads": {str(pid): [cpu], "vcpu": [cpu + 1]}}
        with patch("xhyper_bench.qemu.worker._machine", side_effect=outside):
            result = run(self.request, self.root / "changed")
        self.assertFalse(result["completed"])
        self.assertEqual(result["reason_code"], "emulator_affinity_changed")
        self.assertEqual(result["cleanup_state"], "verified")

    def test_narrowed_mask_is_also_drift(self):
        cpus = sorted(os.sched_getaffinity(0))[:2]
        if len(cpus) < 2:
            self.skipTest("need two CPUs")
        self.request["cpus"] = cpus
        def narrowed(pid):
            return {"threads": {str(pid): cpus, "vcpu": cpus[:1]}}
        with patch("xhyper_bench.qemu.worker._machine", side_effect=narrowed):
            result = run(self.request, self.root)
        self.assertFalse(result["completed"])
        self.assertEqual(result["reason_code"], "emulator_affinity_changed")

    def test_unconfirmed_stop_retains_claims(self):
        with patch("xhyper_bench.local.supervisor.kill_recorded_worker", return_value="held_unknown"):
            result = run(self.request, self.root)
        self.assertEqual(result["cleanup_state"], "held_unknown")


class GuestTests(unittest.TestCase):
    def test_guest_clocks_and_boot_ids(self):
        class Script:
            def execute(self, *_):
                return next(self.records), 0
        for second in (_GUEST2, _GUEST):
            script = Script()
            script.records = iter(("", "", f"XHB_VM 10 {_GUEST} 1 30 50 60 0\n"
                                   f"XHB_VM 11 {second} 75 96 98 111 0\n", _BOOT))
            slot = {"case_id": "host.vm.lifecycle", "parameters": {}}
            result = {"facts": {}, "host_boot_id": _BOOT, "values": {}}
            if second == _GUEST:
                with self.assertRaises(ProtocolError):
                    exercise(script, slot, None, None, result)
            else:
                exercise(script, slot, None, None, result)
                self.assertEqual(result["values"], {"host.vm.create_to_ready_ns": 29,
                                                     "host.vm.poweroff_to_exit_ns": 10,
                                                     "host.vm.turnaround_ns": 46})

    def test_interference_requires_verified_progress(self):
        data = (f"XHB_VM 1 {_GUEST} 1 30 300000000 400000000 0\n"
                "XHB_LOAD memory 40 200000000 11 210 0 67108864 50 130000000\n"
                "XHB_WORKLOAD_OUTPUT\n1234")
        self.assertEqual(_load_result(data, "memory", _BOOT), (_GUEST, "1234"))
        for old, new in (("11 210", "11 11"), ("11 210", "11 12"), ("50 130000000", "10 130000000"),
                         ("50 130000000", "50 210000000"), ("40 200000000", "40 500000000")):
            with self.assertRaises(ProtocolError):
                _load_result(data.replace(old, new), "memory", _BOOT)

    def test_cycle_excludes_warmup_and_trailing_creation(self):
        data = (f"XHB_VM 1 {_GUEST} 1 10 15 19 0\n"
                f"XHB_VM 2 {_GUEST2} 20 25 32 38 0\n"
                "XHB_VM 3 11111111-1111-4111-8111-111111111111 42 45 47 51 0\n"
                "XHB_VM 4 22222222-2222-4222-8222-222222222222 55 80 90 100 0\n"
                "XHB_LOAD cycle 30 50 0 0 1 0 0 0\nXHB_WORKLOAD_OUTPUT\n1234")
        self.assertEqual(_load_result(data, "cycle", _BOOT), (_GUEST2, "1234"))
        with self.assertRaises(ProtocolError):
            _load_result(data.replace("0 0 1 0 0 0", "0 0 2 0 0 0"), "cycle", _BOOT)
