"""Test clock bounds and the isolated serial link without a device."""
import os
from pathlib import Path
import select
import shutil
import subprocess
import tempfile
import unittest
from uuid import uuid4

from xhyper_bench.android import serial
from xhyper_bench.android.device import _OWNERS, _HASH
from xhyper_bench.workloads.calibration import uncertainty
from xhyper_bench.workloads.coexistence import window_evidence
from .fixture import REPO


class ClockTests(unittest.TestCase):
    def test_offset_and_feasible_skew(self):
        clock = dict(before=[[100, 0, 300]], after=[[1_000_000_100, 1_000_000_000, 1_000_000_300]])
        bounds = uncertainty(clock, 1000, 900_000_000)
        self.assertEqual(bounds["median_rtt"], 200)
        self.assertEqual(bounds["constant_skew_ppm"], [-0.2, 0.2])
        self.assertLessEqual(bounds["offset"][0], 100)
        self.assertGreaterEqual(bounds["offset"][1], 300)

    def test_extra_uncertainty_does_not_relax_policy(self):
        peer = dict(mode="memory", start=1, end=20_000_000, events=[3_200_000, 4_800_000])
        self.assertEqual(window_evidence(3_000_000, 5_000_000, (0, 0), (0, 0), peer)["reason"], "verified")
        wide = (-500_000, 500_000)
        self.assertEqual(window_evidence(3_000_000, 5_000_000, wide, wide, peer)["points"], 0)


class TransportTests(unittest.TestCase):
    def test_hash_function_and_duplicate_vm_descriptors(self):
        with tempfile.TemporaryDirectory() as work:
            # Keep the actual fd loop and substitute a synthetic proc tree.
            root = Path(work)
            directory = root/"77"
            (directory/"task"/"8").mkdir(parents=True)
            (directory/"fd").mkdir()
            for fd in ["11", "12"]:
                (directory/"fd"/fd).symlink_to("anon_inode:xhyper-vm")
            (directory/"comm").write_text("crosvm-sv\n")
            (directory/"task"/"8"/"comm").write_text("crosvm_vcpu0\n")
            (directory/"exe").write_text("payload")
            (directory/"stat").write_text("0 "*21 + "4567\n")
            self.assertNotIn("\nhash()", _HASH)
            script = _HASH + "for d in " + _OWNERS.split("for d in ", 1)[1].replace("/proc/", "./")
            result = subprocess.check_output(["sh", "-c", script], text=True, cwd=root)
            self.assertEqual(result.splitlines()[::2], ["VM 77 4567", "1"])

    def test_channel_binding_and_restricted_protocol(self):
        config = dict(directory="/data/local/tmp/fixture", launcher_pid=112, launcher_start=415)
        boot = str(uuid4())
        command = serial.request(config, boot, "a"*64, "b"*64, "INFO")
        self.assertIn("/proc/112/exe", command)
        self.assertIn(boot, command)
        self.assertIn("415", command)
        for bad in ("OFF", "GONE -1", "INFO\nINFO", "NODE echo x"):
            with self.assertRaises(ValueError):
                serial.request(config, boot, "a"*64, "b"*64, bad)
        with self.assertRaises(ValueError):
            serial.facts(["stale"])

    @unittest.skipUnless(shutil.which("cc") and hasattr(os, "mkfifo"), "POSIX compiler required")
    def test_real_fifo_ignores_stale_log_and_passes_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe = root/"relay"
            subprocess.run(["cc", "-O2", "-Wall", "-Werror", REPO/"probes/serial-guest/relay.c",
                            "-o", exe], check=True, timeout=15)
            os.mkfifo(root/"input")
            (root/"console").write_bytes(b"XHBtag\nold\nENDtag0\n")
            with (root/"input").open("r+b", buffering=0) as fifo:
                with subprocess.Popen([exe,"XHBtag","ENDtag","tag INFO"], cwd=root, stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE) as proc:
                    try:
                        self.assertTrue(select.select([fifo], [], [], 3)[0])
                        self.assertEqual(fifo.read(1), b"\r")
                        with (root/"console").open("ab") as stream:
                            stream.write(b"noise\nXHBtag\r\nabc\nENDtag0\n")
                        self.assertEqual(proc.communicate(timeout=5)[0], b"abc\n")
                        self.assertEqual(proc.returncode, 0)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
