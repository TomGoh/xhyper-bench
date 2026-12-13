"""用可复算的数据检查实验因素、执行顺序和性能判定，不启动模拟器。"""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch

from xhyper_bench.export import TABLES
from xhyper_bench.qemu.experiment import experiment, validate_design
from xhyper_bench.qemu.regression import check
from xhyper_bench.reporting import trend
from xhyper_bench.reporting.analysis import _plan_report, experiment_kind


def snapshot(index=1, *, aa=False, blocks=6, delta=0, margin=None, direction="lower"):
    plan = experiment("host.cpu.fixed", blocks=blocks, seed=5)
    plan.update(plan_id=f"p{index}", condition_policy={"worker.executor": "must_match"}, slots=[])
    if margin is not None:
        plan["performance_thresholds"] = {"latency": margin}
    for name, variant in plan["variants"].items():
        token = "a" if aa or name == "reference" else "b"
        variant["artifact"] = dict(sha256=token * 64, commits={"xhyper": token * 40},
                                   components={"image": token * 64})
    snap = {key: [] for key in TABLES}
    snap.update(plan=plan, plan_id=plan["plan_id"], plan_sha256="d"*64, revision=1, state="closed")
    metric = dict(unit="ms", metric_version=1, direction=direction, ratio_scale=True)
    for block in plan.pop("blocks"):
        for name in block["variant_order"]:
            seq = len(snap["slots"]) + 1
            sid = f"s{seq}"
            aid = f"a{seq}"
            artifact = plan["variants"][name]["artifact"]
            slot = dict(slot_id=sid, case_id="clock", case_version=1, target_id="worker", variant_id=name,
                        artifact=artifact, block_id=block["block_id"], metrics={"latency": metric},
                        executor_sha256="e"*64, stage_timeouts={"boot_s": 100}, adapter="qemu")
            plan["slots"].append(slot)
            snap["slots"].append(dict(slot, state="completed"))
            snap["events"].append(dict(event_seq=seq, kind="issued", slot_id=sid, attempt_id=aid,
                                       observed_at=f"2026-01-{index:02}T10:00:00Z"))
            snap["attempts"].append(dict(slot_id=sid, attempt_id=aid, attempt_no=1, authorized=True,
                                         state="recorded", completed=True, observation_end="endpoint",
                                         actual_target_id="worker", host_boot_id=f"boot{seq}",
                                         actual_artifact_sha256=artifact["sha256"],
                                         actual_artifact_components=artifact["components"]))
            ev = dict(attempt_id=aid, evidence_refs=["raw/measurements.json"])
            snap["checks"].append(dict(ev, key="worker.executor", value="e"*64))
            snap["metrics"].append(dict(ev, metric_id="latency", unit="ms", metric_version=1,
                                        coverage="complete", observation_kind="point",
                                        value=100 + (delta if name == "candidate" else 0)))
    return snap


def gate(snap):
    with patch("xhyper_bench.qemu.regression.read_snapshot", return_value=snap), \
            patch("xhyper_bench.reporting.analysis.latest_snapshots", return_value={"p1": (snap, Path("."))}):
        return check(Path("."))


def series(*snaps):
    with patch("xhyper_bench.reporting.trends.latest_snapshots",
               return_value={s["plan_id"]: (s, Path(".")) for s in snaps}):
        return trend([Path(".")])["series"]


class QualityTests(unittest.TestCase):
    def test_seed_balanced_replay_and_tamper(self):
        generated = experiment("host.cpu.fixed", blocks=8)
        self.assertEqual(generated, experiment("host.cpu.fixed", blocks=8, seed=generated["order_seed"]))
        for i in range(0, 8, 2):
            a, b = generated["blocks"][i:i+2]
            self.assertEqual(a["variant_order"], b["variant_order"][::-1])
        plan = snapshot()["plan"]
        validate_design(plan)
        plan["slots"][:2] = reversed(plan["slots"][:2])
        with self.assertRaisesRegex(ValueError, "order_seed"):
            validate_design(plan)

    def test_cross_rejects_duplicate_image_and_swapped_cells(self):
        p = experiment("host.cpu.fixed", blocks=4, guest="idle", cross=True, seed=1)
        artifacts = snapshot()["plan"]["variants"]
        for variant in p["variants"].values():
            variant["artifact"] = artifacts[variant["artifact_set"]]["artifact"]
        p["slots"] = [dict(block_id=b["block_id"], variant_id=v) for b in p["blocks"] for v in b["variant_order"]]
        validate_design(p)
        self.assertEqual(experiment_kind(p), "cross")
        for names in (("candidate", "candidate-guest"), ("reference", "candidate")):
            bad = deepcopy(p)
            for name in names:
                replacement = "reference" if name.startswith("candidate") else "candidate"
                bad["variants"][name]["artifact"] = artifacts[replacement]["artifact"]
            with self.assertRaises(ValueError):
                validate_design(bad)

    def test_threshold_validation(self):
        for values in ({"host.cpu.sha256_elapsed_ns": True}, {"host.cpu.sha256_elapsed_ns": float("inf")},
                       {"host.cpu.sha256_elapsed_ns": 0}, {"unknown": 1}, {}):
            with self.assertRaises(ValueError):
                experiment("host.cpu.fixed", blocks=2, performance_thresholds=values)

    def test_actual_order_and_no_threshold(self):
        s = snapshot(delta=999999)
        result = gate(s)
        self.assertTrue(result["passed"], result)
        self.assertEqual(result["performance"]["status"], "not_evaluated")
        s["events"][0]["event_seq"], s["events"][1]["event_seq"] = 2, 1
        contrast = _plan_report(s, ".", "reference")["groups"][0]["comparisons"]["candidate"]
        self.assertEqual(sorted(d["pairs"] for d in contrast["order_sensitivity"].values()), [0, 2, 4])

    def test_imbalanced_actual_order_is_inconclusive(self):
        s = snapshot(margin=5)
        s["events"][0]["event_seq"], s["events"][1]["event_seq"] = 2, 1
        self.assertEqual(gate(s)["performance"]["status"], "inconclusive")

    def test_native_margin_primary_interval_and_direction(self):
        for delta, direction, blocks, status in [(10, "lower", 6, "regression"), (10, "higher", 6, "improvement"),
                                                 (0, "lower", 6, "equivalent"), (0, "lower", 4, "inconclusive")]:
            result = gate(snapshot(blocks=blocks, delta=delta, direction=direction, margin=5))
            self.assertEqual(result["performance"]["status"], status, result)
            self.assertEqual(result["passed"], status in ("equivalent", "improvement"))
        s = snapshot(margin=5)
        s["metrics"][0]["value"] = 999
        self.assertEqual(gate(s)["performance"]["status"], "inconclusive")
        self.assertEqual(gate(snapshot(margin=5, aa=True))["performance"]["status"], "calibrated")

    def test_functional_and_quality_failures(self):
        s = snapshot(margin=1)
        s["attempts"][0]["completed"] = False
        self.assertFalse(gate(s)["functional"]["passed"])
        s = snapshot(margin=1)
        s["attempts"][0]["host_boot_id"] = s["attempts"][1]["host_boot_id"]
        result = gate(s)
        self.assertTrue(result["functional"]["passed"])
        self.assertFalse(result["quality"]["passed"])
        self.assertEqual(result["performance"]["status"], "blocked")

    def test_trend_does_not_bridge_calibration_or_execution_changes(self):
        first, last = snapshot(), snapshot(3, delta=2)
        self.assertEqual(len(series(first, last)), 1)
        for change in ({"stage_timeouts": {"boot_s": 500}}, {"executor_sha256": "f"*64},
                       {"adapter_protocol": "legacy"}, {"target_id": "worker2"}, {"executor_sha256": None}, {}):
            middle = snapshot(2, aa=not change)
            for slot in middle["slots"]:
                slot.update(change)
            groups = series(first, middle, last)
            self.assertEqual(len(groups), 2, change)
            self.assertTrue(all(p["delta_vs_previous"] is None for g in groups for p in g["points"]), change)
