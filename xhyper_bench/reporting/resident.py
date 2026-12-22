"""Descriptive, paired interference estimates for one live VM and one host boot.

Use the normal observation gates. A block or iteration within this report
is subsampling, never a new VM launch. Thread accounting brackets cover
more than timed samples, and are never used as an EL2 time estimate.
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median

from ..android import accounting, design
from ..export import read_snapshot
from ..files import digest, encoded, read_json
from ..workloads import coexistence
from .coverage import snapshot_status
from .observations import classify_observations
from .replication import distribution


def _controls(env):
    return {role: sorted(line for line in env[role] if line.startswith(
        ("thp ", "cpuset ", "battery AC ", "battery USB ", "power ", "taint "))) for role in ("host", "guest")}


def _attempt(path, slot, attempt):
    role, _, mode = design.roles(slot)
    key = attempt["attempt_id"]
    row = dict(attempt=key, slot=slot["slot_id"], role=role, mode=mode,
               block=slot["block_id"], case=slot["case_id"], completed=attempt["completed"],
               cleanup=attempt["cleanup_state"], reason=attempt["reason_code"], exclusions=[])
    file = path/"attempts"/key/"raw/measurement.json"
    if not file.is_file() or not attempt["completed"]:
        row["exclusions"].append("no_complete_measurement")
        return row
    raw = read_json(file)
    try:
        accounting.verify(raw)
        placement = raw["placement"]
        if placement.get("relation") not in ("same_host_cpu", "different_host_cpu"):
            row["exclusions"].append("vcpu_placement_unconfirmed")
        before, after = raw["environment_before"], raw["environment_after"]
        if _controls(before) != _controls(after):
            row["exclusions"].append("changed_environment")
        owner = str(placement["guest_vcpu"])
        changes = raw["thread_deltas"]
        if changes[owner]["migrations"] or changes[owner]["runtime_ns"] <= 0:
            row["exclusions"].append("unstable_vcpu")
        totals = {field:sum(d[field] for d in changes.values()) for field in accounting.COUNTERS}
        doc = coexistence.object_json(raw["output"])
        row.update(placement=placement, selected=changes[owner], all_vcpus=totals,
                   hz=raw["bracket_before"]["hz"], controls=_controls(before),
                   allowed={k:t["allowed"] for k,t in raw["threads_before"].items()},
                   memory=[before["vma_kib"], after["vma_kib"]], faults=doc.get("faults"),
                   elapsed_ns=distribution(s[0] for s in doc["samples"]),
                   bracket_controller_ns=[raw["bracket_before"]["controller_ns"],
                                          raw["bracket_after"]["controller_ns"]])
    except (KeyError, TypeError, IndexError, AttributeError, ValueError):
        row["exclusions"].append("missing_or_invalid_accounting")
    return row


def _summarize(cells):
    pairs = []
    for (plan, block), values in cells.items():
        if set(values) == {"idle","memory"}:
            a,b = values["idle"], values["memory"]
            pairs.append(dict(plan=plan, block=block,idle=a,memory=b,delta=b-a,
                              percent=100*(b/a-1) if a else None))
    return dict(pairs=pairs, complete=len(pairs),
                idle=distribution(p["idle"] for p in pairs),
                memory=distribution(p["memory"] for p in pairs),
                median_paired_percent=(median(p["percent"] for p in pairs)
                                       if pairs and all(p["percent"] is not None for p in pairs) else None))


def analyze(paths):
    plans, identities, attempts = [], set(), []
    samples = defaultdict(lambda:defaultdict(dict))
    metadata = {}
    for path in map(Path,paths):
        snap = read_snapshot(path)
        plan = snap["plan"]
        pid = plan["plan_id"]
        if (pid in plans or plan["scenario"] not in (design.RESIDENT, design.SECONDARY)
                or not snapshot_status(snap)["finalized"]):
            raise ValueError("need distinct, finalized resident or secondary plans")
        plans.append(pid)
        design.validate_plan(plan)
        slots = {s["slot_id"]:s for s in snap["slots"]}
        rows = {}
        for a in snap["attempts"]:
            slot = slots[a["slot_id"]]
            row = _attempt(path, slot, a)
            rows[a["attempt_id"]] = dict(row, plan=pid)
            if row["completed"]:
                identities.add((slot["target_id"], slot["artifact"]["sha256"], slot["executor_sha256"],
                                a["host_boot_id"],a["guest_instance_id"],plan["analysis_set"]))
        attempts.extend(rows.values())
        for _,obs in classify_observations(snap,path):
            slot = slots[obs["slot_id"]]
            row = rows[obs["attempt_id"]]
            metric = obs["metric_id"]
            if obs["exclusions"] or obs["eligibility"]!="eligible":
                row.setdefault("metric_exclusions",{})[metric]=obs["exclusions"] or ["not_eligible"]
                continue
            if row["exclusions"]:
                continue
            meta = dict(case=slot["case_id"],case_sha256=slot["case_sha256"],profiles=slot["profiles"],
                        parameters=slot["parameters"],metric=metric,unit=obs["unit"],
                        version=slot["metrics"][metric]["metric_version"],controls=row["controls"],
                        allowed=row["allowed"],placement=row["placement"])
            protocol = digest(encoded(meta))
            metadata[protocol]=meta
            cell=samples[protocol][pid,row["block"]]
            if row["mode"] in cell:
                raise ValueError("duplicate observation")
            cell[row["mode"]] = obs["value"]
    if len(identities)!=1 or not all(next(iter(identities))):
        raise ValueError("cannot pool different or unbound installations, boots or instances")
    return dict(schema=1, plans=plans,identity=next(iter(identities)),scope="within_one_host_boot_and_guest",
                independent_boot_count=1,attempts=attempts,
                metrics=[dict(metadata[k],**_summarize(samples[k])) for k in sorted(samples)])


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exports",type=Path,nargs="+")
    print(json.dumps(analyze(parser.parse_args().exports),indent=2))
