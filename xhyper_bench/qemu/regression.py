"""对真实、已导出的 Primary 对照实验判定覆盖率、归属和可比性。"""
import argparse
import json
from pathlib import Path

from ..export import read_snapshot
from ..reporting import report


def check(directory, reference="reference", minimum_pairs=1):
    """以冻结格为分母。尚未校准前只拒绝不可用的成绩，不自动推断退化。"""
    snap = read_snapshot(directory)
    plan = snap["plan"]
    if minimum_pairs < 1 or plan["pairing"] != "paired" or not plan["scenario"].startswith("qemu."):
        raise ValueError("expected paired QEMU plan and positive minimum pair count")
    data = report([directory], reference=reference)
    if not data.get("plans"):
        raise ValueError("ambiguous reference")
    summary, = data["plans"]
    errors = []
    if summary["analysis_set"] != "primary":
        errors.append("diagnostic_only")
    if not summary["finalized"]:
        errors.append("unfinished")
    if summary["extension_drifts"]:
        errors.append("extension_drift")
    if len(plan["variants"]) < 2:
        errors.append("missing_candidate")
    coverage = summary["coverage"]
    if coverage["first_attempt"]["completed"] != len(plan["slots"]):
        errors.append("incomplete_first_attempts")
    for cell in coverage["slots"]:
        if not cell["expected_metrics"]:
            errors.append(f"{cell['slot_id']}:no_metrics")
        for name, counts in cell["expected_metrics"].items():
            if not counts["included_first_attempt"]:
                errors.append(f"{cell['slot_id']}:{name}:excluded")
    for group in summary["groups"]:
        for name, contrast in group["comparisons"].items():
            if contrast["independent_units"] < minimum_pairs or contrast["unpaired"]:
                errors.append(f"{name}:{group['signature']['metric_id']}:missing_pairs")
    return dict(plan_id=summary["plan_id"], passed=not errors, errors=errors)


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
