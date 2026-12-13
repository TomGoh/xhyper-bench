"""Compile the Primary helper against a pipe speaking the initrd's lifecycle protocol."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from xhyper_bench.qemu.lifecycle import _load_result, _validate_vms


_FAKE_CROSVM = """#!/usr/bin/env python3
import os, sys, time, uuid
assert sys.argv[1:3] == ["run", "--hypervisor=xhyper"]
print("XHYPER_D42_SHELL_READY", flush=True)
cmd, path, action, mode, touch, token = input().split()
assert (cmd, path, action) == ("exec", "/sbin/bench-guest-control", "guest")
print("XBG", token, "READY", uuid.uuid4())
print("XBG", token, "LOADED", mode, int(touch) << 20, flush=True)
n = 0
start = time.monotonic_ns()
for command in sys.stdin:
    if command.strip() == "poweroff":
        sys.exit(int(os.getenv("FAIL_STATUS", "0")))
    if mode in ("cpu", "memory") and not os.getenv("NO_PROGRESS"):
        n = n + 1 if os.getenv("ONLY_SAMPLE") else 1 + (time.monotonic_ns() - start) // 1000000
    print("XBG", token, "SAMPLE", n, flush=True)
sys.exit(1)
"""


@unittest.skipUnless(shutil.which("cc"), "needs a native C compiler")
class ControlTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        base = Path(tmp.name)
        mock = base / "crosvm"
        mock.write_text(_FAKE_CROSVM)
        mock.chmod(0o700)
        src = Path(__file__).resolve().parents[2] / "probes/guest-control/main.c"
        cls.binary = base / "control"
        cls.debug_binary = base / "control-debug"
        cmd = ["cc", "-std=c11", "-Werror", "-O2", "-Wall", "-Wextra", "-pthread",
               f'-DCROSVM="{mock}"', str(src)]
        subprocess.run([*cmd, "-o", cls.binary], check=True, timeout=30)
        subprocess.run([*cmd, "-DXHB_GUEST_DEBUG", "-o", cls.debug_binary], check=True, timeout=30)

    def invoke(self, mode, *args, **env):
        return subprocess.run([self.binary, mode, "256", "64" if mode == "memory" else "0", *args],
                              env={**os.environ, **env}, capture_output=True, text=True, timeout=10)

    def test_lifecycle_and_nonzero_status(self):
        result = self.invoke("lifecycle")
        self.assertEqual(result.returncode, 0, result.stderr)
        records = _validate_vms(result.stdout.splitlines(), "host")
        self.assertEqual(len(records), 2)
        self.assertNotEqual(self.invoke("lifecycle", FAIL_STATUS="33").returncode, 0)

    def test_diagnostic_traffic_separate_from_measurement(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "debug.log"
            result = subprocess.run(["sh", "-c", 'exec "$1" lifecycle 256 0 9>"$2" 2>&1',
                                     "sh", self.debug_binary, log],
                                    text=True, capture_output=True, check=True, timeout=10)
            self.assertEqual(len(_validate_vms(result.stdout.splitlines(), "host")), 2)
            self.assertIn("VMM> ", log.read_text())
            self.assertIn("VMM< ", log.read_text())

    def test_guest_interference(self):
        for mode in ("idle", "memory", "cpu"):
            with self.subTest(mode=mode):
                result = self.invoke(mode, "sh", "-c", "sleep .4 && echo host result")
                self.assertEqual(result.returncode, 0, result.stderr)
                _, output = _load_result(result.stdout, mode, "host")
                self.assertEqual(output, "host result\n")
        self.assertNotEqual(self.invoke("cpu", "sleep", ".4", NO_PROGRESS="1").returncode, 0)
        self.assertNotEqual(self.invoke("cpu", "sleep", ".4", ONLY_SAMPLE="1").returncode, 0)
        self.assertNotEqual(self.invoke("cpu", "true").returncode, 0)
        self.assertNotEqual(self.invoke("cpu", "false").returncode, 0)

    def test_cycle_must_span_the_workload(self):
        result = self.invoke("cycle", "sh", "-c", "sleep .6 && echo ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        _, output = _load_result(result.stdout, "cycle", "host")
        self.assertEqual(output, "ok\n")
