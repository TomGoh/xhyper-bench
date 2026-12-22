"""Deterministic timing witnesses, placement, diagnostic outcomes and native batch round trip."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from xhyper_bench.android import design, experiment, plugin, topology
from xhyper_bench.android.adapter import _observations
from xhyper_bench.files import read_json
from xhyper_bench.planning import PlanError, Registry, resolve_plan
from xhyper_bench.workloads import coexistence as co, probes
from .fixture import REPO


def raw_samples(name, args, samples, starts, events):
    params = probes.validate(name, args)
    data = dict(version=1, case=name, args=list(params.values()), samples=samples,
                page_size=4096, resolution_ns=1, empty_ns=1, clock_pair_ns=1, completed=len(samples))
    clock = dict(before=[[0, 0, 100]], after=[[20000000, 20000000, 20000100]])
    return dict(output=json.dumps(data), starts=starts, host=clock, guest=clock,
                peer=dict(mode="memory", cpu=1, mib=8, start=100000, end=18000000,
                          copies=100, events=events))


class ShortWindows(unittest.TestCase):
    def test_one_short_mmap_invalidates_only_its_aggregate(self):
        name = "host.memory.mapping"
        args = dict(repetitions=2)
        raw = raw_samples(name, args, [[2000000, 15000, 1000000], [2000000, 1000000, 1000000]],
                          [[1100000, 1000000, 4000000], [7000000, 6000000, 10000000]],
                          [1300000, 2500000, 4200000, 4500000, 6200000, 6500000,
                           7300000, 8500000, 10200000, 10500000])
        evidence = []
        values, counts = co.evaluate(raw, name, args, "host", "memory", 1, 8, evidence=evidence)
        self.assertEqual(counts, [0, 2, 2, 2, 2, 2])
        self.assertEqual(evidence[0]["reason"], "insufficient_progress")
        self.assertEqual(values, {"host.memory.mmap_ns":None, "host.memory.touch_ns":2000000,
                                  "host.memory.munmap_ns":1000000})
        slot = dict(metrics=co.descriptor(name, "host")["metrics"], roles=["host"],
                    variant_conditions={"guest.mode":"memory"})
        raw.update(snapshot={"facts":{}}, executor="test")
        raw["host"]["boot"] = "fixture"
        records = _observations(slot, raw, values)
        unknown, = [m for m in records["metrics"] if m["observation_kind"] == "unknown"]
        self.assertIsNone(unknown["value"])
        self.assertEqual(unknown["metric_id"], "host.memory.mmap_ns")
        raw["starts"][1][1] = 100
        with self.assertRaises(ValueError):
            co.evaluate(raw, name, args, "host", "memory", 1, 8)

    def test_batches_are_independent_and_cannot_borrow_events(self):
        params = dict(repetitions=2, batch_size=4)
        raw = raw_samples(probes.BATCH, params, [[1000000], [1000000]], [[1000000], [4000000]],
                          [200000, 700000, 1100000, 1700000, 4200000, 4700000])
        doc = json.loads(raw["output"])
        doc["durations_ns"] = [[250000] * 4] * 2
        raw["output"] = json.dumps(doc)
        values, counts = co.evaluate(raw, probes.BATCH, params, "guest", "memory", 1, 8)
        self.assertEqual(counts, [2, 2])
        self.assertEqual(values, {"guest.memory.mmap_batch_ns_per_op":250000})
        definition, = co.descriptor(probes.BATCH, "guest")["metrics"].values()
        self.assertEqual((definition["metric_version"],definition["evidence_scope"]), (2, "batch"))
        raw["peer"]["events"].pop()
        with self.assertRaises(ValueError):
            co.evaluate(raw, probes.BATCH, params, "guest", "memory", 1, 8)
        for bad in ([], [[1000000]]*2, [[250000]*3+[249999]]*2):
            doc["durations_ns"] = bad
            with self.assertRaises(ValueError):
                probes.parse(probes.BATCH, params, json.dumps(doc))

    def test_gap_limit_and_virtual_budget(self):
        peer = dict(start=0, end=100000000, mode="memory", events=[500000, 50000000])
        witness = co.window_evidence(10000, 51000000, (0,1), (0,1), peer)
        self.assertEqual(witness["reason"], "progress_gap")
        with self.assertRaises(ValueError):
            probes.validate(probes.BATCH, dict(size_kib=131072, batch_size=4096))

    @unittest.skipUnless(shutil.which("cc") and hasattr(os, "sched_getaffinity"), "Linux compiler required")
    def test_native_batch(self):
        with TemporaryDirectory() as tmp:
            exe = Path(tmp)/"node"
            subprocess.run(["cc","-O2","-D_GNU_SOURCE","-DXHB_NODE","-std=gnu11",
                            "main.c","cpu.c","memory.c","events.c","vm.c","node.c","-pthread","-o",exe],
                           cwd=REPO/"probes/linux", check=True, timeout=30)
            params = dict(cpu=min(os.sched_getaffinity(0)), size_kib=64, repetitions=2, batch_size=128)
            output = subprocess.run([exe, "0"*64, "measure", *probes.invocation(probes.BATCH, params)[1:]],
                                    input="GO\nQUIT\n", capture_output=True, text=True, check=True, timeout=10)
            lines = output.stdout.splitlines()
            self.assertEqual(len(json.loads(lines[2])), 2)
            self.assertGreater(next(iter(probes.parse(probes.BATCH, params, lines[1]).values())), 0)


class DiagnosticTests(unittest.TestCase):
    def test_only_diagnostic(self):
        inv = read_json(REPO/"examples/android/inventory.example.json")
        reg = Registry()
        plugin.register(reg, state_root=Path("."))
        for case in probes.PIN_CASES:
            a = experiment.experiment(inv,"phone",["base"],design.HOST,workload=case[5:])
            s = resolve_plan(a, inv, reg)["slots"][0]
            self.assertTrue(s["missing_capabilities"])
            a["analysis_set"] = "primary"
            with self.assertRaises(PlanError):
                resolve_plan(a, inv, reg)

    def test_interface_completion_does_not_claim_migration(self):
        args = probes.validate(probes.SHARED, {})
        workers = [dict(cpu=i, tid=41+i, setup=0, pin=0, read=0, release=0, verified=True,
                        start=1000+i*50, end=1400+i*50) for i in range(2)]
        data = dict(version=1, args=list(args.values()), case=probes.SHARED, elapsed_ns=1000,
                    page_size=4096, workers=workers)
        def result():
            raw = dict(output=json.dumps(data), starts=[[900]],
                       host=dict(pid=41,before=[[0,0,1]], after=[[2000,2000,2001]]))
            return co.pin_result(raw, probes.SHARED, args)
        self.assertTrue(result()["api_completed"])
        self.assertTrue(result()["registration_calls_overlap"])
        self.assertIsNone(result()["migration_triggered"])
        for key, value, expected in (("release",-1,"release_failed"), ("verified",False,"verification_failed"),
                                     ("pin",-16,"pin_failed"), ("setup",-13,"setup_unavailable")):
            old = workers[0][key]
            workers[0][key] = value
            self.assertEqual(result()["status"], expected)
            workers[0][key] = old

        data.update(vmpin_before_kib=0, vmpin_after_kib=0)
        for w in workers:
            w.update(held_kib=512, release_start=1600, release_end=1650)
        self.assertEqual(result()["held_delta_kib"], [512, 512])
        self.assertEqual(result()["release_ns"], [50, 50])
        data["vmpin_after_kib"] = 1
        self.assertEqual(result()["status"], "pin_residual")
        data["vmpin_after_kib"] = -1
        self.assertEqual(result()["status"], "residual_unknown")
        data["vmpin_after_kib"] = 0
        workers[0]["release_start"] = 1420
        with self.assertRaises(ValueError):
            result()

    def test_topology_and_migration(self):
        layout = [f"core {n} 0x41 " + ("0xd05" if n < 6 else "0xd41") for n in range(8)]
        d52 = topology.d52(layout + ["cache 3 0-7"])
        with self.assertRaises(ValueError):
            topology.d52(layout[:-1]+["core 7 0x41 0xd05"])
        raw = dict(host=dict(cpu=1,migrations=[0,0]), guest=dict(cpu=0,migrations=[0,0]),
                   snapshot={"nodes":{"host":{"layout":d52}}},
                   threads_before=topology.threads(["0 90 10 6 6 0 120"]),
                   threads_after=topology.threads(["0 90 10 6 6 0 150"]))
        slot = dict(roles=["host"],variant_conditions={"guest.mode":"memory"})
        match = topology.placement(slot,raw)
        self.assertEqual(match["vcpu_host_cpu"], 6)
        self.assertEqual(match["shared_cache_levels"], [3])
        self.assertEqual(match["physical"], "unverified")
        for patch in (dict(tid=91),dict(migrations=1),dict(allowed="0-7"),dict(runtime_ns=120)):
            bad=deepcopy(raw)
            bad["threads_after"]["0"].update(patch)
            self.assertEqual(topology.placement(slot,bad)["relation"], "unknown")


class TraceTests(unittest.TestCase):
    def test_reason_thread_clock_and_boundaries(self):
        from xhyper_bench.android.pin_trace import pairs
        worker = dict(start=1_000_000_000, end=1_001_000_000, tid=55)
        text = ("  app-55 [007] ..... 1.000010: mm_migrate_pages_start: mode=MIGRATE_SYNC reason=longterm_pin\n"
                "  app-55 [003] ..... 1.000025: mm_migrate_pages: nr_succeeded=0 nr_failed=1 "
                "nr_thp_split=0 mode=MIGRATE_SYNC reason=longterm_pin")
        self.assertEqual(pairs(text,worker)[0]["nr_failed"],1)
        for bad in (text.replace("-55","-56"), text.replace("longterm_pin","syscall"),
                    text.replace("1.000","2.000")):
            self.assertEqual(pairs(bad,worker),[])
        for bad in (text.splitlines()[0], text.replace("1.000010","1.000000"), text+"\nCPU 0 LOST 3 EVENTS"):
            with self.assertRaises(ValueError):
                pairs(bad,worker)
