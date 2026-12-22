"""从独立快照复算双端时钟与逐窗资格。筛选只针对原参数，不外推未测批量。"""
import argparse
from collections import defaultdict
import json
from pathlib import Path

from ..export import read_snapshot
from ..files import digest, encoded, read_json
from ..reporting.coverage import snapshot_status
from ..reporting.observations import classify_observations
from ..workloads import calibration
from . import design


def audit(directory, margins=(0, 50_000, 100_000, 250_000, 500_000, 750_000, 1_000_000)):
    """保留所有已发尝试与窗口缺失。只在原始证据、首试和清理均合格时提供校准候选。"""
    directory = Path(directory)
    snap = read_snapshot(directory)
    plan = snap["plan"]
    if plan["scenario"] not in (design.COEXIST, design.RESIDENT, design.SECONDARY, design.CROSS):
        raise ValueError("expected a dual Android scenario")
    design.validate_plan(plan)
    attempts = {a["attempt_id"]: a for a in snap["attempts"]}
    slots = {s["slot_id"]: s for s in plan["slots"] if design.roles(s)[2] != "absent"}
    status = snapshot_status(snap)
    eligible = defaultdict(set)
    for _, observation in classify_observations(snap, directory):
        if not observation["exclusions"] and observation["eligibility"] == "eligible":
            eligible[observation["attempt_id"]].add(observation["metric_id"])
    audited, covered = [], set()
    for op in snap["operations"]:
        attempt = attempts[op["attempt_id"]]
        slot = slots.get(attempt["slot_id"])
        if not slot:
            continue
        role, _, mode = design.roles(slot)
        row = dict(operation_id=op["operation_id"], slot_id=slot["slot_id"], case=slot["case_id"],
                   parameters=slot["parameters"], role=role, mode=mode, variant=slot["variant_id"],
                   reason=attempt.get("reason_code"), candidate=False, windows=[])
        audited.append(row)
        file = directory / "attempts" / op["attempt_id"] / "raw" / "measurement.json"
        if not file.exists():
            continue
        raw = read_json(file)
        if raw["operation_id"] != op["operation_id"] or raw["payload_sha256"] != op["payload_sha256"]:
            raise ValueError("foreign operation")
        if not raw.get("windows"):
            continue
        if (raw["snapshot"] != raw["after"] or raw["executor"] != slot["executor_sha256"]
                or raw["snapshot"]["components"] != slot["artifact"]["components"]
                or raw["snapshot"]["target"] != slot["target_id"]):
            raise ValueError("deployment changed")
        for key in ("host", "guest"):
            node = raw[key]
            token = digest(encoded([op["operation_id"], op["payload_sha256"], key, node["args"]]))
            if (node["token"] != token or node["exit"] != 0
                    or node["boot"] != raw["snapshot"]["nodes"][key]["boot"]):
                raise ValueError("wrong receiver")
        p = slot["parameters"]
        row.update(calibration.analyze(raw, *design.workload(slot), role, mode,
                                       p["peer_cpu"], p["peer_mib"], margins))
        row["receipt_sha256"] = digest(encoded(raw))
        if (attempt["authorized"] and attempt["attempt_no"] == 1 and attempt["completed"]
                and attempt["cleanup_state"] == "verified" and not attempt.get("identity_issues")
                and eligible[op["attempt_id"]] == set(slot["metrics"])
                and all(w["reason"] == "verified" for w in row["windows"])):
            covered.add(slot["slot_id"])
    ready = (status["finalized"] and plan["analysis_set"] == "diagnostic" and set(slots) == covered
             and len(audited) == len(slots) and any(r["mode"] == "memory" for r in audited))
    for row in audited:
        row["candidate"] = ready and row["mode"] == "memory"
    return dict(plan_id=plan["plan_id"], plan_sha256=snap["plan_sha256"], eligible_for_freeze=ready,
                uncovered_slots=sorted(set(slots)-covered), measurements=audited)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    print(json.dumps(audit(parser.parse_args().directory), indent=2))
