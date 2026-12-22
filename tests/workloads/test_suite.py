"""Offline coverage for diagnostic composition, progress and external receipts."""
from pathlib import Path
import json
import unittest

from xhyper_bench.suite import catalog,external,evidence
from xhyper_bench.suite.adapter import register
from xhyper_bench import resident_tools
from xhyper_bench.planning import Registry,resolve_plan


class SuiteTests(unittest.TestCase):
    def test_all_cases_resolve_and_explicit_capability_refusal(self):
        root=Path(__file__).resolve().parents[2]
        inv=json.loads((root/"examples/android/suite.inventory.example.json").read_bytes())
        reg=Registry()
        resident_tools.register(reg,state_root=None)
        register(reg,None)
        plan=resolve_plan(catalog.compose(["all"]),inv,reg)
        self.assertEqual(len(plan["slots"]),len(catalog.catalog()["all"]))
        self.assertEqual(len(catalog.catalog()["installed"]),22)
        self.assertFalse(any(s["missing_capabilities"] for s in plan["slots"]))
        inv["targets"]["tablet"]["roles"]["host"]["capabilities"].remove("suite-fio")
        slot,=resolve_plan(catalog.compose(["external.host.fio-write"]),inv,reg)["slots"]
        self.assertTrue(slot["missing_capabilities"])

    def test_mix_and_order(self):
        a=catalog.compose(["field.host.copy","field.host.copy"],["same","across"],2)
        self.assertEqual(len(a["cases"]),2)
        self.assertEqual(len(a["blocks"]),2)
        with self.assertRaises(ValueError):
            catalog.compose(["shell"])
        for item in catalog.compose(["field"])["cases"]:
            p=catalog.phases(item)
            self.assertTrue(all(len(s["requests"])==2 for s in p if s["simultaneous"]))
            for role in ("host","guest"):
                seq=[s["requests"][role]["id"] for s in p if role in s["requests"]]
                self.assertEqual(seq,list(range(1,len(seq)+1)))

    def test_no_partial_io(self):
        opts=dict(a[2:].split("=",1) for a in external.arguments("fio-read")[0][:-2])
        r=dict(total_ios=2048,io_bytes=8388608,short_ios=0,drop_ios=0,runtime=8,iops=256000,
               clat_ns={"N":2048,"percentile":{"99.000000":1000}})
        job={"job options":opts,"error":0,"read":r}
        sample={"fio version":"fio-3.41","jobs":[job]}
        self.assertEqual(external.fio("fio-read",json.dumps(sample))["p99_ns"],1000)
        for key in ("total_ios","io_bytes","runtime"):
            with self.subTest(key=key),self.assertRaises(ValueError):
                external.fio("fio-read",json.dumps(dict(sample,jobs=[dict(job,read=dict(r,**{key:0}))])))
        with self.assertRaises(ValueError):
            external.fio("fio-seq",json.dumps(sample))

    def test_participant_is_not_nominal_cpu(self):
        p=dict(tid=42,cpu=2,mask=4,group="/",policy=0,cpu_ns=7,schedstat=[[3,1,2],[9,7,2]])
        reply=dict(op="integer",cpu=2,participants=[p])
        self.assertEqual(evidence.participants(reply,dict(pid=42))[0]["wait_ns"],6)
        p["mask"]=7
        with self.assertRaises(ValueError):
            evidence.participants(reply,dict(pid=42))
