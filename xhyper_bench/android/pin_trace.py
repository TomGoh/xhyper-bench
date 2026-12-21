"""离线关联锁页调用和独立采集的内核迁移事件。不配置追踪，不更改快照。"""
import argparse
import json
from pathlib import Path
import re

from ..export import read_snapshot
from ..files import digest, read_json
from ..workloads import coexistence, probes
from . import design

_EVENT = re.compile(
    r"^.*?-(\d+)\s+(?:\([^)]*\)\s+)?\[\d+\]\s+\S+\s+(\d+)\.(\d{6,9}): "
    r"(mm_migrate_pages(?:_start)?): (.+)$")


def pairs(text, worker):
    """时间戳按显示精度向两侧扩展，拒绝丢失、跨边界或未成对的证据。"""
    start, end = worker["start"], worker["end"]
    pending = None
    result = []
    previous = 0
    for n, line in enumerate(text.splitlines(), 1):
        if "LOST " in line:
            raise ValueError("lost trace events")
        match = _EVENT.match(line)
        if not match:
            if "mm_migrate_pages" in line and not line.startswith("#"):
                raise ValueError("unsupported trace format")
            continue
        tid, sec, frac, tag, fields = match.groups()
        if int(tid) != worker["tid"]:
            continue
        scale = 10 ** (9 - len(frac))
        stamp = int(sec) * 10**9 + int(frac) * scale
        if stamp < previous:
            raise ValueError("unordered trace")
        previous = stamp
        if stamp - scale < start or stamp + scale > end:
            continue
        data = dict(item.split("=", 1) for item in fields.split())
        if data["reason"] != "longterm_pin" or data["mode"] != "MIGRATE_SYNC":
            continue
        if tag.endswith("_start"):
            if pending is not None:
                raise ValueError("ambiguous start")
            pending = n
        else:
            if pending is None:
                raise ValueError("unpaired migration")
            counters = {k: int(data[k]) for k in ("nr_succeeded", "nr_failed", "nr_thp_split")}
            if min(counters.values()) < 0:
                raise ValueError("negative page counter")
            result.append(dict(start_line=pending, end_line=n, **counters))
            pending = None
    if pending is not None:
        raise ValueError("missing migration end")
    return result


def correlate(snapshot, manifest, trace):
    """仅认可同一启动、同一操作、同一线程且完整落在注册调用内的事件对。"""
    snap = read_snapshot(snapshot)
    info = read_json(manifest)
    data = trace.read_bytes()
    if (snap["plan"]["analysis_set"] != "diagnostic" or info["trace_clock"] != "mono"
            or info["sha256"] != digest(data) or type(info["lost_events"]) is not int or info["lost_events"]):
        raise ValueError("unverified trace")
    op, = [o for o in snap["operations"] if o["operation_id"] == info["operation_id"]]
    slot = op["payload"]["slot"]
    name, params = design.workload(slot)
    if name not in probes.PIN_CASES or slot["adapter"] != "android":
        raise ValueError("expected a pin diagnostic")
    raw = read_json(snapshot / "attempts" / op["attempt_id"] / "raw" / "measurement.json")
    if (raw["operation_id"] != op["operation_id"] or raw["payload_sha256"] != op["payload_sha256"]
            or raw["snapshot"] != raw["after"] or raw["host"]["boot"] != info["host_boot_id"]
            or info["host_boot_id"] != raw["snapshot"]["nodes"]["host"]["boot"]
            or info["kernel_notes"] != slot["artifact"]["components"]["kernel_notes"]
            or raw["snapshot"]["components"] != slot["artifact"]["components"]):
        raise ValueError("foreign evidence")
    status = coexistence.pin_result(raw, name, params)
    calls = []
    for worker in coexistence.object_json(raw["output"])["workers"]:
        events = [] if worker["setup"] else pairs(data.decode(), worker)
        calls.append(dict(tid=worker["tid"], pin_rc=worker["pin"], migrations=events))
    # A missing event is not proof of the negative. A migration is not proof of a retry.
    status["migration_triggered"] = True if any(c["migrations"] for c in calls) else None
    return dict(operation_id=op["operation_id"], workers=calls, trace_sha256=info["sha256"],
                retry_triggered=None, **status)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("snapshot", "manifest", "trace"):
        parser.add_argument(field, type=Path)
    args = parser.parse_args()
    print(json.dumps(correlate(args.snapshot, args.manifest, args.trace), indent=2))
