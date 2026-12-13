"""固定版本 Linux 负载的精简输出与故障样本。"""
import json
import unittest

from xhyper_bench.workloads.tools import CASES, invocation, parse


def schbench(label):
    return f"""{label} Latencies percentiles (usec) runtime 30 (s) (2513 total samples)
      50.0th: 6 (1001 samples)
      90.0th: 13 (951 samples)
    * 99.0th: 26 (203 samples)
      99.9th: 43 (19 samples)
      min=1, max=71
"""


def cyclictest():
    return {"file_version": 1, "return_code": 0, "num_threads": 1, "resolution_in_ns": 0,
            "cmdline:": "/opt/xhyper-bench/bin/cyclictest --policy=other -q -t1 -i1000 -l10000 "
                        "-h100000 --histfile=/dev/null --json=- --laptop",
            "thread": {"0": {"cycles": 10000, "min": 0, "max": 500, "avg": 4.15,
                             "histogram": {"0": 5000, "7": 4500, "19": 499, "500": 1}}}}


OUTPUT = {
    "host.cpu.integer": "COUNT|100000|1|lps",
    "host.cpu.float": "COUNT|796.096|0|MWIPS\nTIME|10.803\nUse 860  passes (x 100)\nMWIPS   796.096  10.803",
    "host.syscall": "Simple syscall: 0.2000 microseconds",
    "host.process": "Process fork+exit: 60.0202 microseconds",
    "host.pipe": "Pipe latency: 1.2000 microseconds",
    "host.context-switch": '\n"size=0k ovr=0.10\n2 5.21\n',
    "host.memory.latency": '"stride=64\n16.00000 4.500\n',
    "host.memory.bandwidth": """STREAM version $Revision: 5.10 $
This system uses 8 bytes per array element.
Array size = 8388608 (elements), Offset = 0 (elements)
Each kernel will be executed 10 times.
Your clock granularity/precision appears to be 1 microseconds.
Each test below will take on the order of 61861 microseconds.
   (= 61861 clock ticks)
Copy:  1342.2 0.110000 0.100000 0.120000
Scale: 1342.2 0.110000 0.100000 0.120000
Add:   2013.3 0.110000 0.100000 0.120000
Triad: 2013.3 0.110000 0.100000 0.120000
Solution Validates: avg error less than 1.000000e-13 on all three arrays""",
    "host.scheduler.contention": """Running in threaded mode with 1 groups using 16 file descriptors each (== 16 tasks)
Each sender will pass 100 messages of 100 bytes
Time: 0.050""",
    "host.scheduler.wakeup": ("warmup done, zeroing stats\n" + schbench("Wakeup")
                              + schbench("Request") + "average rps: 85.00"),
    "host.timer.latency": json.dumps(cyclictest()),
}


class LinuxToolTests(unittest.TestCase):
    def test_complete_output_and_invalid_replays(self):
        self.assertEqual(OUTPUT.keys(), CASES.keys())
        for case_id, desc in CASES.items():
            with self.subTest(case=case_id):
                self.assertIn("tool", desc)
                cmd = invocation(case_id, {})
                self.assertTrue(cmd.isprintable())
                self.assertLess(len(cmd), 900)
                raw = OUTPUT[case_id]
                values = parse(case_id, {}, raw.replace("\n", "\r\n"), elapsed_ns=10_000_000_000)
                self.assertEqual(values.keys(), desc["metrics"].keys())
                for broken in ("", "partial", raw + "\n" + raw):
                    with self.assertRaises(ValueError):
                        parse(case_id, {}, broken, elapsed_ns=10_000_000_000)
                with self.assertRaises(ValueError):
                    invocation(case_id, {"command": "other"})

    def test_parameters_and_units(self):
        command = invocation("host.memory.latency", dict(size_kib=64, stride_bytes=4096))
        self.assertIn("-s 65536 -e 65536 1 4096", command)
        with self.assertRaises(ValueError):
            invocation("host.memory.latency", dict(size_kib=64, stride_bytes=65536))
        for wrong in (True, -1, 1.5, "1; echo"):
            with self.assertRaises(ValueError):
                invocation("host.cpu.integer", dict(copies=wrong))
        self.assertEqual(parse("host.memory.latency", {}, OUTPUT["host.memory.latency"]),
                         {"host.memory.stride_ns": 4.5})
        for name, params in (("host.cpu.float", {"copies": 2}), ("host.memory.latency", {"size_kib": 1024}),
                             ("host.scheduler.contention", {"loops": 200}), ("host.scheduler.wakeup", {"seconds": 20})):
            with self.assertRaises(ValueError):
                parse(name, params, OUTPUT[name])

    def test_dhrystone_requires_real_wall_time_for_all_copies(self):
        case = "host.cpu.integer"
        params = {"seconds": 5, "copies": 2}
        text = "COUNT|100|1|lps\nCOUNT|200|1|lps"
        values = parse(case, params, text, elapsed_ns=6_000_000_000)
        self.assertEqual(values, {"host.cpu.dhrystone_lps": 50, "host.cpu.dhrystone_loops": 300,
                                  "host.cpu.dhrystone_elapsed_ns": 6_000_000_000})
        metric = CASES[case]["metrics"]["host.cpu.dhrystone_lps"]
        self.assertEqual((metric["metric_version"], metric["clock_type"]), (2, "host.monotonic"))
        for invalid in (None, True, -1, 0, 5e9, 2**64, 4_999_999_999):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse(case, params, text, elapsed_ns=invalid)
        for invalid in ("COUNT|1|1|lps", text.replace("200", "0"), text.replace("100", str(2**63))):
            with self.assertRaises(ValueError):
                parse(case, params, invalid, elapsed_ns=6_000_000_000)

    def test_whetstone_cross_checks_passes_and_duration(self):
        case = "host.cpu.float"
        for before, after in (("Use 860", "Use 862"), ("MWIPS   ", "Wrong answer  MWIPS   "),
                              ("10.803", "10.200"), ("796.096", "700.000")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                parse(case, {}, OUTPUT[case].replace(before, after))

    def test_stream_rate_and_resolution(self):
        case = "host.memory.bandwidth"
        text = OUTPUT[case]
        # The printed low time has six decimals. The real bandwidth need not match
        # the central value exactly, especially for short durations.
        fast = text.replace("1342.2", "29793.6").replace("0.100000", "0.004505", 2)
        self.assertAlmostEqual(parse(case, {}, fast)["host.memory.stream.copy"], 29793.6)
        fallback = text.replace("granularity/precision appears to be 1 microseconds.",
                                "granularity appears to be less than one microsecond.")
        self.assertEqual(parse(case, {}, text), parse(case, {}, fallback))
        for before, after in (("1342.2", "999999999999.0"), ("1342.2", "1342.3"),
                              ("2013.3", "1342.2"), ("0.100000", "0.093000"),
                              ("61861", "19"), ("1 microseconds.", "0 microseconds."),
                              ("61861 clock ticks", "200 clock ticks"),
                              ("Copy:", "Copy: NaN\nCopy:"), ("1.000000e-13", "nan"), ("1.000000e-13", "1e+13")):
            with self.subTest(after=after), self.assertRaises(ValueError):
                parse(case, {}, text.replace(before, after))
        too_coarse = fast.replace("1 microseconds.", "1000 microseconds.", 1).replace("61861 clock", "61 clock")
        with self.assertRaisesRegex(ValueError, "unresolved STREAM"):
            parse(case, {}, too_coarse)

    def test_stream_requires_full_correct_result(self):
        case = "host.memory.bandwidth"
        for before, after in (("Solution Validates", "Failed Validation"), ("Copy:", "Missing:"),
                              ("0.110", "0.130"), ("8388608", "1024"), ("1342.2", "NaN")):
            with self.assertRaises(ValueError):
                parse(case, {}, OUTPUT[case].replace(before, after))

    def test_schbench_requires_both_summaries_and_sample_budget(self):
        case = "host.scheduler.wakeup"
        for before, after in (("Request", "Other"), ("2513", "100"), ("99.0th", "50.0th"),
                              ("1001 samples", "2450 samples"), ("max=71", "max=20"),
                              ("warmup done", "warmup missing"), ("85.00", "5.00")):
            with self.assertRaises(ValueError):
                parse(case, {}, OUTPUT[case].replace(before, after))
        self.assertEqual(parse(case, {}, OUTPUT[case])["host.scheduler.wakeup.p99_us"], 26)

    def test_histogram_nearest_rank_and_overflow(self):
        case = "host.timer.latency"
        values = parse(case, {}, OUTPUT[case])
        self.assertEqual([values[f"host.timer.wakeup.{key}_us"] for key in ("p50", "p95", "p99", "max")],
                         [0, 7, 19, 500])
        for before, after in (('"500": 1', '"500": 0'), ('"19": 499', '"19": 498'),
                              ('"avg": 4.15', '"avg": 4.50'), ('"avg": 4.15', '"avg": NaN'),
                              ('"return_code": 0', '"return_code": 1'), ("-i1000", "-i2000"),
                              ('"cycles": 10000', '"cycles": 100'), ('"7": 4500', '"7": 17, "7": 4500')):
            with self.assertRaises(ValueError):
                parse(case, {}, OUTPUT[case].replace(before, after))
