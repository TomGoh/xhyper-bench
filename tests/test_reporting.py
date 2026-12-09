import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from xhyper_bench.export import TABLES, export_snapshot, read_snapshot
from xhyper_bench.reporting import report


class ReportingTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw = self.root / "raw"
        self.snap = {key: [] for key in TABLES}
        self.snap.update(revision=1, state="running", plan={
            "plan_id": "experiment", "scenario": "fixture", "pairing": "paired", "variants": {},
            "condition_policy": {"worker.mode": "must_match"}, "analysis_set": "primary", "slots": [],
        })

    def slot(self, variant, block, target="machine"):
        sid = str(len(self.snap["slots"]) + 1)
        artifact = {"sha256": hashlib.sha256(variant.encode()).hexdigest()}
        self.snap["plan"]["variants"][variant] = {"artifact": artifact}
        row = {"slot_id": sid, "block_id": block, "case_id": "test", "case_version": 1, "roles": ["worker"],
               "variant_id": variant, "target_id": target, "artifact": artifact, "parameters": {},
               "metrics": {"latency": {"unit": "ms", "metric_version": 1, "ratio_scale": True}}}
        self.snap["slots"].append({**row, "state": "pending"})
        self.snap["plan"]["slots"].append(copy.deepcopy(row))
        return row

    def attempt(self, slot, value=None, *, completed=True, condition="same", authorized=True):
        prior = [a for a in self.snap["attempts"] if a["slot_id"] == slot["slot_id"]]
        aid = f"a{len(self.snap['attempts']) + 1}"
        attempt = dict(attempt_id=aid, slot_id=slot["slot_id"], attempt_no=len(prior) + 1,
                       retry_of=prior[-1]["attempt_id"] if prior else None, actual_target_id=slot["target_id"],
                       actual_artifact_sha256=slot["artifact"]["sha256"], completed=completed,
                       state="recorded", authorized=authorized, observation_end="endpoint" if completed else "deadline")
        self.snap["attempts"].append(attempt)
        relative = f"attempts/{aid}/raw/receipt.json"
        raw = json.dumps([value, condition]).encode()
        path = self.raw / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
        self.snap["evidence"].append(dict(attempt_id=aid, path=relative, sha256=hashlib.sha256(raw).hexdigest(),
                                          size=len(raw)))
        evidence = dict(attempt_id=aid, evidence_refs=[relative])
        self.snap["checks"].append(dict(evidence, key="worker.mode", value=condition))
        if value is not None:
            kind = "interval" if isinstance(value, tuple) else "point"
            self.snap["metrics"].append(dict(evidence, metric_id="latency", metric_version=1, unit="ms",
                                             coverage="complete", reason_code="receipt", observation_kind=kind,
                                             value=value if kind == "point" else None,
                                             lower=value[0] if kind == "interval" else None,
                                             upper=value[1] if kind == "interval" else None))
        return attempt

    def save(self, name="export"):
        return export_snapshot(self.snap, self.raw, self.root / name)

    def result(self, reference=None):
        return report([self.save()], reference)["plans"][0]

    def test_candidate_specific_pairs_and_no_request_pseudoreplication(self):
        for variant, block, value in (("A", "one", 100), ("B", "one", 101), ("C", "two", 11), ("B", "two", 10)):
            self.attempt(self.slot(variant, block), value)
        self.snap["metrics"].append({**self.snap["metrics"][0], "observation_index": 1})
        group = self.result("B")["groups"][0]
        self.assertEqual(group["comparisons"]["A"]["difference"]["value"], -1)
        self.assertEqual(group["comparisons"]["C"]["difference"]["value"], 1)
        self.assertEqual(group["variants"]["B"]["independent_units"], 1)
        self.assertEqual(len(group["comparisons"]["A"]["pairs"]), 1)
        self.assertIsNone(group["comparisons"]["A"]["median_95pct_interval"])

    def test_retries_and_unstarted(self):
        for block in range(5):
            slot = self.slot("A", str(block))
            self.attempt(slot, 0 if block == 0 else None, completed=block == 0)
            if block:
                self.attempt(slot, 500)
        self.slot("A", "unstarted")
        result = self.result()
        coverage = result["coverage"]
        for key, expected in (("first_attempt", (1, 6)), ("all_attempts", (5, 9)), ("after_retries", (5, 6))):
            self.assertEqual((coverage[key]["completed"], coverage[key]["denominator"]), expected)
        self.assertEqual(coverage["unstarted_slots"], 1)
        self.assertEqual(result["groups"][0]["variants"]["A"]["median"]["value"], 0)
        self.assertEqual(result["groups"][0]["variants"]["A"]["sample_blocks"], 1)

    def test_intervals_and_numerical_mismatch(self):
        self.attempt(self.slot("A", "one"), (100, 200))
        self.attempt(self.slot("B", "one"), (130, 150))
        result = self.result("A")["groups"][0]["comparisons"]["B"]
        self.assertEqual(result["difference"], dict(kind="measurement_bounds", lower=-70, upper=50))
        self.assertIsNone(result["relative_percent"])

    def test_unknown_conflicting_and_wrong_artifact(self):
        self.attempt(self.slot("A", "one"), 3)
        self.attempt(self.slot("B", "one"), 400, condition=None)
        self.attempt(self.slot("C", "one"), 400, condition="other mode")
        self.attempt(self.slot("D", "one"), 400)["actual_artifact_sha256"] = "wrong"
        self.attempt(self.slot("E", "one"), 400)
        self.snap["metrics"][-1]["unit"] = "s"
        plan = self.result("A")
        self.assertEqual([r["eligibility"] for r in plan["observations"]],
                         ["eligible", "undetermined", "eligible", "ineligible", "ineligible"])
        self.assertTrue(all(c["difference"] is None for group in plan["groups"]
                            for c in group["comparisons"].values()))

    def test_independent_target_overlap(self):
        self.snap["plan"]["pairing"] = "independent"
        for block, target, a, b in (("one", "1", 1, 2), ("two", "1", 1, 2), ("three", "2", 100, 110)):
            self.attempt(self.slot("A", block, "target-" + target), a)
            self.attempt(self.slot("B", block, "another-" + target), b)
        self.attempt(self.slot("C", "one", "target-1"), 100)
        comparisons = self.result("A")["groups"][0]["comparisons"]
        self.assertEqual(comparisons["B"]["difference"]["value"], 5.5)
        self.assertEqual(comparisons["B"]["candidate_units"], 2)
        self.assertIsNone(comparisons["C"]["difference"])

    def test_verified_latest_duplicate_and_conflicting_revisions(self):
        slot = self.slot("A", "one")
        first_version = copy.deepcopy(self.snap)
        (self.root / "export").mkdir()  # A caller may supply an empty output directory.
        older = self.save()
        self.snap["revision"] += 1
        self.attempt(slot, 19)
        newer = self.save("new")
        result = report([newer, older, newer])
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["revision"], 2)
        export_snapshot(first_version, self.raw, self.root / "older-copy")
        self.assertEqual((self.raw / "CURRENT").read_text().strip(), "2")
        self.assertEqual(read_snapshot(self.raw / "exports/1")["revision"], 1)
        self.snap["metrics"][0]["value"] = 20
        with self.assertRaisesRegex(ValueError, "conflicting existing"):
            self.save("new")
        # A separately recovered ledger can disagree at the same revision.
        fork = self.root / "fork"
        shutil.copytree(self.raw / "attempts", fork / "attempts")
        divergent = export_snapshot(self.snap, fork, self.root / "divergent")
        with self.assertRaisesRegex(ValueError, "conflicting snapshots"):
            report([newer, divergent])

    def test_corruption_and_path_escape(self):
        self.attempt(self.slot("A", "one"), 10)
        directory = self.save()
        (directory / self.snap["evidence"][0]["path"]).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "corrupted"):
            report([directory])
        self.snap["evidence"][0]["path"] = "../plan.json"
        with self.assertRaisesRegex(ValueError, "invalid relative"):
            self.save("escape")
        self.assertFalse((self.root / "escape").exists())

    def test_broken_links_and_unlisted_files(self):
        self.attempt(self.slot("A", "one"), 10)
        directory = self.save()
        (directory / "extra").write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "unindexed"):
            read_snapshot(directory)
        self.snap["metrics"][0]["event_refs"] = [999]
        with self.assertRaisesRegex(ValueError, "event"):
            self.save("broken")

    def test_missing_facts_and_conflicting_source_remain_in_the_report(self):
        self.attempt(self.slot("A", "one"), 22)
        original = self.snap["evidence"][0]
        alt = original["path"] + ".conflict"
        (self.raw / alt).write_bytes(b"changed")
        self.snap["evidence"].append(dict(original, path=alt, conflicts_with_path=original["path"],
                                          size=7, sha256=hashlib.sha256(b"changed").hexdigest()))
        for block, kind in enumerate(("right_censored", "competing_event", "unknown"), 2):
            self.attempt(self.slot("A", str(block)), 60, completed=False)
            self.snap["metrics"][-1].update(observation_kind=kind, value=None,
                                             lower=60 if kind == "right_censored" else None)
        result = self.result()
        self.assertEqual(result["groups"][0]["variants"]["A"]["sample_blocks"], 0)
        self.assertEqual(len(result["observations"]), 4)
        self.assertEqual(result["observations"][1]["lower"], 60)
        self.assertIn("conflicting_metric_evidence", result["observations"][0]["exclusions"])

    def test_reference_ambiguity_requires_plan_scope(self):
        self.attempt(self.slot("A", "one"), 11)
        first = self.save()
        shutil.copytree(self.raw / "attempts", self.root / "other-raw/attempts")
        self.snap["plan"]["plan_id"] = "other"
        self.snap["plan"]["variants"]["A"]["artifact"]["sha256"] = "b" * 64
        self.snap["plan"]["slots"][0]["artifact"]["sha256"] = "b" * 64
        second = export_snapshot(self.snap, self.root / "other-raw", self.root / "other")
        self.assertEqual(report([first, second], "A")["status"], "ambiguous_reference")
        result = report([first, second], "experiment/A")
        self.assertEqual([p["reference"] for p in result["plans"]], ["A", None])

    def test_independent_count_for_sign_interval(self):
        for i in range(6):
            self.attempt(self.slot("A", str(i), str(i)), 10)
            self.attempt(self.slot("B", str(i), str(i)), 11 + i)
        effect = self.result("A")["groups"][0]["comparisons"]["B"]
        self.assertEqual(effect["median_95pct_interval"], [1, 6])
        self.assertEqual(effect["difference"]["value"], 3.5)

    def test_read_export_without_controller_or_publication_backend(self):
        self.attempt(self.slot("A", "one"), 12)
        path = self.save()
        # An offline reader can use a copied snapshot with neither the ledger
        # backend nor the export publisher available in its interpreter.
        code = (
            "import sys\n"
            "sys.modules['sqlite3'] = None\n"
            "sys.modules['xhyper_bench.export.publication'] = None\n"
            "from xhyper_bench.cli import main\n"
            "raise SystemExit(main())\n"
        )
        run = subprocess.run([sys.executable, "-c", code, "report", str(path)],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["plans"][0]["observations"][0]["value"], 12)

    def test_exported_point_can_omit_null_bounds(self):
        self.attempt(self.slot("A", "one"), 12)
        del self.snap["metrics"][0]["lower"], self.snap["metrics"][0]["upper"]
        observation, = self.result()["observations"]
        self.assertEqual((observation["eligibility"], observation["value"]), ("eligible", 12))

    def test_bad_numeric_values_are_never_points(self):
        self.attempt(self.slot("A", "one"), False)
        with self.assertRaisesRegex(ValueError, "invalid point"):
            self.result()
