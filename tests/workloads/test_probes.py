"""跨边界核对探针契约和本机短测，工作目录与运行环境均无设备依赖。"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from xhyper_bench.workloads import probes


def response(case_id, parameters, rows):
    args = probes.invocation(case_id, parameters)
    return {
        "case": case_id, "args": list(map(int, args[2:])), "version": 1,
        "page_size": 4096, "clock_pair_ns": 40, "resolution_ns": 1, "empty_ns": 200,
        "completed": len(rows), "samples": rows,
    }


class ProbeProtocolTests(unittest.TestCase):
    def test_arguments_are_frozen_by_descriptor_order(self):
        expected = ["/usr/bin/xhb-probe", "host.memory.random", "1", "1", "5", "1024", "121"]
        self.assertEqual(probes.invocation("host.memory.random", {"seed": 121, "size_kib": 1024, "cpu": 1}), expected)
        for bad in ({"cpu": True}, {"seed": 0}, {"repetitions": 0}, {"seed": "1; exit 0"},
                    {"size_kib": 65}, {"size_kib": 2**32}, {"typo": 1}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                probes.invocation("host.memory.random", bad)
        for stride in (65536, 2097152, 999):
            with self.subTest(stride=stride), self.assertRaises(ValueError):
                probes.invocation("host.memory.page-stride", {"size_kib": 64, "stride_bytes": stride})
        with self.assertRaises(ValueError):
            probes.invocation("host.timer.event", {"repetitions": 99})

    def test_full_response_only(self):
        case = "host.cpu.fixed"
        good = response(case, {}, [[100000, 70000], [200000, 74000], [160000, 78000],
                                  [190000, 100000], [500000, 120000]])
        good["sha256"] = hashlib.sha256(bytes(1048576)).hexdigest()
        values = probes.parse(case, {}, json.dumps(good))
        self.assertEqual(values["host.cpu.sha256_elapsed_ns"], 190000)
        self.assertEqual(values["host.cpu.sha256_process_cpu_ns"], 78000)
        self.assertEqual(values["host.cpu.sha256_bytes"], 1048576)
        definitions = probes.CASES[case]["metrics"]
        self.assertEqual(definitions["host.cpu.sha256_elapsed_ns"]["clock_type"], "host.monotonic")
        self.assertEqual(definitions["host.cpu.sha256_process_cpu_ns"]["clock_type"], "host.wait4")
        self.assertEqual(definitions["host.cpu.sha256_bytes"]["clock_type"], "host.count")
        for key, value in (("case", "host.vm.open"), ("resolution_ns", 200000), ("version", True), ("args", [0, True, 5]),
                           ("args", [0, 1, 6]), ("page_size", 1), ("completed", 4), ("samples", []),
                           ("sha256", "a" * 64), ("unplanned", 7), ("resolution_ns", 0)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                probes.parse(case, {}, json.dumps({**good, key: value}))
        for sample in ([1], [1, 2, 3], [True, 2], [-1, 1], [1, float("nan")], [0, 0], [100000, 70001], [1, 2**64]):
            bad = deepcopy(good)
            bad["samples"][2] = sample
            with self.subTest(sample=sample), self.assertRaises(ValueError):
                probes.parse(case, {}, json.dumps(bad))
        for bad in ('{"version":1,' + json.dumps(good)[1:], json.dumps(good) + "\nnoise"):
            with self.assertRaises(ValueError):
                probes.parse(case, {}, bad)

    def test_denominators_and_windows(self):
        for case, args, rows, expected in (
            ("host.memory.first-touch", {"size_kib": 64}, [[64]],
             {"host.memory.first_touch_ns": 64, "host.memory.first_touch_ns_per_page": 4}),
            ("host.memory.page-stride", {"size_kib": 64}, [[65536]], {"host.memory.stride_ns_per_access": 1}),
            ("host.memory.random", {"size_kib": 8192}, [[262144]], {"host.memory.random_ns_per_access": 2}),
            ("host.memory.mapping", {}, [[11, 22, 33]],
             {"host.memory.mmap_ns": 22, "host.memory.touch_ns": 11, "host.memory.munmap_ns": 33}),
            ("host.vm.memory-register", {}, [[32]], {"host.vm.register_ns": 32}),
        ):
            args["repetitions"] = len(rows)
            with self.subTest(case=case):
                self.assertEqual(probes.parse(case, args, json.dumps(response(case, args, rows))), expected)

    def test_late_periods_and_quantiles(self):
        args = {"repetitions": 100}
        rows = [[n, 0] for n in range(1, 100)] + [[2000001, 2]]
        case = "host.timer.event"
        values = probes.parse(case, args, json.dumps(response(case, args, rows)))
        self.assertEqual(values, {
            "host.timer.event.median_ns": 50.5,
            "host.timer.event.p95_ns": 95, "host.timer.event.p99_ns": 99,
            "host.timer.event.max_ns": 2000001, "host.timer.event.missed_periods": 2,
            "host.timer.event.reads": 100, "host.timer.event.expirations": 102,
            "host.timer.event.missed_ratio": 2 / 102,
        })
        no_miss = probes.parse(case, args, json.dumps(response(case, args, [[1, 0]] * 100)))
        self.assertEqual(no_miss["host.timer.event.missed_ratio"], 0)
        self.assertEqual(no_miss["host.timer.event.expirations"], len(rows))
        rows[-1][1] = 3
        with self.assertRaises(ValueError):
            probes.parse(case, args, json.dumps(response(case, args, rows)))


@unittest.skipUnless(sys.platform == "linux" and shutil.which("cc"), "Linux and cc required")
class NativeProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.binary = Path(directory.name) / "xhb-probe"
        sources = Path(__file__).resolve().parents[2] / "probes/linux"
        subprocess.run(["cc", "-std=gnu11", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-D_GNU_SOURCE", "-DXHB_NATIVE_SHA256", "-pthread", *sorted(sources.glob("*.c")),
                        "-o", cls.binary], check=True, timeout=45)
        cls.cpus = sorted(os.sched_getaffinity(0))

    def test_roundtrip(self):
        for case, spec in probes.CASES.items():
            with self.subTest(case=case):
                params = spec["parameters"]
                args = {"cpu": self.cpus[0], "warmup": 0, "repetitions": params["repetitions"]["minimum"]}
                if "size_kib" in params:
                    args["size_kib"] = 64
                if "peer_cpu" in params:
                    args["peer_cpu"] = self.cpus[-1]
                process = subprocess.run([self.binary, *probes.invocation(case, args)[1:]],
                                         capture_output=True, text=True, timeout=15)
                if case.startswith("host.vm."):
                    self.assertNotEqual(process.returncode, 0)
                    self.assertIn("XHYPER_UAPI", process.stderr)
                    self.assertFalse(process.stdout)
                    continue
                self.assertEqual(process.returncode, 0, process.stderr)
                values = probes.parse(case, args, process.stdout)
                self.assertEqual(values.keys(), spec["metrics"].keys())
                self.assertTrue(all(value >= 0 for value in values.values()))

    def test_cpu_local_ping_pong(self):
        args = {"cpu": self.cpus[0], "peer_cpu": self.cpus[0], "repetitions": 100}
        for case in ("host.ipc.pipe", "host.ipc.futex"):
            output = subprocess.check_output([self.binary, *probes.invocation(case, args)[1:]],
                                             text=True, timeout=15)
            self.assertGreater(probes.parse(case, args, output)[case + ".max_ns"], 0)

    def test_reject_invalid_input_before_results(self):
        for case, params in (("host.memory.random", ["64", "0"]), ("host.cpu.fixed", ["extra"]),
                             ("host.memory.page-stride", ["64", "65536"]), ("host.ipc.futex", ["5000"])):
            with self.subTest(case=case):
                result = subprocess.run([self.binary, case, str(self.cpus[0]), "0", "1", *params],
                                        capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")
