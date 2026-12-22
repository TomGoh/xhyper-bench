"""对三版内核的完整配对区组计算驻留差、负载差和交互差。仅给出描述量。

用通用报告的资格和分组，逐一复算原始回执。没有完整九格的区组不得补值。
首次触页的尾延迟按每次运行内部求分位数，不把多次触页当作多次开机。
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from ..export import read_snapshot
from ..files import digest, encoded, read_json
from ..reporting.observations import classify_observations
from ..reporting.coverage import snapshot_status
from ..reporting.replication import distribution
from ..workloads import coexistence
from . import design


def differences(cells, reference):
    """按一个区组内的九个读数复算，差值方向均为后者减前者。"""
    result = {}
    for version, data in cells.items():
        result[version] = dict(
            standalone=data["absent"],
            residence=data["idle"] - data["absent"],
            additional_load=data["memory"] - data["idle"],
            total=data["memory"] - data["absent"])
    baseline = result[reference]
    for row in result.values():
        row.update(standalone_change=row["standalone"] - baseline["standalone"],
                   interaction=row["total"] - baseline["total"])
    return result


def _replay(path, slot, op, obs):
    raw = read_json(path / obs["evidence_refs"][0])
    role, _, mode = design.roles(slot)
    name, params = design.workload(slot)
    if (raw["operation_id"] != op["operation_id"] or raw["payload_sha256"] != op["payload_sha256"]
            or raw["snapshot"] != raw["after"] or raw["snapshot"]["components"] != slot["artifact"]["components"]
            or raw["executor"] != slot["executor_sha256"] or raw[role]["boot"] != obs["host_boot_id"]):
        raise ValueError("unbound measurement")
    for key in (["host"] if mode == "absent" else ["host", "guest"]):
        node = raw[key]
        token = digest(encoded([op["operation_id"], op["payload_sha256"], key, node["args"]]))
        if (node["token"] != token or node["exit"] != 0
                or node["boot"] != raw["snapshot"]["nodes"][key]["boot"]):
            raise ValueError("unbound receiver")
    evidence = []
    values, counts = coexistence.evaluate(raw, name, params, role, mode, slot["parameters"]["peer_cpu"],
                                          slot["parameters"]["peer_mib"], evidence=evidence)
    if "windows" in raw and raw["windows"] != evidence:
        raise ValueError("inconsistent window evidence")
    if values[obs["metric_id"]] != obs["value"] or counts != raw["progress_per_window"]:
        raise ValueError("measurement replay failed")
    stats = {"value":obs["value"]}
    if obs["metric_id"] == "host.memory.first_touch_ns" and params["repetitions"] >= 100:
        summary = distribution(v[0] for v in coexistence.object_json(raw["output"])["samples"])
        for tail in ("p95", "p99"):
            if summary[tail] is not None:
                stats[tail] = summary[tail]
    return stats


def analyze(path, reference):
    snap = read_snapshot(path)
    plan = snap["plan"]
    if plan["scenario"] != design.CROSS or not snapshot_status(snap)["finalized"]:
        raise ValueError("expected a finalized Android kernel matrix")
    design.validate_plan(plan)
    slots = {s["slot_id"]:s for s in plan["slots"]}
    versions = {s["artifact"]["name"] for s in slots.values()}
    if reference not in versions or len(versions) != 3:
        raise ValueError("choose one of three unique artifact set names")
    attempts = {a["attempt_id"]:a for a in snap["attempts"]}
    ops = {o["attempt_id"]:o for o in snap["operations"]}
    groups = defaultdict(dict)
    for signature, obs in classify_observations(snap, path):
        aid = obs["attempt_id"]
        if obs["exclusions"] or not attempts[aid]["completed"]:
            continue
        s = slots[obs["slot_id"]]
        key = (s["block_id"], digest(encoded(signature)), s["instance_id"], obs["metric_id"], obs["unit"])
        group = groups[key]
        cell = (s["artifact"]["name"], design.roles(s)[2])
        if cell in group:
            raise ValueError("duplicate observation")
        group[cell] = _replay(path, s, ops[aid], obs)
    rows = []
    for (block, signature, instance, metric, unit), group in groups.items():
        if len(group) != 9:
            continue
        for stat in next(iter(group.values())):
            cells = {v:{k:group[v,k][stat] for k in design.MODES} for v in sorted(versions)}
            rows.append(dict(block=block, signature=signature, instance=instance, metric=metric, unit=unit,
                             statistic=stat, cells=cells, differences=differences(cells, reference)))
    return dict(plan_id=plan["plan_id"], reference=reference, planned_blocks=sorted({s["block_id"] for s in slots.values()}),
                complete_contrasts=rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--reference", required=True)
    args = parser.parse_args()
    print(json.dumps(analyze(args.snapshot, args.reference), indent=2))
