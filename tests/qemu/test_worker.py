"""黑盒协议测试。假串口只在独立 Python 子进程中模拟，不调用真实模拟器。"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from xhyper_bench.qemu.console import ProtocolError
from xhyper_bench.qemu.lifecycle import GuestEndpoints, _load_result, exercise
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
    if "/proc/misc" in buffer:
        buffer = buffer.replace('LC_ALL=C /bin/sh -c "pidof() { return 1; }; $xbcmd"', "echo 218" if mode != "driver" else "true")
    if mode == "stall" and "XHB_PROGRESS=" in buffer:
        nonce = buffer.split("XHB_PROGRESS=")[1].split()[0]
        emit("ignored XHB_STAGE " + nonce + " 1 9 CREATE 1 - - 0\n")
        emit("XHB_STAGE wrong 1 9 CREATE 1 - - 0\n")
        emit("XHB_STAGE " + nonce + " 1 9 CREATE 1 - - 0\n")
        import time
        time.sleep(30)
    if mode == "stall" and "/sbin/crosvm" in buffer:
        buffer = buffer.replace('LC_ALL=C /bin/sh -c "pidof() { return 1; }; $xbcmd"', "true")
    response = subprocess.check_output(["/bin/sh", "-c", buffer]).decode()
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
            "kernel_release": os.uname().release,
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
        self.assertIs(result["facts"]["host.driver.xhyper"], True)
        self.assertGreater(result["values"]["host.boot.exec_to_response_ns"], 0)
        self.assertEqual(json.loads((self.root / "result.json").read_text()), result)
        events = [json.loads(x) for x in (self.root / "events.jsonl").read_text().splitlines()]
        self.assertIn("placement_before", [e["kind"] for e in events])
        self.assertEqual(events[-1]["kind"], "emulator_stop")
        with self.assertRaises(FileExistsError):
            run(self.request, self.root)

    def test_primary_identity_and_driver(self):
        self.request["kernel_release"] = "wrong-release"
        result = run(self.request, self.root / "kernel")
        self.assertEqual(result["reason_code"], "host_kernel_mismatch")
        self.request["kernel_release"] = os.uname().release
        self.request["argv"][-1] = "driver"
        result = run(self.request, self.root / "driver")
        self.assertEqual(result["reason_code"], "host_driver_missing")

    def test_never_trim_original_carriage_returns(self):
        self.request["slot"]["case_id"] = "host.cpu.fixed"
        self.request["command"] = ["printf", r"first\r\nsecond\r\r\nlast\r"]
        result = run(self.request, self.root)
        self.assertTrue(result["completed"], result)
        self.assertEqual((self.root / "stdout.txt").read_bytes(), b"first\r\nsecond\r\r\nlast\r")

    def test_timeout_retains_only_current_progress(self):
        self.request["slot"].update(case_id="host.vm.lifecycle", timeout_s=.6, parameters={})
        self.request["argv"][-1] = "stall"
        result = run(self.request, self.root)
        self.assertEqual(result["reason_code"], "timeout")
        self.assertEqual(result["last_endpoint"]["stage"], "CREATE")
        start = result["last_endpoint"]["offset"]
        self.assertTrue((self.root / "console.log").read_bytes()[start:].startswith(b"XHB_STAGE "))
        self.assertEqual(result["values"], {})
        events = [json.loads(x) for x in (self.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["stage"] for e in events if e["kind"] == "guest_endpoint"], ["CREATE"])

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
            result = {"facts": {"host.kernel.release": "klinux"}, "host_boot_id": _BOOT,
                      "values": {}, "operation_id": "first"}
            script.endpoints = GuestEndpoints(result, lambda *a, **k: None)
            for seq, boot, times in [(1, _GUEST, [1, 2, 3, 30, 35, 50, 53, 54, 60]),
                                     (2, _GUEST2, [75, 76, 77, 96, 97, 98, 99, 100, 111])]:
                for stage, timestamp in zip(GuestEndpoints.ORDER, times):
                    identity = "- -" if stage in ("CREATE", "SHELL", "REQUEST_SENT") else boot + " klinux"
                    value = 64 << 20 if stage == "LOADED" else 0
                    script.endpoints.observe("n", f"{seq} {seq+9} {stage} {timestamp} {identity} {value}")
            if second == _GUEST:
                with self.assertRaises(ProtocolError):
                    exercise(script, slot, None, None, result)
            else:
                exercise(script, slot, None, None, result)
                self.assertEqual(result["values"], {"host.vm.create_to_ready_ns": 29,
                                                     "host.vm.poweroff_to_exit_ns": 10,
                                                     "host.vm.turnaround_ns": 46})

    def test_absent_and_integer_use_identical_timed_wrapper(self):
        from unittest.mock import Mock

        for name, conditions in (("host.cpu.integer", {}), ("host.cpu.fixed", {"guest.mode": "absent"})):
            channel = Mock()
            proof = "XHB_LOAD absent 10 100 0 0 0 0 0 0\nXHB_WORKLOAD_OUTPUT\nvalue"
            channel.execute.side_effect = [("", 0), ("", 0), (proof, 0), (_BOOT, 0)]
            result = dict(facts={}, host_boot_id=_BOOT)
            slot = dict(case_id=name, variant_conditions=conditions)
            self.assertEqual(exercise(channel, slot, ["tool"], 1, result), "value")
            argv = channel.execute.call_args_list[2].args[0]
            self.assertEqual(argv, ["/sbin/bench-guest-control", "absent", "256", "0", "tool"])
            self.assertEqual(result["facts"]["workload.elapsed_ns"], 90)
            self.assertNotIn("guest_instance_id", result)

    def test_guest_kernel_must_match_primary(self):
        result = dict(facts={"host.kernel.release": "klinux"}, host_boot_id=_BOOT, operation_id="op")
        listener = GuestEndpoints(result, lambda *a, **k: None)
        for i, stage in enumerate(GuestEndpoints.ORDER[:3], 1):
            listener.observe("n", f"1 3 {stage} {i} - - 0")
        with self.assertRaisesRegex(ProtocolError, "guest_kernel_mismatch"):
            listener.observe("n", f"1 3 READY 4 {_GUEST} other 0")

    def test_interference_requires_verified_progress(self):
        data = (f"XHB_VM 1 {_GUEST} 1 30 3300000000 4000000000 0\n"
                "XHB_SAMPLE 1 100000000 200000000 11\n"
                "XHB_SAMPLE 2 1100000000 1200000000 110\n"
                "XHB_SAMPLE 3 2100000000 2200000000 210\n"
                "XHB_LOAD memory 40 3000000000 11 210 0 67108864 100000000 2200000000\n"
                "XHB_WORKLOAD_OUTPUT\n1234")
        facts = {}
        self.assertEqual(_load_result(data, "memory", _BOOT, facts=facts), (_GUEST, "1234"))
        self.assertEqual(facts["guest.progress_batches"], 199)
        self.assertEqual(facts["guest.covered_thirds"], 3)
        for old, new in (("11 210", "11 11"), ("1200000000 110", "1200000000 12"),
                         ("1200000000 110", "1200000000 210"), ("40 3000000000", "40 5000000000")):
            with self.assertRaises(ProtocolError):
                _load_result(data.replace(old, new), "memory", _BOOT)
        stale = (f"XHB_VM 1 {_GUEST} 1 30 21000000000 22000000000 0\n"
                 "XHB_SAMPLE 1 8000000 140000000 11\nXHB_SAMPLE 2 245000000 395900000 10859\n"
                 "XHB_LOAD cpu 40 20049300000 11 10859 0 0 8000000 395900000\n"
                 "XHB_WORKLOAD_OUTPUT\n1234")
        with self.assertRaisesRegex(ProtocolError, "insufficient_progress_samples"):
            _load_result(stale, "cpu", _BOOT)

    def test_cycle_excludes_warmup_and_trailing_creation(self):
        data = (f"XHB_VM 1 {_GUEST} 1 10 15 19 0\n"
                f"XHB_VM 2 {_GUEST2} 20 25 32 38 0\n"
                "XHB_VM 3 11111111-1111-4111-8111-111111111111 42 45 47 51 0\n"
                "XHB_VM 4 22222222-2222-4222-8222-222222222222 55 80 90 100 0\n"
                "XHB_LOAD cycle 30 50 0 0 1 0 0 0\nXHB_WORKLOAD_OUTPUT\n1234")
        self.assertEqual(_load_result(data, "cycle", _BOOT), (_GUEST2, "1234"))
        with self.assertRaises(ProtocolError):
            _load_result(data.replace("0 0 1 0 0 0", "0 0 2 0 0 0"), "cycle", _BOOT)
