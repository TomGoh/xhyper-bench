"""Translate raw dual receipts into diagnostic observations, never substitute missing work."""

from ..reporting.field import paired
from ..reporting.replication import distribution
from ..workloads.coexistence import _bounds
from .catalog import phases
from .runner import check_env

# A predeclared sensitivity filter, never a hardware pass/fail limit.
MAX_BASELINE_SPREAD = 0.10


def metric(role, unit, component, clock="monotonic", direction="lower"):
    return dict(
        metric_version=1,
        unit=unit,
        direction=direction,
        role=role,
        required_components=[component],
        clock_type=role + "." + clock,
        allowed_observation_kinds=["point"],
    )


def metrics(slot):
    result = {}
    for i, task in enumerate(phases(slot)):
        if not task["observe"]:
            continue
        for role, action in task["requests"].items():
            key = f"{role}.{i}.{task['name']}"

            def add(label, unit="ns", direction="lower"):
                result[key + "." + label] = metric(role, unit, "field_probe", direction=direction)

            add("elapsed")
            if action["op"] in ("futex", "pipe", "timer", "pipebusy", "futexbusy"):
                add("median")
                if task["simultaneous"] and slot["case_id"].endswith(".wake-peer"):
                    add("joint_count", "count", "neutral")
                    add("joint_median")
                    add("joint_p99")
                if action["b"] >= 500:
                    add("p99")
            if task["simultaneous"]:
                add("common_rate", "units/s", "higher")
                if task["name"].endswith("-dual"):
                    add("retained", "ratio", "higher")
    return result


def participants(reply, receiver):
    cpus = [reply["cpu"]]
    if reply["op"] == "compute":
        cpus.extend(range(cpus[0], cpus[0] + reply["a"]))
    elif reply["op"].startswith(("futex", "pipe")):
        cpus.extend([reply["a"]] * (2 if reply["op"].endswith("busy") else 1))
    records = reply["participants"]
    if (
        len(records) != len(cpus)
        or records[0]["tid"] != receiver["pid"]
        or len({r["tid"] for r in records}) != len(cpus)
    ):
        raise ValueError("unbound participants")
    rows = []
    for rec, cpu in zip(records, cpus):
        if (
            rec["cpu"] != cpu
            or rec["mask"] != 1 << cpu
            or rec["tid"] <= 1
            or rec["cpu_ns"] < 0
            or not rec["group"]
            or rec["policy"] < 0
        ):
            raise ValueError("participant CPU or scheduler")
        left, right = rec["schedstat"]
        row = {k: v for k, v in rec.items() if k != "schedstat"}
        for k, a, b in zip(("runtime_ns", "wait_ns", "migrations"), left, right, strict=True):
            if type(a) is not int or type(b) is not int or a < -1 or b < a or (a == -1) != (b == -1):
                raise ValueError("participant accounting")
            row[k] = b - a if a >= 0 else None
        rows.append(row)
    return rows


def bracket(values, scores, role):
    """Check two independent solo runs bracketing the same joint episode."""
    i, joint = next((i, r) for i, r in enumerate(scores) if r["name"] == "job-dual")
    before = next(r for r in scores if r["name"] == "job-solo-" + role)
    after = next(r for r in scores if r["name"] == "recheck-" + role)
    first = before["roles"][role]
    last = after["roles"][role]
    if (first["unit"], first["work"]) != (last["unit"], last["work"]):
        raise ValueError("incomparable workload")
    proof = joint["overlap"]
    if not proof["eligible"]:
        return
    detail = proof["roles"][role]
    contexts = [r["environment"] for r in (before, joint, after)]
    jobs = [r["roles"][role]["participants"][0] for r in (before, joint, after)]
    cpusets = {k for c in contexts for k in c["process_cpuset"]}
    task = {(r["cpu"], r["group"], r["policy"], r["weight"]) for r in jobs}
    valid = (
        len(task) == 1
        and len(cpusets) == 1
        and None not in cpusets
        and all(r["group"] != "unknown" and r["migrations"] == 0 for r in jobs)
    )
    if role == "guest":
        threads = [c["vcpus"][str(jobs[0]["cpu"])] for c in contexts]
        valid = valid and all(
            t["placement_matched"] and t["host_cpu"] is not None and t["placement"] == threads[0]["placement"]
            for t in threads
        )
    rates = first["units_per_s"], last["units_per_s"]
    spread = max(rates) / min(rates) - 1
    reason = "placement" if not valid else "baseline_spread" if spread > MAX_BASELINE_SPREAD else "matched"
    retained = detail["rate_lower"] / (sum(rates) / 2) if reason == "matched" else None
    detail.update(
        baseline_ns=[first["ns"], last["ns"]], baseline_spread=spread, reason=reason, retention_lower=retained
    )
    values[f"{role}.{i}.job-dual.retained"] = retained


def joint_events(record, role, proof):
    """Only complete, independently bounded events contribute to this distribution."""
    ticks = {r: reply["ticks"] for r, reply in record["replies"].items()}
    offsets = {r: _bounds(record["clocks"][r], t[0], t[-1]) for r, t in ticks.items()}
    start = max(t[0] + offsets[r][1] for r, t in ticks.items())
    stop = min(t[-1] + offsets[r][0] for r, t in ticks.items())
    lo, hi = offsets[role]
    seq = ticks[role]
    rows = record["replies"][role]["events"]
    selected = [
        row for row, a, b in zip(rows, seq[:-1], seq[1:], strict=True) if a + lo >= start and b + hi <= stop
    ]
    if len(selected) != proof["roles"][role]["complete_steps"] or len(selected) < 2:
        raise ValueError("unmatched event progress")
    return dict(**distribution([r[0] for r in selected]), missed=sum(r[1] for r in selected))


def decode(slot, raw):
    s = raw["session"]
    if (
        s["plan"] != phases(slot)
        or s["before"] != raw["snapshot"]
        or not s["barrier"]
        or s["binary"] != slot["artifact"]["components"]["field_probe"]
        or s["budget_s"] != slot["timeout_s"]
    ):
        raise ValueError("unbound field protocol")
    for k in ("before", "after"):
        check_env(s["environment_" + k])
    if slot["case_id"].endswith(".tcp") and s["data_link"] != slot["artifact"]["components"]["data_link"]:
        raise ValueError("unbound TCP pair")
    scores = paired(s)
    result = {}
    end_release = None
    for i, (phase, record, score) in enumerate(zip(s["plan"], s["receipts"], scores, strict=True)):
        if phase["observe"]:
            for k in ("before", "after"):
                check_env(record["environment_" + k])
                if not record["placement_" + k]:
                    raise ValueError("missing task group")
        for role, reply in record["replies"].items():
            point = score["roles"][role]
            point["participants"] = participants(reply, s["receivers"][role])
            if not phase["observe"]:
                continue
            name = phase["name"]
            ticks = reply["ticks"]
            lo, hi = _bounds(record["clocks"][role], ticks[0], ticks[-1])
            if name.startswith("free-peer"):
                end_release = (ticks[-1] + lo, ticks[-1] + hi)
            if name.startswith("recover"):
                point["since_release_ns"] = [ticks[0] + lo - end_release[1], ticks[0] + hi - end_release[0]]
            key = f"{role}.{i}.{name}."
            proof = score.get("overlap")
            ok = not proof or proof["eligible"]
            result[key + "elapsed"] = point["ns"] if ok else None
            if "median_ns" in point:
                if reply.get("progress_version") != 2:
                    raise ValueError("no exchange boundaries")
                result[key + "median"] = point["median_ns"] if ok else None
                if proof and ok:
                    point["joint"] = joint_events(record, role, proof)
                if proof and slot["case_id"].endswith(".wake-peer"):
                    joint = point.get("joint", {})
                    result[key + "joint_count"] = joint.get("n")
                    result[key + "joint_median"] = joint.get("median")
                    result[key + "joint_p99"] = joint.get("p99")
                if reply["b"] >= 500:
                    result[key + "p99"] = point["p99_ns"] if ok else None
            if proof:
                detail = proof["roles"][role] if ok else {}
                result[key + "common_rate"] = detail.get("rate_lower")
                if name.endswith("-dual"):
                    result[key + "retained"] = detail.get("retention_lower")
    if slot["case_id"].endswith((".bracket", ".bookend")):
        for role in ("host", "guest"):
            bracket(result, scores, role)
    return result, scores
