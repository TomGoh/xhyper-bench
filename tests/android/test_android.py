"""Offline contract tests for Android, including an actual two-process measurement."""
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from xhyper_bench.android import design, plugin
from xhyper_bench.android.calibration import audit
from xhyper_bench.android.experiment import experiment
from xhyper_bench.engine import Engine
from xhyper_bench.export import export_snapshot
from xhyper_bench.files import encoded, digest, read_json
from xhyper_bench.planning import PlanError, Registry, resolve_plan
from xhyper_bench.reporting import report
from xhyper_bench.workloads import coexistence
from .fixture import REPO, setup, select


class Planning(unittest.TestCase):
    def setUp(self):
        self.inv = read_json(REPO/"examples/android/inventory.example.json")
        self.reg = Registry()
        plugin.register(self.reg, state_root=Path("."), inventory=self.inv)
        self.author = experiment(self.inv, "phone", list(self.inv["artifact_sets"]), design.CROSS, blocks=2)

    def test_matrix(self):
        p = resolve_plan(self.author, self.inv, self.reg)
        self.assertEqual(len(p["slots"]), 18)
        self.assertEqual(p["slots"][0]["profiles"]["host"]["id"], "android.d52")
        self.assertEqual(len({(s["artifact"]["sha256"], design.roles(s)[2]) for s in p["slots"]}), 9)
        self.assertEqual([s["variant_id"] for s in p["slots"][:9]],
                         [s["variant_id"] for s in reversed(p["slots"][9:])])

    def test_reject_partial_block_mixed_components_and_duplicate_cells(self):
        for problem in ("partial", "identity", "duplicate", "component"):
            a, inv = deepcopy(self.author), deepcopy(self.inv)
            if problem == "partial":
                a["blocks"][0]["variant_order"].pop()
            elif problem == "identity":
                a["variants"]["base-idle"]["variant_conditions"]["host.kernel"] = "0"*64
            elif problem == "duplicate":
                a["variants"]["base-idle"]["variant_conditions"]["guest.mode"] = "memory"
            else:
                artifact = inv["artifact_sets"]["previous"]
                artifact["components"]["manager"] = "0"*64
                artifact["sha256"] = digest(encoded(artifact["components"]))
            with self.subTest(problem=problem), self.assertRaises(PlanError):
                resolve_plan(a, inv, self.reg)

    def test_missing_guest_progress(self):
        self.inv["targets"]["phone"]["roles"]["guest"]["capabilities"] = []
        slot = resolve_plan(self.author, self.inv, self.reg)["slots"][0]
        self.assertEqual(slot["missing_capabilities"], ["guest:memory-progress"])
        self.assertFalse(self.reg.adapters["android"].wait_for_capacity(slot))

    def test_standalone_has_no_guest_dependency(self):
        del self.inv["targets"]["phone"]["roles"]["guest"]
        artifact = self.inv["artifact_sets"]["base"]
        for k in design.GUEST:
            del artifact["components"][k]
        artifact["sha256"] = digest(encoded(artifact["components"]))
        a = experiment(self.inv, "phone", ["base"], design.HOST)
        s = resolve_plan(a, self.inv, self.reg)["slots"][0]
        self.assertEqual(list(s["profiles"]), ["host"])
        self.assertFalse(s["missing_capabilities"])


class Windows(unittest.TestCase):
    def setUp(self):
        self.name = "host.memory.first-touch"
        self.params = dict(cpu=0, warmup=1, repetitions=2, size_kib=1024)
        data = dict(version=1,case=self.name,args=list(self.params.values()),samples=[[1000000],[1000000]],
                    page_size=4096,resolution_ns=1,empty_ns=1,clock_pair_ns=1,completed=2)
        self.raw = dict(output=json.dumps(data), starts=[[2000000],[5000000]],
                        host=dict(before=[[0,0,50]],after=[[8000000,8000000,8000050]]),
                        guest=dict(before=[[0,10000000,50]],after=[[8000000,18000000,8000050]]),
                        peer=dict(mode="memory",cpu=1,mib=8,start=11000000,end=17000000,copies=100,
                                  events=[12100000,12500000,15300000,15600000]))

    def evaluate(self):
        return coexistence.evaluate(self.raw, self.name, self.params, "host", "memory", 1, 8)

    def test_both_samples_have_progress_despite_clock_offset(self):
        self.assertEqual(self.evaluate()[1],[2,2])

    def test_only_warmup_or_one_iteration_or_clock_uncertainty(self):
        for events in ([11200000,11300000], [12100000,12500000], [12000001,12999999,15200000,15600000],
                       [12100000,12100000,15300000,15600000]):
            self.raw["peer"]["events"] = events
            with self.subTest(events=events), self.assertRaises(ValueError):
                self.evaluate()

    def test_clock_step(self):
        self.raw["guest"]["after"][0][1] += 1000000
        with self.assertRaisesRegex(ValueError,"clock discontinuity"):
            self.evaluate()


@unittest.skipUnless(shutil.which("cc") and hasattr(os,"sched_getaffinity"), "Linux compiler required")
class Integration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build = TemporaryDirectory()
        cls.addClassCleanup(cls.build.cleanup)
        cls.binary = Path(cls.build.name)/"node"
        subprocess.run(["cc","-O2","-D_GNU_SOURCE","-DXHB_NODE","-DXHB_PIN","-std=gnu11","-Wall","-Wextra","-Werror",
                        "main.c","memory.c","cpu.c","events.c","vm.c","node.c","pin.c","-pthread","-o",cls.binary],
                       cwd=REPO/"probes/linux",check=True,timeout=30)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        inv = setup(self.root,self.binary)
        self.reg = Registry()
        plugin.register(self.reg,state_root=self.root,inventory=inv)
        self.engine = Engine(self.root/"state")
        self.plans = {}
        for scene in (design.COEXIST,design.SECONDARY):
            a = experiment(inv,"phone",["base"],scene,parameters=dict(size_kib=32768,repetitions=2))
            self.plans[scene] = resolve_plan(a,inv,self.reg)

    def test_no_attempt_for_wrong_deployment(self):
        p = self.plans[design.COEXIST]
        for fault in (dict(serial="wrong"),dict(boot="9"*64)):
            select(self.root,p["slots"][0],**fault)
            self.assertFalse(self.engine.run(p,self.reg.adapters)["attempts"])

    def test_stale_hello(self):
        p = self.plans[design.COEXIST]
        select(self.root,p["slots"][0],stale=True)
        snap = self.engine.run(p,self.reg.adapters)
        self.assertFalse(snap["metrics"])
        self.assertFalse(snap["attempts"][0]["completed"])

    @unittest.skipUnless(hasattr(os, "sched_getaffinity") and {0,1} <= os.sched_getaffinity(0), "requires CPUs 0 and 1")
    def test_bidirectional_load_and_cleanup(self):
        for scene,p in self.plans.items():
            pid = p["plan_id"]
            for i,slot in enumerate(p["slots"]):
                select(self.root,slot,lost=i==0)
                if i==0:
                    snap = self.engine.run(p,self.reg.adapters)
                    self.assertEqual(snap["attempts"][0]["cleanup_state"],"held_unknown")
                    starts = (self.root/"starts").read_bytes()
                    self.engine.resume(pid,self.reg.adapters)
                    self.assertEqual((self.root/"starts").read_bytes(), starts)
                    (self.root/"phone.json").write_bytes(encoded({}))
                snap = self.engine.resume(pid,self.reg.adapters)
            dest = self.root/scene
            export_snapshot(snap,self.engine.evidence_root(pid),dest)
            r = report([dest])["plans"][0]
            self.assertTrue(r["finalized"])
            diagnostics = audit(dest)
            self.assertFalse(diagnostics["eligible_for_freeze"])  # primary data cannot tune itself
            self.assertEqual(len(diagnostics["measurements"]), 2)
            self.assertTrue(all(m["windows"] for m in diagnostics["measurements"]))
            self.assertEqual(len(r["observations"]),2*len(p["slots"]), r["coverage"]["all_attempts"])
            for obs in r["observations"]:
                self.assertEqual(obs["eligibility"],"eligible")
                self.assertEqual(obs["role"],"guest" if scene==design.SECONDARY else "host")
            self.assertNotIn("private-fixture",(dest/"plan.json").read_text())

    def test_unverified_launch_and_wrong_vcpu_count(self):
        p = self.plans[design.SECONDARY]
        slot = p["slots"][0]
        select(self.root, slot, cpus=3)
        adapter = self.reg.adapters["android"]
        self.assertFalse(adapter.probe(slot)["ready"])
        select(self.root, slot)
        self.assertTrue(adapter.probe(slot)["ready"])
        (self.root/"evidence").write_bytes(b"different")
        self.assertFalse(adapter.probe(slot)["ready"])
        self.assertFalse((self.root/"starts").exists())


class Contrasts(unittest.TestCase):
    def test_paired_differences(self):
        from xhyper_bench.android.contrasts import differences
        rows = differences(dict(base=dict(absent=10, idle=12, memory=15),
                                previous=dict(absent=11, idle=15, memory=26),
                                new=dict(absent=9, idle=10, memory=13)), "base")
        self.assertEqual(rows["previous"]["interaction"], 10)
        self.assertEqual(rows["new"], dict(standalone=9, residence=1, additional_load=3, total=4,
                                           standalone_change=-1, interaction=-1))
