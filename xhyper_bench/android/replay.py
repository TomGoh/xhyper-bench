"""Recompute Android values from the measured operation, independently of exported point rows."""
from pathlib import Path
from collections import defaultdict

from ..files import digest, encoded, read_json
from ..workloads import coexistence, probes
from . import campaign, design, topology, accounting


def verify_placement(slot, raw, device):
    """Check attribution separately from the probe's own logical CPU."""
    placement = topology.placement(slot, raw)
    if placement != raw["placement"]:
        raise ValueError("placement_mismatch")
    if "guest" not in raw["snapshot"]["nodes"]:
        return
    allowed = campaign.policy(slot)["conditions"]["effective_cpus"]
    a, b = raw["threads_before"], raw["threads_after"]
    if set(a) != set(b) or set(a) != {str(i) for i in range(len(allowed))}:
        raise ValueError("vcpu_set")
    for i, cpus in enumerate(allowed):
        left, right = a[str(i)], b[str(i)]
        if (left["allowed"] != cpus or right["allowed"] != cpus
                or any(left[k] != right[k] for k in ("tid", "start"))):
            raise ValueError("vcpu_identity")
    vcpu = str(raw["guest"]["cpu"])
    left, right = a[vcpu], b[vcpu]
    if (placement.get("migration_delta") != 0 or left["last"] != right["last"]
            or (device and not 0 <= left["runtime_ns"] < right["runtime_ns"])):
        raise ValueError("vcpu_migration_or_missing_runtime")


def measure(directory, slot, attempt, op):
    aid = attempt["attempt_id"]
    path = f"attempts/{aid}/raw/measurement.json"
    raw = read_json(Path(directory)/path)
    role, other, mode = design.roles(slot)
    name, params = design.workload(slot)
    state = raw["snapshot"]
    if (not attempt["completed"] or attempt["cleanup_state"] != "verified"
            or raw["operation_id"] != op["operation_id"] or raw["payload_sha256"] != op["payload_sha256"]
            or raw["executor"] != slot["executor_sha256"] or state != raw["after"]
            or state["target"] != slot["target_id"] or state["components"] != slot["artifact"]["components"]
            or digest(encoded(state["components"])) != slot["artifact"]["sha256"]
            or state["nodes"]["host"]["boot"] != attempt["host_boot_id"]):
        raise ValueError("operation_identity")
    p = slot["parameters"]
    expected = {role: ["measure", *probes.invocation(name, params)[1:]]}
    if mode != "absent":
        expected[other] = [mode, str(p["peer_cpu"]), str(p["peer_mib"])]
        if (state["nodes"]["guest"]["boot"] != attempt["guest_instance_id"]
                or raw["peer"]["start"] != raw["ready"]):
            raise ValueError("guest_instance")
    if set(expected) != set(state["nodes"]):
        raise ValueError("unexpected_receiver")
    for key, args in expected.items():
        node = raw[key]
        token = digest(encoded([op["operation_id"], op["payload_sha256"], key, args]))
        if (node["args"] != args or node["token"] != token or node["exit"] != 0
                or node["boot"] != state["nodes"][key]["boot"]):
            raise ValueError("foreign_receiver")
        if "baseline" in p or "cpu" in node:
            cpu = p["cpu" if key == role else "peer_cpu"]
            first, last = node["migrations"]
            if node["cpu"] != cpu or node["last_cpu"] != cpu or first != last:
                raise ValueError("probe_migration")
    if "bracket_before" in raw or "vcpu_accounting" in state["components"]:
        accounting.verify(raw)
        if raw["placement"] != topology.placement(slot, raw):
            raise ValueError("placement_mismatch")
        if state["nodes"]["guest"]["runtime"]["work_disk"] != state["components"]["work_disk"]:
            raise ValueError("guest_disk_mismatch")
    if "baseline" in p:
        verify_placement(slot, raw, campaign.policy(slot)["kind"] == "device")
        for phase in ("before", "after"):
            campaign.check(slot, raw["conditions_"+phase], state)
        if raw["conditions_before"]["cold_record_sha256"] != raw["conditions_after"]["cold_record_sha256"]:
            raise ValueError("changed_boot_proof")
    if coexistence.object_json(raw["output"])["page_size"] != state["nodes"][role]["page_bytes"]:
        raise ValueError("page_size")
    if name in probes.DIAGNOSTICS:
        result = (coexistence.migration_result(raw, params) if name == probes.MOVE
                  else coexistence.pin_result(raw, name, params))
        if result != raw["diagnostic"] or not result["api_completed"]:
            raise ValueError("diagnostic_mismatch")
        values = {name+".roundtrip_ns":result["elapsed_ns"]}
    else:
        evidence = []
        values, points = coexistence.evaluate(raw, name, params, role, mode,
                                               p["peer_cpu"], p["peer_mib"], evidence=evidence)
        if points != raw["progress_per_window"] or ("windows" in raw and evidence != raw["windows"]):
            raise ValueError("progress_mismatch")
    if "baseline" in p and campaign.policy(slot)["kind"] == "device":
        if any(-1 in raw[key]["migrations"] for key in expected):
            raise ValueError("unverified_migrations")
    return path, values, raw


def audit(snapshot, directory):
    invalid = defaultdict(list)
    slots = {s["slot_id"]: s for s in snapshot["slots"]}
    ops = {op["attempt_id"]:op for op in snapshot["operations"]}
    attempts = {a["attempt_id"]:a for a in snapshot["attempts"]}
    conflicts = campaign.conflicts(snapshot)
    checks = defaultdict(list)
    for c in snapshot.get("checks", ()):
        checks[c["attempt_id"]].append(c)
    cache = {}
    for row in snapshot["metrics"]:
        aid, key = row["attempt_id"], row["metric_id"]
        slot = slots[attempts[aid]["slot_id"]]
        if slot["adapter"] != "android":
            continue
        if aid in conflicts:
            invalid[aid,key].append("cold_boot_reused_or_split")
        if aid not in cache:
            try:
                cache[aid] = measure(directory, slot, attempts[aid], ops[aid])
            except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError, AttributeError):
                cache[aid] = None
        if cache[aid] is None:
            invalid[aid,key].append("invalid_raw_evidence")
            continue
        path, values, raw = cache[aid]
        role, other, mode = design.roles(slot)
        if "baseline" in slot["parameters"]:
            facts = dict(raw["snapshot"]["facts"])
            facts["worker.executor"] = raw["executor"]
            if other+".mode" in slot["variant_conditions"]:
                facts[other+".mode"] = mode
            for name, value in facts.items():
                matches = [c for c in checks[aid] if c["key"] == name and not c.get("metric_id")]
                if len(matches) != 1 or matches[0]["status"] != "verified" or encoded(matches[0]["value"]) != encoded(value):
                    invalid[aid,key].append("raw_check_mismatch")
                    break
            clock = slot["metrics"].get(key, {}).get("clock_type", "")
            if row["clock_domain"] != clock+"@"+raw[role]["boot"]:
                invalid[aid,key].append("clock_domain_mismatch")
        if (key not in values or path not in row["evidence_refs"] or encoded(values[key]) != encoded(row["value"])
                or row.get("operation_id") != ops[aid]["operation_id"]):
            invalid[aid,key].append("metric_replay_mismatch")
    return invalid
