"""Public memory definitions, migration proof, cold replication and portable external admission."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from xhyper_bench.android import campaign, design
from xhyper_bench.files import digest, encoded
from xhyper_bench.reporting import admission, imported, replication
from xhyper_bench.workloads import coexistence, probes


class MemoryAccounting(unittest.TestCase):
    def test_bytes_latency_and_samples(self):
        for name in probes.ACCOUNTED:
            args = probes.validate(name, dict(size_kib=64, repetitions=2))
            work, checksum = probes.accounting(name, args, 4096)
            doc = dict(case=name, args=list(args.values()), version=1, resolution_ns=1,
                       clock_pair_ns=1, empty_ns=0, samples=[[100], [200]], completed=2,
                       work=work, checksum=checksum, verified=True, page_policy="nohugepage", page_size=4096)
            values = probes.parse(name, args, json.dumps(doc))
            if name == probes.COPY:
                self.assertEqual(work, 4*65536)
                self.assertEqual(values["host.memory.copy_Bps"], work*7_500_000)
                self.assertEqual(probes.CASES[name]["metrics"]["host.memory.copy_Bps"]["direction"], "higher")
            elif name == probes.DEPENDENT:
                self.assertEqual(work, 65536)
                self.assertEqual(values["host.memory.dependent_ns_per_access"], 150/65536)
            else:
                self.assertEqual(work, 16)
                self.assertEqual(values[name+"_ns_per_page"], 150/16)
            for change in (dict(work=work+1), dict(checksum=checksum+1), dict(verified=1),
                           dict(completed=1), dict(page_policy="unknown"), dict(samples=[[0],[1]])):
                with self.subTest(name=name, change=change), self.assertRaises(ValueError):
                    probes.parse(name, args, json.dumps(dict(doc, **change)))

    def test_limits(self):
        for params in (dict(passes=0),dict(size_kib=65536),dict(size_kib=32768,passes=9),
                       dict(repetitions=257),dict(warmup=9),dict(size_kib=192)):
            with self.assertRaises(ValueError):
                probes.validate(probes.COPY, params)

    def test_actual_move_requires_status_and_new_location(self):
        args = probes.validate(probes.MOVE, dict(pages=2))
        doc = dict(case=probes.MOVE, args=list(args.values()), version=1, page_size=4096,
                   before=[0,0], moved=[1,1], after=[1,1], requested=True, pre=0, rc=0, post=0,
                   elapsed_ns=200, verified=True)
        def check(**patch):
            return coexistence.migration_result(dict(output=json.dumps(dict(doc, **patch)), starts=[[200]],
                host=dict(before=[[1,1,2]],after=[[500,500,501]])), args)
        self.assertTrue(check()["migration_triggered"])
        for bad in (dict(after=[0,1]),dict(moved=[1,-5]),dict(verified=False),dict(rc=1),dict(rc=-19),
                    dict(before=[1,0],requested=False),dict(pre=-38,requested=False)):
            self.assertIsNone(check(**bad)["migration_triggered"])
        with self.assertRaises(ValueError):
            check(requested=False)
        with self.assertRaises(ValueError):
            check(before=[0])

    def test_sample_units_and_tail(self):
        self.assertIsNone(replication.distribution(range(64))["p99"])
        self.assertEqual(replication.distribution(range(1,501))["p99"],495)
        self.assertEqual(replication.effects([(100,120)]*3)["interpretation"],"insufficient_units")
        self.assertAlmostEqual(replication.effects([(100,120)]*8)["median_percent"],20)
        self.assertIsNone(replication.sample_budget([(1,1)],0.05)["recommended"])
        self.assertEqual(replication.sample_budget([(1,1)]*3,0.05)["recommended"],6)

    def test_scoped_tails_and_unverified_mapping_field(self):
        with TemporaryDirectory() as path:
            root = Path(path)
            raw = root/"attempts"/"one"/"raw"
            raw.mkdir(parents=True)
            def write(doc):
                (raw/"measurement.json").write_bytes(encoded(dict(output=json.dumps(doc))))
            base = dict(attempt_id="one", exclusions=[], eligibility="eligible", unit="ns")
            write(dict(case=probes.BATCH, samples=[[1000]], durations_ns=[[1]*1000]))
            result, = replication.sample_times(root, [dict(base, metric_id="host.memory.mmap_batch_ns_per_op")])
            self.assertFalse(result["individual_overlap_verified"])
            self.assertEqual(result["within_batch_ns"]["p99"], 1)
            self.assertIsNone(result["elapsed"]["p99"])
            write(dict(case="host.memory.mapping", samples=[[20,3,5]]*100))
            result, = replication.sample_times(root, [
                dict(base, metric_id="host.memory.mmap_ns", exclusions=["unverified_window"]),
                dict(base, metric_id="host.memory.touch_ns")])
            self.assertEqual(result["elapsed"]["p95"], 20)
            self.assertIsNone(result["elapsed"]["p99"])

    def test_reused_cold_identity_rejects_both_blocks(self):
        snap = dict(slots=[dict(parameters={"baseline":"a"}, artifact={"sha256":"fixture"},
                                target_id="D", slot_id=str(i), block_id=str(i//2)) for i in range(4)],
                    attempts=[dict(slot_id=str(i), host_boot_id="one", attempt_id=i) for i in range(4)])
        self.assertEqual(campaign.conflicts(snap),set(range(4)))
        for a in snap["attempts"][2:]:
            a["host_boot_id"]="two"
        self.assertFalse(campaign.conflicts(snap))


def positive(root):
    """Test vector imitating a trusted producer; never use these values as measurements."""
    components = {k:digest(k.encode()) for k in design.COMMON}
    conditions = dict(device="fixture", frontend_group="host_only", components=components,
                      system=components["system"], topology="1"*64, online="0-7", effective_cpus=["0"],
                      thp=["never","never"], pressure="none",power="AC", screen="Awake", stay_on=0,
                      uptime_s=[600,1200],temperature_mc=[30000,35000])
    binding = dict(kernel="a"*40, kernel_sha256="b"*64, boot_sha256="c"*64, case="workload.copy",
                   round_id="r1", boot_id=str(uuid4()), instance=None, batch_id="cal")
    env = dict(conditions, release="Linux-g"+"a"*12, kernel_sha256=binding["kernel_sha256"],
               boot_id=binding["boot_id"], boot_sha256=binding["boot_sha256"],
               cold_boot=True, runtime_load_verified=True, modules=[], taint=0, uptime_s=680, temperature_mc=32000)
    identity = dict(binding, operation_id="first", attempt_index=1, source="clean_boot",
                    provenance="device_measured", frontend_group="host_only")
    row = dict(identity, schema=2, interface_version="1.0.0",scenario="android.host-only",
               boot_id_end=binding["boot_id"], uname_release="Linux-g"+"a"*12, boot_load_seq=1,
               same_boot_retry=False, condition_sha256=digest(encoded(conditions)), evidence_map={})
    fields = dict(before=env, after=env, content_ok=True, cleanup_confirmed=True,
                  elapsed_ns=360, cpu_ns=240, elapsed_scope="single_call", operation_outcome="SUCCEEDED",
                  residual_clean=True, **dict.fromkeys(admission.RESIDUALS,0))
    evidence = b"".join(encoded(dict(identity, field=k, value=v, clock="process_cpu" if k=="cpu_ns" else "monotonic",
                                            unit="ns" if k.endswith("_ns") else "fact"))
                        for k,v in fields.items())
    (root/"trace.jsonl").write_bytes(evidence)
    row.update(fields)
    row["evidence_map"] = {k:dict(file="trace.jsonl",line=i,sha256=digest(evidence))
                           for i,k in enumerate(fields,1)}
    row["evidence"] = row["evidence_map"]["before"]
    manifest = dict(operations=["first"],tail="first",bindings=dict(first=dict(binding,conditions=conditions)))
    return row,manifest


class ImportTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.row,self.policy=positive(self.root)

    def test_portable_import_and_tamper(self):
        root=self.root
        (root/"manifest.json").write_bytes(encoded(self.policy))
        (root/"in.jsonl").write_bytes(encoded(self.row))
        r=imported.pack(root/"in.jsonl",root/"manifest.json",root,root/"bundle")
        self.assertEqual(len(r["scores"]),2)
        (root/"trace.jsonl").unlink()
        new=(root/"bundle").rename(root/"moved")
        self.assertEqual(r,imported.replay(new))
        (new/"inputs/trace.jsonl").write_bytes(b"bad")
        with self.assertRaises(ValueError):
            imported.replay(new)

    def test_scope_and_metric_local_rejection(self):
        def decide(row):
            return admission.admit([row],self.root,self.policy)[0]["metrics"]
        for change in (dict(source="offline_model"),dict(source="diagnostic_kmod"),
                       dict(provenance="synthetic_sample"),dict(boot_id_end=str(uuid4())),
                       dict(cleanup_confirmed=False),dict(kernel="c"*40),dict(same_boot_retry=True)):
            self.assertFalse(decide(dict(self.row,**change))["elapsed_ns"]["eligible"])
        r=decide(dict(self.row,elapsed_ns=999))
        self.assertTrue(r["cpu_ns"]["eligible"])
        self.assertFalse(r["elapsed_ns"]["eligible"])
        for rows in ([self.row,self.row],[dict(self.row,operation_id="other")]):
            self.assertFalse(any(r["metrics"]["cpu_ns"]["eligible"] for r in
                                 admission.admit(rows,self.root,self.policy)))

    def test_missing_correlation_or_wrong_units(self):
        before=self.row["before"]
        for change in (dict(taint=0x3000),dict(power="USB"),dict(temperature_mc=40000),
                       dict(modules=["test"]),dict(runtime_load_verified=False)):
            self.assertTrue(admission.environment(self.policy["bindings"]["first"]["conditions"],dict(before,**change)))
        self.assertIn("wrong_unit",admission.semantic_errors(dict(self.row,raw_elapsed_us=360)))
        self.assertIn("unproven_trigger",admission.semantic_errors(dict(self.row,triggered=True,detail="ENOSYS")))
        self.assertIn("unmeasured_content",admission.semantic_errors(dict(self.row,case="kmod.mig_01")))

    def test_timing_and_accounting_are_independent(self):
        row = dict(self.row, raw_elapsed_us=360)
        metrics = admission.admit([row], self.root, self.policy)[0]["metrics"]
        self.assertFalse(metrics["elapsed_ns"]["eligible"])
        self.assertTrue(metrics["cpu_ns"]["eligible"])
        for fault in (dict(tainted_post=0x3000), dict(rc=-12), dict(triggered=True),
                      dict(call_succeeded=4, call_attempts=3)):
            row = dict(self.row, **fault)
            self.assertFalse(admission.admit([row], self.root, self.policy)[0]["metrics"]["elapsed_ns"]["eligible"])

    def test_path_requires_request_level_counts(self):
        row = dict(self.row, request_id="req", triggered=True)
        for tier, counter in (("interface_only", "calls"), ("per_request_migration", "migrated_pages"),
                              ("per_request_retry", "retries")):
            row["evidence_tier"] = tier
            event = dict(row, field="triggered", value=True, scope="per_request")
            for change, ok in (({counter: 1}, True), ({counter: 0}, False),
                               ({counter: 1, "scope": "global"}, False),
                               ({counter: 1, "request_id": "foreign"}, False)):
                data = encoded(dict(event, **change))
                (self.root/"event.json").write_bytes(data)
                row["evidence_map"]["triggered"] = dict(file="event.json", sha256=digest(data), line=1)
                self.assertEqual(bool(admission.path_evidence(self.root, row)), ok)

    def test_incomplete_or_ambiguous_files(self):
        ref = self.row["evidence"]
        for patch in (dict(file="../trace.jsonl"), dict(line=0), dict(line_end=100),
                      dict(sha256="0"*64)):
            with self.assertRaises(ValueError):
                admission.lines(self.root, dict(ref, **patch))
        src = self.root/"ambiguous.jsonl"
        src.write_text('{"case":"a","case":"b"}')
        with self.assertRaises(ValueError):
            imported.pack(src, None, self.root, self.root/"bundle")
        self.assertFalse((self.root/"bundle").exists())

    def test_dated_archive_and_independent_named_evidence(self):
        (self.root/"empty.log").write_bytes(b"")
        row = dict(self.row, provenance="archived_20261221")
        del row["evidence"]
        row["evidence_map"]["desktop_evidence"] = dict(file="empty.log", line=1, sha256=digest(b""))
        src = self.root/"archived.jsonl"
        src.write_bytes(encoded(row))
        result = imported.pack(src, None, self.root, self.root/"sealed")
        decision, = result["decisions"]
        self.assertEqual(decision["errors"], {})
        self.assertEqual(decision["references"]["desktop_evidence"], "evidence_range")
        self.assertEqual(decision["references"]["before"], "verified_file_and_range")
        self.assertFalse(result["scores"])
        self.assertEqual(result, imported.replay(self.root/"sealed"))
        self.assertEqual(admission.semantic_errors(dict(row, rounds=20))["missing_latency_tail"], 2)
        self.assertEqual(admission.semantic_errors(dict(row, pre_tainted=0x3000))["modules_or_taint"], 3)

    def test_successful_pin_returns_full_requested_page_count(self):
        row = dict(self.row, source="diagnostic_kmod", case="kmod.cma_probe", pages=2, rc=2,
                   operation_outcome="OPERATION_SUCCEEDED", provenance="archived_20261221")
        self.assertNotIn("contradictory_return", admission.semantic_errors(row))
        for code in (-12, 1, 3):
            self.assertIn("contradictory_return", admission.semantic_errors(dict(row,rc=code)))

    def test_named_map_without_legacy_record_pointer(self):
        del self.row["evidence"]
        decision, = admission.admit([self.row], self.root, self.policy)
        self.assertTrue(decision["metrics"]["elapsed_ns"]["eligible"])
        self.row["evidence_map"]["elapsed_ns"]["line"] = 1
        decision, = admission.admit([self.row], self.root, self.policy)
        self.assertFalse(decision["metrics"]["elapsed_ns"]["eligible"])
        self.assertTrue(decision["metrics"]["cpu_ns"]["eligible"])
