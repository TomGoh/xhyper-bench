"""Offline coverage for diagnostic composition, progress and external receipts."""

from pathlib import Path
import json
import unittest

from xhyper_bench.suite import catalog, external, evidence
from xhyper_bench.suite.adapter import register
from xhyper_bench import resident_tools
from xhyper_bench.planning import Registry, resolve_plan


class SuiteTests(unittest.TestCase):
    def test_all_cases_resolve_and_explicit_capability_refusal(self):
        root = Path(__file__).resolve().parents[2]
        inv = json.loads((root / "examples/android/suite.inventory.example.json").read_bytes())
        reg = Registry()
        resident_tools.register(reg, state_root=None)
        register(reg, None)
        plan = resolve_plan(catalog.compose(["all"]), inv, reg)
        self.assertEqual(len(plan["slots"]), len(catalog.catalog()["all"]))
        self.assertEqual(len(catalog.catalog()["installed"]), 22)
        self.assertFalse(any(s["missing_capabilities"] for s in plan["slots"]))
        inv["targets"]["tablet"]["roles"]["host"]["capabilities"].remove("suite-fio")
        (slot,) = resolve_plan(catalog.compose(["external.host.fio-write"]), inv, reg)["slots"]
        self.assertTrue(slot["missing_capabilities"])

    def test_mix_and_order(self):
        a = catalog.compose(["field.host.copy", "field.host.copy"], ["same", "across"], 2)
        self.assertEqual(len(a["cases"]), 2)
        self.assertEqual(len(a["blocks"]), 2)
        with self.assertRaises(ValueError):
            catalog.compose(["shell"])
        for item in catalog.compose(["field"])["cases"]:
            p = catalog.phases(item)
            self.assertTrue(all(len(s["requests"]) == 2 for s in p if s["simultaneous"]))
            for role in ("host", "guest"):
                seq = [s["requests"][role]["id"] for s in p if role in s["requests"]]
                self.assertEqual(seq, list(range(1, len(seq) + 1)))

    def test_no_partial_io(self):
        opts = dict(a[2:].split("=", 1) for a in external.arguments("fio-read")[0][:-2])
        r = dict(
            total_ios=2048,
            io_bytes=8388608,
            short_ios=0,
            drop_ios=0,
            runtime=8,
            iops=256000,
            clat_ns={"N": 2048, "percentile": {"99.000000": 1000}},
        )
        job = {"job options": opts, "error": 0, "read": r}
        sample = {"fio version": "fio-3.41", "jobs": [job]}
        self.assertEqual(external.fio("fio-read", json.dumps(sample))["p99_ns"], 1000)
        for key in ("total_ios", "io_bytes", "runtime"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                external.fio("fio-read", json.dumps(dict(sample, jobs=[dict(job, read=dict(r, **{key: 0}))])))
        with self.assertRaises(ValueError):
            external.fio("fio-seq", json.dumps(sample))

    def test_participant_is_not_nominal_cpu(self):
        p = dict(tid=42, cpu=2, mask=4, group="/", policy=0, cpu_ns=7, schedstat=[[3, 1, 2], [9, 7, 2]])
        reply = dict(op="integer", cpu=2, participants=[p])
        self.assertEqual(evidence.participants(reply, dict(pid=42))[0]["wait_ns"], 6)
        p["mask"] = 7
        with self.assertRaises(ValueError):
            evidence.participants(reply, dict(pid=42))

    def test_link_needs_both_direct_routes(self):
        from xhyper_bench.suite.runner import link_identity
        from xhyper_bench.files import digest, encoded

        class Mock:
            config = dict(
                host_data_ip="192.0.2.1", guest_data_ip="192.0.2.2", host_data_if="tap1", guest_data_if="eth1"
            )
            gateway = ""

            def read(self, r, request):
                return [
                    request.split()[-1]
                    + self.gateway
                    + " dev "
                    + self.config[r + "_data_if"]
                    + " src "
                    + self.config[r + "_data_ip"]
                ]

        d = Mock()
        sha = digest(encoded([dict(host="192.0.2.1", guest="192.0.2.2"), dict(host="tap1", guest="eth1")]))
        state = dict(components=dict(data_link=sha))
        self.assertEqual(link_identity(d, state), sha)
        d.gateway = " via 192.0.2.10"
        with self.assertRaises(ValueError):
            link_identity(d, state)

    def test_iperf_repeated_banner_does_not_permit_other_duplicate_keys(self):
        c = {"host_data_ip": "192.0.2.1", "guest_data_ip": "192.0.2.2"}
        sample = '{"start":{"connected":[{"local_host":"192.0.2.1","remote_host":"192.0.2.2"}],"target_bitrate":16000000,"target_bitrate":16000000}}'
        r = external.clean_network(sample, "host", c)
        self.assertEqual(r["start"]["connected"][0]["remote_host"], "guest")
        with self.assertRaises(ValueError):
            external.clean_network(sample.replace("16000000", "1", 1), "host", c)
        with self.assertRaises(ValueError):
            external.clean_network(sample.replace("target_bitrate", "bytes"), "host", c)

    def test_iperf_requires_two_consistent_receivers(self):
        work = dict(
            protocol="TCP",
            num_streams=1,
            reverse=0,
            bidir=0,
            omit=0,
            duration=2,
            blksize=32768,
            target_bitrate=16000000,
            bytes=0,
        )

        def r(local, remote, a, b):
            return dict(
                start=dict(
                    version="iperf 3.18",
                    test_start=work,
                    connected=[dict(local_host=local, remote_host=remote, local_port=a, remote_port=b)],
                ),
                end=dict(
                    sum_sent=dict(bytes=4000000, bits_per_second=16000000, seconds=2),
                    sum_received=dict(bytes=4000000, bits_per_second=16000000, seconds=2),
                ),
            )

        a, b = r("host", "guest", 55001, 39735), r("guest", "host", 39735, 55001)
        self.assertEqual(external.iperf(a, b, "host")["receive_bps"], 16000000)
        b["end"]["sum_received"]["bytes"] -= 1
        with self.assertRaises(ValueError):
            external.iperf(a, b, "host")

    def test_short_calculation_never_scored(self):
        with self.assertRaises(ValueError):
            external.coremark("CoreMark 1.0")
        with self.assertRaises(ValueError):
            external.glmark("", "glmark2 2023.01")

    def test_bracket_withholds_only_unstable_denominator(self):
        def rec(label, t):
            participant = dict(cpu=2, group="/", policy=0, weight=100, migrations=0)
            return dict(
                name=label,
                environment=dict(process_cpuset=["/foreground"] * 2),
                roles=dict(
                    host=dict(ns=t, units_per_s=1e9 / t, work=1, unit="events", participants=[participant])
                ),
            )

        a, b, c = rec("job-solo-host", 100), rec("job-dual", 200), rec("recheck-host", 101)
        b["overlap"] = dict(eligible=True, roles=dict(host=dict(rate_lower=5e6)))
        results = {}
        evidence.bracket(results, [a, b, c], "host")
        self.assertIsNotNone(results["host.1.job-dual.retained"])
        for bad, reason in [
            (rec("recheck-host", 150), "baseline_spread"),
            (rec("recheck-host", 102), "placement"),
        ]:
            if reason == "placement":
                bad["environment"]["process_cpuset"] = ["/background"] * 2
            evidence.bracket(results, [a, b, bad], "host")
            self.assertIsNone(results["host.1.job-dual.retained"])
            self.assertEqual(b["overlap"]["roles"]["host"]["reason"], reason)
            self.assertEqual(b["overlap"]["roles"]["host"]["rate_lower"], 5e6)

    def test_unacknowledged_worker_keeps_lease(self):
        from xhyper_bench.suite.adapter import Adapter
        from unittest.mock import Mock

        adapter = Adapter({})
        adapter.device = Mock(return_value=Mock())
        result = adapter.cleanup_and_restore({"slot": {}}, {"opening": {"host": {"until": 1e20}}}, {})
        self.assertEqual(result["cleanup_state"], "held_unknown")

    def test_joint_events_never_inherit_the_whole_series(self):
        from xhyper_bench.workloads.field import common

        replies = dict(
            host=dict(op="futex", ticks=list(range(100, 1101, 100)), events=[[50 + i, 0] for i in range(10)]),
            guest=dict(op="copy", ticks=list(range(200, 701, 50))),
        )
        clocks = {r: dict(before=[[0, 0, 1]], after=[[2000, 2000, 2001]]) for r in replies}
        record = dict(replies=replies, clocks=clocks)
        scores = {r: dict(work=10, unit="units") for r in replies}
        proof = common(replies, clocks, scores)
        stats = evidence.joint_events(record, "host", proof)
        self.assertLess(stats["n"], 10)
        self.assertEqual(stats["n"], proof["roles"]["host"]["work"])
        self.assertIsNone(stats["p99"])
        proof["roles"]["host"]["complete_steps"] += 1
        with self.assertRaises(ValueError):
            evidence.joint_events(record, "host", proof)
