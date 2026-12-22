"""Freeze one-factor cold-boot campaigns and check the actual environment at both ends."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import random
from uuid import UUID

from ..files import digest, encoded, read_json
from ..planning import PlanError
from ..reporting.admission import environment, sha, commit_matches
from ..workloads import coexistence, probes
from . import design
from .experiment import experiment


def generate(inventory, target, builds, scene, policy, cases, *, seed, boots=3, rounds=2):
    """Blocks correspond to cold-boot cohorts. Repeat instances stay inside each state."""
    if boots < 3 or rounds < 2 or not cases:
        raise PlanError("at least three cohorts and two within-boot repetitions")
    if scene == design.CROSS and len(builds) != 3:
        raise PlanError("three builds required")
    if scene in (design.SECONDARY, design.COEXIST, design.RESIDENT) and len(builds) != 1:
        raise PlanError("reverse and single-build controls are separate plans")
    author = experiment(inventory, target, builds, scene, blocks=1, seed=seed)
    if policy["kind"] == "fixture" or any("host."+case["workload"] in probes.DIAGNOSTICS for case in cases):
        author["analysis_set"] = "diagnostic"
    author["independent_unit"] = "host_boot"
    rng = random.Random(seed)
    author["blocks"] = []
    for i in range(boots):
        order = []
        offset = i % len(builds)
        for version in builds[offset:] + builds[:offset]:
            names = [k for k, v in author["variants"].items() if v["artifact_set"] == version]
            rng.shuffle(names)
            order.extend(names)
        author["blocks"].append(dict(block_id=f"cold{i+1}", variant_order=order))
    author["cases"] = []
    for i in range(rounds):
        for case in cases:
            selected = experiment(inventory, target, builds, scene, workload=case["workload"],
                                  parameters=case.get("parameters"), seed=seed)["cases"][0]
            selected["instance_id"] = f'{selected["case_id"]}.r{i+1}'
            selected["parameters"] = dict(selected["parameters"], baseline=encoded(policy).decode())
            author["cases"].append(selected)
    return author


def policy(slot):
    return coexistence.object_json(slot["parameters"]["baseline"])


def check_plan(plan):
    slots = plan["slots"]
    controls = {s["parameters"].get("baseline") for s in slots}
    if controls == {None}:
        return
    if plan.get("independent_unit") != "host_boot":
        raise PlanError("cold controls require independent host boots")
    if len(controls) != 1 or None in controls:
        raise PlanError("mixed condition protocols")
    p = policy(slots[0])
    if p.get("kind") not in ("fixture", "device") or not p.get("batch_id"):
        raise PlanError("unknown campaign provenance")
    if p["kind"] == "fixture" and plan["analysis_set"] != "diagnostic":
        raise PlanError("fixtures cannot be primary")
    if not sha(p.get("calibration_sha256")):
        raise PlanError("freeze the calibration evidence")
    if p["kind"] == "device":
        if not sha(p.get("release_manifest_sha256")):
            raise PlanError("missing trusted release manifest")
        if any(s.get("missing_capabilities") for s in slots):
            raise PlanError("unsupported device workload")
        if len({s["block_id"] for s in slots}) < 3:
            raise PlanError("missing independent cohorts")
    for s in slots:
        a = s["artifact"]
        k = a.get("commits", {}).get("kernel")
        if not k or p["images"].get(k) != {f:a["components"][f] for f in design.VARIABLE}:
            raise PlanError("version and boot binding")
        if not commit_matches(p["releases"].get(k), k):
            raise PlanError("missing or mismatched kernel release")
        fixed = {k:v for k,v in a["components"].items() if k not in design.VARIABLE}
        if fixed != p["conditions"]["components"] or s["target_id"] != p["conditions"]["device"]:
            raise PlanError("campaign changed components or target")
        frontend = p["conditions"]["frontend_group"]
        if ("guest" in s["profiles"]) != (frontend != "host_only"):
            raise PlanError("frontend and role mismatch")
        if frontend in ("standalone_ohviewer", "system_vmlauncher"):
            if s["profiles"]["guest"]["id"] != "guest.openharmony" or not sha(fixed.get("frontend_apk")):
                raise PlanError("missing full-system identity")
        elif frontend == "headless_minimal_linux" and s["profiles"]["guest"]["id"] == "guest.openharmony":
            raise PlanError("minimal guest cannot claim OpenHarmony")


def check(slot, state, snapshot):
    """Check a self-contained launch attestation against independently measured kernel and conditions."""
    p = policy(slot)
    expected = p["conditions"]
    host = snapshot["nodes"]["host"]
    commit = slot["artifact"]["commits"]["kernel"]
    issues = environment(expected, state)
    if (not commit_matches(state.get("release"), commit) or state["boot_id"] != host["boot"]
            or state["boot_sha256"] != slot["artifact"]["components"]["boot"]
            or state["boot_id"] != str(UUID(state["boot_id"]))
            or state["release"] != p["releases"][commit] or state["kind"] != p["kind"]):
        issues.append("runtime_identity")
    if (snapshot["target"] != expected["device"] or state["online"] != host["online"]
            or state["topology"] != snapshot["facts"]["host.layout"]
            or state["system"] != snapshot["components"]["system"]):
        issues.append("runtime_layout")
    if (state["block_id"] != slot["block_id"] or state["batch_id"] != p["batch_id"]
            or state["kernel"] != commit or state["boot_id"] != state["attested_boot_id"]):
        issues.append("cold_block_mismatch")
    verify_receipts(slot, state)
    if "guest" in snapshot["nodes"]:
        guest = snapshot["nodes"]["guest"]
        if (state.get("guest_instance") != guest["boot"] or state.get("vcpu_count") != guest["vcpus"]
                or state.get("vcpu_allowed") != expected["effective_cpus"]):
            issues.append("vcpu_binding")
    if issues:
        raise ValueError(",".join(issues))


def verify_receipts(slot, state):
    """Replay the exact public launch inputs, without resolving live host paths."""
    config = policy(slot)
    receipts = state["receipts"]
    if digest(receipts["cold_record"].encode()) != state["cold_record_sha256"]:
        raise ValueError("missing independent cold boot proof")
    cold = coexistence.object_json(receipts["cold_record"])
    if (cold["boot_id"] != state["boot_id"] or
            any(cold[k] != state[k] for k in ("block_id", "batch_id", "kernel", "cold_boot", "kind"))):
        raise ValueError("cold record identity")
    if config["kind"] == "device":
        for key in ("release_manifest", "calibration"):
            if digest(receipts[key].encode()) != config[key+"_sha256"]:
                raise ValueError("changed " + key)
        manifest = coexistence.object_json(receipts["release_manifest"])
        if any(manifest[k] != config[k] for k in ("images", "conditions", "releases")):
            raise ValueError("unbound release")
        calibration = coexistence.object_json(receipts["calibration"])
        if calibration["batch_id"] != config["batch_id"] or calibration["source"] != "device_measured":
            raise ValueError("wrong calibration")
        case = dict(case_id=slot["case_id"], parameters={k:v for k,v in slot["parameters"].items() if k!="baseline"})
        if case not in calibration["verified_cases"]:
            raise ValueError("unverified parameters")


def capture(device, slot, snapshot):
    """Read software state only. The launch record supplies independently captured external controls."""
    launch = read_json(Path(device.config["launch_record"]))
    state = dict(launch["conditions"])
    config = policy(slot)
    # Public receipts only. Do not copy the private launch configuration.
    keys = ["cold_record"]
    if config["kind"] == "device":
        keys += ["release_manifest", "calibration"]
    state["receipts"] = {key: Path(device.config[key]).read_bytes().decode() for key in keys}
    cold = coexistence.object_json(state["receipts"]["cold_record"])
    for key in ("block_id", "batch_id", "kernel", "cold_boot", "kind"):
        state[key] = cold[key]
    state["attested_boot_id"] = cold["boot_id"]
    fields = device.read("host", """set -eu
uname -r
cat /proc/sys/kernel/random/boot_id /proc/sys/kernel/tainted
wc -l < /proc/modules
cut -d. -f1 /proc/uptime
cat /sys/kernel/mm/transparent_hugepage/enabled /sys/kernel/mm/transparent_hugepage/shmem_enabled
dumpsys battery | awk '/temperature:/ {print $2; exit}'
settings get global stay_on_while_plugged_in
dumpsys battery | awk '/AC powered:|USB powered:|Wireless powered:/ {if ($NF=="true") print $1}'
dumpsys power | awk '/mWakefulness=/ {split($1,a,"=");print a[2];exit}'
""")
    release, boot, taint, modules, uptime, anon, shmem, temperature, stay, *power, screen = fields
    if int(modules) != 0:
        raise ValueError("loaded modules")
    state.update(release=release, boot_id=boot, taint=int(taint), modules=[], uptime_s=int(uptime),
                 thp=[anon, shmem], temperature_mc=int(temperature)*100, stay_on=int(stay),
                 power="+".join(sorted(power)) or "battery", screen=screen)
    if "guest" in snapshot["nodes"]:
        threads = device.threads(snapshot)
        if set(threads) != {str(i) for i in range(snapshot["nodes"]["guest"]["vcpus"])}:
            raise ValueError("incomplete vCPU attribution")
        state["vcpu_allowed"] = [threads[str(i)]["allowed"] for i in range(len(threads))]
    check(slot, state, snapshot)
    return state


def conflicts(snap):
    """Same boot within a treatment is repeated work. Across cohorts it invalidates both claims."""
    slots = {s["slot_id"]: s for s in snap["slots"]}
    units = defaultdict(set)
    births = defaultdict(set)
    by_attempt = {}
    for a in snap["attempts"]:
        s = slots[a["slot_id"]]
        if "baseline" not in s["parameters"] or not a.get("host_boot_id"):
            continue
        group = s["block_id"], s["artifact"]["sha256"]
        unit = s["target_id"], a["host_boot_id"]
        units[group].add(unit)
        births[unit].add(group)
        by_attempt[a["attempt_id"]] = (group, unit)
    return {aid for aid, (group, unit) in by_attempt.items()
            if len(births[unit]) != 1 or len(units[group]) != 1}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("spec", type=Path)
    args = parser.parse_args()
    print(json.dumps(generate(read_json(args.inventory), **read_json(args.spec)), indent=2))


if __name__ == "__main__":
    main()
