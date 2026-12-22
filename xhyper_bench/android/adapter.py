"""以现有引擎调度 Android 探针。仅使用已部署、经核验的成品，换版和创建 VM 留给部署方。

不跨格保留会话。断线恢复仅对账已登记的节点，无法确认退出时不释放设备。
"""
from pathlib import Path
import subprocess

from ..files import digest, encoded, read_json
from ..workloads import coexistence, probes
from . import design, stream, topology, campaign, accounting
from .device import Device


def code_identity():
    files = [*sorted(Path(__file__).parent.glob("*.py")), Path(coexistence.__file__), Path(probes.__file__)]
    return digest(encoded([(p.name, digest(p.read_bytes())) for p in files]))


def _identity(snapshot):
    active = dict(snapshot["components"])
    if "guest" not in snapshot["nodes"]:
        for key in (*design.GUEST, "guest_hash_tool"):
            active.pop(key, None)
    ids = dict(actual_target_id=snapshot["target"], actual_artifact_components=active,
               actual_artifact_sha256=digest(encoded(snapshot["components"])),
               host_boot_id=snapshot["nodes"]["host"]["boot"])
    if "guest" in snapshot["nodes"]:
        ids["guest_instance_id"] = snapshot["nodes"]["guest"]["boot"]
    return ids


def _observations(slot, raw, values):
    role, other, mode = design.roles(slot)
    facts = dict(raw["snapshot"]["facts"])
    facts["worker.executor"] = raw["executor"]
    if other + ".mode" in slot["variant_conditions"]:
        facts[other + ".mode"] = raw["peer"]["mode"] if mode != "absent" else "absent"
    checks = [dict(key=k, value=v, status="verified", evidence_refs=["measurement.json"])
              for k, v in facts.items()]
    metrics = []
    if values.keys() != slot["metrics"].keys():
        raise ValueError("incomplete metric set")
    for key, value in values.items():
        spec = slot["metrics"][key]
        verified = value is not None
        if role + ".window_verified" in spec.get("required_conditions", ()):
            checks.append(dict(key=role + ".window_verified", metric_id=key, value=verified,
                               status="verified" if verified else "unknown", evidence_refs=["measurement.json"]))
        metrics.append(dict(metric_id=key, role=role, metric_version=spec["metric_version"], unit=spec["unit"],
                            value=value, lower=None, upper=None, observation_kind="point" if verified else "unknown",
                            coverage="complete" if verified else "partial",
                            clock_domain=spec["clock_type"]+"@"+raw[role]["boot"],
                            reason_code="observed" if verified else "unverified_window", evidence_refs=["measurement.json"]))
    return dict(checks=checks, metrics=metrics)


class AndroidAdapter:
    stage_timeouts = dict(queue_s=70, probe_s=70, preset_s=70, collect_s=10, cleanup_s=60)
    validate_plan = staticmethod(design.validate_plan)

    def __init__(self, configs):
        self.configs = configs
        self.executor_sha256 = code_identity()
        self.checkpoint = None
        self.raw = None

    def device(self, slot):
        return Device(self.configs[slot["target_id"]])

    def set_checkpoint(self, fn):
        self.checkpoint = fn

    def probe(self, slot):
        if slot["missing_capabilities"]:
            return dict(ready=False, reason_code="missing_capabilities")
        if slot.get("executor_sha256") != self.executor_sha256 or code_identity() != self.executor_sha256:
            return dict(ready=False, reason_code="executor_mismatch")
        try:
            device = self.device(slot)
            snapshot = device.snapshot(slot)
            if "baseline" in slot["parameters"]:
                campaign.capture(device, slot, snapshot)
            return dict(ready=True, snapshot=snapshot, **_identity(snapshot))
        except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
            return dict(ready=False, reason_code="deployment_unconfirmed")

    def wait_for_capacity(self, slot):
        return self.probe(slot)["ready"]

    def apply_preset(self, operation, before):
        fresh = self.probe(operation["slot"])
        if not fresh["ready"] or fresh != before:
            return dict(ready=False, reason_code="deployment_changed")
        return fresh

    def run_case(self, operation, state):
        slot = operation["slot"]
        snapshot = state["snapshot"]
        raw = self.raw = dict(operation_id=operation["operation_id"], payload_sha256=operation["payload_sha256"],
                              executor=code_identity(), snapshot=snapshot)
        if raw["executor"] != slot["executor_sha256"]:
            raise ValueError("executor drift")
        device = self.device(slot)
        if "baseline" in slot["parameters"]:
            raw["conditions_before"] = campaign.capture(device, slot, snapshot)
        raw["counters_before"] = device.telemetry()
        detailed = slot["profiles"].get("guest", {}).get("id") == "guest.v10"
        if detailed:
            ram = read_json(Path(device.config["launch_record"]))["guest"]["configuration"]["ram_mib"]
            raw["environment_before"] = accounting.environment(device, snapshot, ram)
        else:
            raw["threads_before"] = device.threads(snapshot)
        stream.measure(device, operation, snapshot, self.checkpoint, raw)
        if detailed:
            raw["environment_after"] = accounting.environment(device, snapshot, ram)
            raw["thread_deltas"] = accounting.delta(raw["bracket_before"],raw["bracket_after"])
        else:
            raw["threads_after"] = device.threads(snapshot)
        raw["placement"] = topology.placement(slot, raw)
        raw["counters_after"] = device.telemetry()
        raw["after"] = device.snapshot(slot)
        if "baseline" in slot["parameters"]:
            raw["conditions_after"] = campaign.capture(device, slot, raw["after"])
        outcome = dict(completed=False, start_state="confirmed", observation_end="interrupted",
                       target_state="exited", target_exit=0, **_identity(snapshot))
        if raw["after"] != snapshot:
            return dict(outcome, reason_code="deployment_changed")
        role, _, mode = design.roles(slot)
        name, params = design.workload(slot)
        try:
            if coexistence.object_json(raw["output"])["page_size"] != snapshot["nodes"][role]["page_bytes"]:
                raise ValueError("wrong page size")
            if name in probes.DIAGNOSTICS:
                result = raw["diagnostic"] = (coexistence.migration_result(raw, params) if name == probes.MOVE
                                              else coexistence.pin_result(raw, name, params))
                if not result["api_completed"]:
                    return dict(outcome, reason_code=result["status"], observation_end="target_exit")
                values = {name + ".roundtrip_ns": result["elapsed_ns"]}
            else:
                raw["windows"] = []
                values, counts = coexistence.evaluate(
                    raw, name, params, role, mode, slot["parameters"]["peer_cpu"], slot["parameters"]["peer_mib"],
                    evidence=raw["windows"])
                raw["progress_per_window"] = counts
            outcome.update(_observations(slot, raw, values))
        except (ValueError, KeyError, TypeError, IndexError):
            return dict(outcome, reason_code="unverified_measurement")
        reason = "partial_measurement" if None in values.values() else "observed"
        outcome.update(completed=True, observation_end="endpoint", reason_code=reason)
        return outcome

    def collect(self, operation, run_result, preset_state):
        if self.raw and self.raw["operation_id"] == operation["operation_id"]:
            return dict(evidence={"measurement.json":encoded(self.raw)})
        return {}

    def cleanup_and_restore(self, operation, preset_state, run_result):
        nodes = (preset_state or {}).get("receivers", {})
        if not nodes:
            return dict(cleanup_state="not_needed")
        device = self.device(operation["slot"])
        for role, node in nodes.items():
            if not device.gone(role, node["boot"], node["pid"]):
                return dict(cleanup_state="held_unknown")
        return dict(cleanup_state="verified", evidence={"released.json":encoded(nodes)})
