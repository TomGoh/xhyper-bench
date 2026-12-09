"""Ledger acceptance uses a local, durable operation receiver. No benchmark runs."""
from contextlib import closing
import copy
import hashlib
import multiprocessing
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

from xhyper_bench.engine import Engine


def plan(targets=("unit-1",), budget=1):
    return dict(schema_version=1, plan_id=str(uuid.uuid4()), scenario="test",
                pairing="independent", analysis_set="primary", condition_policy={},
                max_attempts_per_slot=budget, variants={"one": {}}, slots=[
                    dict(slot_id=f"s{i}", target_id=target, resources=[], variant_id="one",
                         block_id=f"b{i}", case_id="test", case_version=1, adapter="test",
                         timeout_s=3, parameters={}, profiles={}, artifact={})
                    for i, target in enumerate(targets)])


def receipt(completed=True):
    return dict(completed=completed, observation_end="endpoint" if completed else "target_exit",
                start_state="confirmed", target_state="exited", target_exit=0 if completed else 33,
                actual_target_id="observed-unit", cleanup_state="verified",
                metrics=[dict(metric_id="count", metric_version=1, unit="count", observation_kind="point",
                              value=7, lower=None, upper=None, coverage="complete", reason_code="observed")],
                checks=[dict(key="marker", value="ok")], evidence={"device/raw.bin": b"\x00\xfe"})


class Scripted:
    def __init__(self, *results):
        self.results = iter(results)
        self.calls = []
        self.queries = []

    def apply(self, op):
        self.calls.append(op)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result

    def inspect(self, op):
        self.queries.append(op)
        return next(self.results)


def blocked_controller(root, p, boundary, ready, release):
    # The sender may die before/after the independent receiver records a start.
    from xhyper_bench.engine import attempts, evidence

    class Receiver:
        def apply(self, op):
            if boundary == "issued":
                ready.set()
                release.wait(15)
            with (Path(root) / "starts").open("a") as f:
                f.write(op["operation_id"] + "\n")
                f.flush()
                os.fsync(f.fileno())
            if boundary == "started":
                ready.set()
                release.wait(15)
            return receipt()

    issue = attempts.issue
    publish = evidence.publish_file

    def issue_and_pause(db, attempt, operation):
        if boundary == "prepared":
            ready.set()
            release.wait(15)
        issue(db, attempt, operation)

    def publish_and_pause(path, data):
        publish(path, data)
        if boundary == "raw_published" and path.name == "raw.bin":
            ready.set()
            release.wait(15)

    with patch.object(attempts, "issue", issue_and_pause), patch.object(evidence, "publish_file", publish_and_pause):
        Engine(root).run(p, {"test": Receiver()})


class EngineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.engine = Engine(self.root)

    def test_retries_preserve_attempts_and_exit_and_do_not_reopen_closed(self):
        p = plan(budget=2)
        a = Scripted(receipt(False), receipt())
        s = self.engine.run(p, {"test": a})
        self.assertEqual(s["state"], "closed")
        self.assertEqual(s["slots"][0]["state"], "completed")
        a1, a2 = s["attempts"]
        self.assertEqual(a2["retry_of"], a1["attempt_id"])
        self.assertEqual([a1["target_exit"], a2["target_exit"]], [33, 0])
        self.assertEqual(a2["actual_target_id"], "observed-unit")
        self.assertEqual([a1["attempt_no"], a2["attempt_no"]], [1, 2])
        self.assertEqual(self.engine.resume(p["plan_id"], {}), s)
        self.assertEqual(self.engine.run(p, {}), s)
        self.assertEqual(len(s["evidence"]), 2)
        for evidence in s["evidence"]:
            data = (self.root / "runs" / p["plan_id"] / evidence["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), evidence["sha256"])
            self.assertEqual(len(data), evidence["size"])
        by_a = {r["attempt_id"]: r for r in s["evidence"]}
        for row in s["metrics"] + s["checks"]:
            self.assertEqual(row["evidence_refs"], [by_a[row["attempt_id"]]["path"]])
            event = s["events"][row["event_refs"][0] - 1]
            self.assertEqual(event["operation_id"], row["operation_id"])
        p["scenario"] = "different"
        with self.assertRaisesRegex(ValueError, "different content"):
            self.engine.run(p, {})
        p2 = plan()
        s = self.engine.run(p2, {"test": Scripted(receipt(False))})
        self.assertEqual(s["slots"][0]["state"], "exhausted")

    def test_ack_loss_keeps_claims_reconciles_without_send_and_preserves_independent_work(self):
        p = plan(("first", "independent"))
        p["slots"][0]["resources"] = ["peer"]
        a = Scripted(ConnectionError("local secret"), receipt())
        s = self.engine.run(p, {"test": a})
        self.assertEqual([r["state"] for r in s["slots"]], ["held_unknown", "completed"])
        self.assertIsNone(s["attempts"][0]["target_exit"])
        self.assertNotIn("local secret", str(s))
        p2 = plan(("other", "free"))
        p2["slots"][0]["resources"] = ["also-free", "peer"]
        other = self.engine.run(p2, {"test": Scripted(receipt())})
        self.assertEqual([r["state"] for r in other["slots"]], ["waiting", "completed"])
        self.assertEqual(len(other["attempts"]), 1)
        with closing(sqlite3.connect(self.root / "state.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM claims WHERE name='also-free'").fetchone()[0], 0)
        b = Scripted(None, receipt())
        s = self.engine.resume(p["plan_id"], {"test": b})
        self.assertEqual(s["state"], "draining")
        s = self.engine.resume(p["plan_id"], {"test": b})
        self.assertEqual(s["state"], "closed")
        self.assertEqual(len(b.calls), 0)
        self.assertEqual(a.calls[0], b.queries[0])
        self.assertEqual(b.queries[0], b.queries[1])
        other = self.engine.resume(p2["plan_id"], {"test": Scripted(receipt())})
        self.assertEqual(other["state"], "closed")

    def test_block_order_and_shared_resources_do_not_allow_overtaking(self):
        owner = plan(("taken",))
        self.engine.run(owner, {"test": Scripted(None)})
        p = plan(("taken", "next", "shared", "independent"))
        p["slots"][0]["resources"] = ["disk-a"]
        p["slots"][1]["block_id"] = p["slots"][0]["block_id"]
        p["slots"][2]["resources"] = ["disk-a"]
        a = Scripted(receipt())
        s = self.engine.run(p, {"test": a})
        self.assertEqual([r["reason"] for r in s["slots"]],
                         ["resource_busy", "predecessor_unresolved", "predecessor_unresolved", None])
        self.assertEqual([r["slot"]["target_id"] for r in a.calls], ["independent"])
        self.engine.resume(owner["plan_id"], {"test": Scripted(receipt())})
        a = Scripted(receipt(), receipt(), receipt())
        s = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual([r["slot"]["target_id"] for r in a.calls], ["taken", "next", "shared"])
        self.assertEqual(s["state"], "closed")

    def test_receipt_artifact_hash_is_validated_separately_from_measurements(self):
        for expected, claimed in [("a" * 64, "a" * 64), (None, "Z" * 64), (None, None)]:
            with self.subTest(claimed=claimed):
                p = plan()
                r = receipt()
                if claimed is not None:
                    r["actual_artifact_sha256"] = claimed
                s = self.engine.run(p, {"test": Scripted(r)})
                self.assertEqual(s["attempts"][0]["actual_artifact_sha256"], expected)
                if claimed and expected is None:
                    self.assertIn("invalid_actual_artifact_sha256", s["attempts"][0]["identity_issues"])
                self.assertEqual(s["metrics"][0]["value"], 7)

    def test_late_cleanup_preserves_observations(self):
        first = receipt()
        first["cleanup_state"] = "held_unknown"
        p = plan()
        a = Scripted(first, copy.deepcopy(first), receipt())
        snap = self.engine.run(p, {"test": a})
        self.assertEqual(snap["revision"], self.engine.resume(p["plan_id"], {"test": a})["revision"])
        after = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(after["state"], "closed")
        self.assertEqual(after["metrics"], snap["metrics"])
        self.assertEqual(after["checks"], snap["checks"])
        self.assertEqual(after["evidence"], snap["evidence"])

    def test_conflicting_raw_bytes_cannot_overwrite_evidence_or_release_resources(self):
        p = plan()
        old = dict(receipt(), cleanup_state="held_unknown")
        updated = dict(receipt(), evidence={"device/raw.bin": b"changed"})
        a = Scripted(old, updated, updated)
        original = self.engine.run(p, {"test": a})
        after = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(after["metrics"], original["metrics"])
        self.assertEqual(after["slots"][0]["reason"], "raw_evidence_conflict")
        self.assertEqual(after["state"], "draining")
        old_ref, new_ref = after["evidence"]
        run = self.root / "runs" / p["plan_id"]
        self.assertEqual(new_ref["conflicts_with_path"], old_ref["path"])
        self.assertEqual((run / old_ref["path"]).read_bytes(), b"\x00\xfe")
        self.assertEqual((run / new_ref["path"]).read_bytes(), b"changed")
        self.assertEqual(after, self.engine.resume(p["plan_id"], {"test": a}))

    def test_invalid_receipts_are_quarantined_and_can_reconcile(self):
        def invalids():
            for n in (float("nan"), True, "7"):
                r = receipt()
                r["metrics"][0]["value"] = n
                yield r
            r = receipt()
            del r["metrics"][0]["upper"]  # Live receipts explicitly carry null bounds.
            yield r
            for field in ("checks", "metrics"):
                r = receipt()
                r[field].append(copy.deepcopy(r[field][0]))
                yield r
            for key in ("../outside", "/root", "x//a", "x/./a"):
                yield dict(receipt(), evidence={key: b"old"})
            yield dict(receipt(), operation_id="wrong")
            yield dict(receipt(), target_exit=False)
            yield dict(receipt(), cleanup_state="bad")
            r = receipt()
            r["metrics"][0]["evidence_refs"] = ["missing"]
            yield r

        for i, invalid in enumerate(invalids()):
            with self.subTest(i=i):
                p = plan()
                a = Scripted(invalid, receipt())
                s = self.engine.run(p, {"test": a})
                self.assertEqual(s["slots"][0]["state"], "held_unknown")
                self.assertEqual(s["evidence"], [])
                self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "closed")
                self.assertEqual(len(a.calls), 1)

    def test_unknown_exit_is_not_a_success_or_inferred_from_endpoint(self):
        p = plan()
        r = dict(receipt(), target_state="running", target_exit=None)
        r.pop("actual_target_id")
        s = self.engine.run(p, {"test": Scripted(r)})
        self.assertTrue(s["attempts"][0]["completed"])
        self.assertIsNone(s["attempts"][0]["target_exit"])
        self.assertIsNone(s["attempts"][0]["actual_target_id"])

    def test_independent_controller_crashes_at_commit_boundaries(self):
        ctx = multiprocessing.get_context("fork")
        for boundary in ("prepared", "issued", "started", "raw_published"):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                e = Engine(root)
                p = plan()
                ready, release = ctx.Event(), ctx.Event()
                child = ctx.Process(target=blocked_controller, args=(root, p, boundary, ready, release))
                child.start()
                try:
                    self.assertTrue(ready.wait(8), "child missed the injection boundary")
                    pre = e.snapshot(p["plan_id"])
                    self.assertEqual(len(pre["attempts"]), 1)
                    with self.assertRaisesRegex(RuntimeError, "plan lock"):
                        e.resume(p["plan_id"], {})
                    other = plan()
                    self.assertEqual(e.run(other, {"test": Scripted()})["slots"][0]["state"], "waiting")
                finally:
                    child.kill()
                    child.join(5)
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                starts = root / "starts"

                class Receiver:
                    def inspect(self, op):
                        return receipt() if starts.exists() and op["operation_id"] in starts.read_text().splitlines() else None

                    def apply(self, op):
                        with starts.open("a") as f:
                            f.write(op["operation_id"] + "\n")
                        return receipt()

                after = e.resume(p["plan_id"], {"test": Receiver()})
                self.assertEqual(after["operations"][0]["operation_id"], pre["operations"][0]["operation_id"])
                if boundary == "issued":
                    self.assertFalse(starts.exists())
                    self.assertEqual(after["slots"][0]["state"], "held_unknown")
                else:
                    self.assertEqual(starts.read_text().splitlines(), [pre["operations"][0]["operation_id"]])
                    self.assertEqual(after["state"], "closed")
                    self.assertEqual(len(after["evidence"]), 1)
                self.assertEqual(e.resume(p["plan_id"], {"test": Receiver()}), after)
