"""分别判断 QEMU 任务是否完成、数据是否可比和性能变化是否达到预设界限。"""
import argparse
import json
from pathlib import Path

from ..export import read_snapshot
from ..reporting import report
from .experiment import validate_design


def _quality(plan, summary, minimum_pairs):
    errors = []
    if summary["analysis_set"] != "primary":
        errors.append("diagnostic_only")
    if summary["extension_drifts"]:
        errors.append("extension_drift")
    if len(plan["variants"]) < 2:
        errors.append("missing_candidate")
    try:
        validate_design(plan)
    except ValueError as exc:
        errors.append(f"invalid_design:{exc}")
    executors = {slot.get("executor_sha256") for slot in plan["slots"]}
    if len(executors) != 1 or not all(executors):
        errors.append("unverified_executor")
    boots = [a.get("host_boot_id") for a in summary["attempts"]
             if a["authorized"] and a["attempt_no"] == 1 and a["completed"]]
    if not all(boots) or len(set(boots)) != len(boots):
        errors.append("missing_or_reused_host_boot")
    for cell in summary["coverage"]["slots"]:
        if not cell["expected_metrics"]:
            errors.append(f"{cell['slot_id']}:no_metrics")
        for name, counts in cell["expected_metrics"].items():
            if not counts["included_first_attempt"]:
                errors.append(f"{cell['slot_id']}:{name}:excluded")
    if not summary["groups"]:
        errors.append("no_comparisons")
    for group in summary["groups"]:
        signature = group["signature"]
        if signature["actual_conditions"].get("worker.executor") not in executors:
            errors.append(f"{signature['metric_id']}:executor_mismatch")
        for name, contrast in group["comparisons"].items():
            if contrast["independent_units"] < minimum_pairs or contrast["unpaired"]:
                errors.append(f"{name}:{signature['metric_id']}:missing_pairs")
    return errors


def _verdict(interval, direction, margin):
    """用差值的正式双侧区间判断。低值更好的量，正差即退化。"""
    if not interval:
        return "inconclusive"
    low, high = interval
    if direction == "higher":
        low, high = -high, -low
    if low > margin:
        return "regression"
    if high < -margin:
        return "improvement"
    if low >= -margin and high <= margin:
        return "equivalent"
    return "inconclusive"


def _performance(summary, thresholds):
    """交叉实验只检验与所选参考相差一个因素的比较，双因素差值保留在原始报告中。"""
    if not thresholds:
        return dict(status="not_evaluated", reason="no_thresholds", comparisons=[])
    comparisons = []
    ref = summary["variants"][summary["reference"]]
    for group in summary["groups"]:
        sig = group["signature"]
        metric = sig["metric_id"]
        if metric not in thresholds:
            continue
        direction = sig["metric_definition"]["direction"]
        for name, contrast in group["comparisons"].items():
            variant = summary["variants"][name]
            if (ref["artifact"]["sha256"] != variant["artifact"]["sha256"]
                    and ref.get("variant_conditions") != variant.get("variant_conditions")):
                continue
            interval = contrast["median_95pct_interval"]
            status = _verdict(interval, direction, thresholds[metric])
            order = contrast["order_sensitivity"]
            if order["unknown"]["pairs"] or not all(order[key]["point_pairs"]
                                                     for key in ("reference_first", "candidate_first")):
                status = "inconclusive"
            comparisons.append(dict(instance_id=sig["instance_id"], metric_id=metric, unit=sig["unit"],
                                    direction=direction, variant_id=name, threshold=thresholds[metric],
                                    independent_units=contrast["independent_units"], difference=contrast["difference"],
                                    median_95pct_interval=interval, status=status, order_sensitivity=order))
    statuses = {item["status"] for item in comparisons}
    if {item["metric_id"] for item in comparisons} != set(thresholds):
        statuses.add("inconclusive")
    if summary["experiment_kind"] == "aa":
        status = "calibrated" if statuses == {"equivalent"} else "calibration_failed"
    else:
        status = next(s for s in ("regression", "inconclusive", "improvement", "equivalent") if s in statuses)
    return dict(status=status, reference=summary["reference"], comparisons=comparisons)


def check(directory, reference="reference", minimum_pairs=1):
    """无预设性能界限时，passed 只表示功能和质量通过，不能推出性能等效。"""
    snap = read_snapshot(directory)
    plan = snap["plan"]
    if (type(minimum_pairs) is not int or minimum_pairs < 1 or plan["pairing"] != "paired"
            or not plan["scenario"].startswith("qemu.") or not reference):
        raise ValueError("expected paired QEMU plan, reference and positive minimum pair count")
    data = report([directory], reference=reference)
    if not data.get("plans"):
        raise ValueError("ambiguous reference")
    summary, = data["plans"]
    functional = []
    if not summary["finalized"]:
        functional.append("unfinished")
    if summary["coverage"]["first_attempt"]["completed"] != len(plan["slots"]):
        functional.append("incomplete_first_attempts")
    quality = _quality(plan, summary, minimum_pairs)
    errors = functional + quality
    performance = (dict(status="blocked", comparisons=[]) if errors else
                   _performance(summary, plan.get("performance_thresholds")))
    if performance["status"] in ("regression", "inconclusive", "calibration_failed"):
        errors.append("performance:" + performance["status"])
    return dict(plan_id=summary["plan_id"], experiment_kind=summary["experiment_kind"], passed=not errors,
                functional=dict(passed=not functional, errors=functional),
                quality=dict(passed=not quality, errors=quality), performance=performance, errors=errors)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--reference", default="reference")
    parser.add_argument("--minimum-pairs", type=int, default=1)
    args = parser.parse_args()
    try:
        result = check(args.directory, args.reference, args.minimum_pairs)
    except (ValueError, OSError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
