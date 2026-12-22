"""A diagnostic adapter dispatched by the normal plan, checkpoint and recovery engine."""

from pathlib import Path
import time
import subprocess

from ..android.adapter import AndroidAdapter, _identity, _observations, code_identity
from ..files import read_json, encoded, digest
from ..planning import PlanError
from ..resident_tools import SCENE
from ..workloads import field
from .. import field_session
from ..reporting import field as field_report, field_environment
from . import runner, evidence, catalog

ADAPTER = "resident-suite"


def executor():
    files = sorted(Path(__file__).parent.glob("*.py")) + [
        Path(m.__file__) for m in (field, field_session, field_report, field_environment)
    ]
    return digest(encoded([code_identity(), *[digest(p.read_bytes()) for p in files]]))


def decode(slot, raw):
    if slot["case_id"].startswith("field."):
        return evidence.decode(slot, raw)
    from . import external

    return external.decode(slot, raw)


class Adapter(AndroidAdapter):
    def __init__(self, configs):
        super().__init__(configs)
        self.executor_sha256 = executor()

    @staticmethod
    def validate_plan(plan):
        if (
            plan["analysis_set"] != "diagnostic"
            or plan["scenario"] != SCENE
            or plan["max_attempts_per_slot"] != 1
        ):
            raise PlanError("resident suite requires a single diagnostic attempt")
        for slot in plan["slots"]:
            if slot["adapter"] != ADAPTER:
                continue
            if (
                slot["profiles"]["guest"]["id"] != "guest.v10"
                or slot["profiles"]["host"]["id"] != "android.n80"
                or not 60 <= slot["timeout_s"] <= 360
            ):
                raise PlanError("unverified pair or time budget")
            if (
                slot["case_id"].endswith((".tcp", ".iperf3", ".netperf"))
                and "data_link" not in slot["artifact"]["components"]
            ):
                raise PlanError("dedicated data route binding required")
            if slot["case_id"].startswith("field."):
                catalog.phases(slot)
                if slot["case_id"].endswith(".compute") and slot["parameters"]["cpu"] > 4:
                    raise PlanError("worker outside CPU range")

    def probe(self, slot):
        if slot["missing_capabilities"] or executor() != slot["executor_sha256"]:
            return dict(ready=False, reason_code="missing_capabilities")
        try:
            device = self.device(slot)
            if time.time() + slot["timeout_s"] + 90 >= device.config["stop_epoch"]:
                raise ValueError("expired lease")
            snapshot = device.snapshot(slot)
            return dict(ready=True, snapshot=snapshot, **_identity(snapshot))
        except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError):
            return dict(ready=False, reason_code="deployment_unconfirmed")

    def cleanup_and_restore(self, operation, preset_state, run_result):
        pending = (preset_state or {}).get("opening", {})
        if set(pending) - set((preset_state or {}).get("receivers", {})):
            # Never release on the strength of a lost HELLO. Only after the
            # remote watchdog has elapsed, recheck the boot and executable.
            device = self.device(operation["slot"])
            for role in set(pending) - set(preset_state.get("receivers", {})):
                wait = pending[role]
                if time.time() <= wait["until"]:
                    return dict(cleanup_state="held_unknown")
                from ..android.device import _path

                path = _path(str(Path(device.executable(role)).parent / "xhb-field"))
                rows = device.read(
                    role,
                    "cat /proc/sys/kernel/random/boot_id; "
                    "for e in /proc/[0-9]*/exe; do "
                    'if [ "$(readlink "$e" || :)" = ' + path + " ];then echo active;fi; done",
                )
                if rows != [wait["boot"]]:
                    return dict(cleanup_state="held_unknown")
        result = super().cleanup_and_restore(operation, preset_state, run_result)
        if (preset_state or {}).get("scratch") and result["cleanup_state"] == "verified":
            from .external import scratch

            device = self.device(operation["slot"])
            for role in preset_state["receivers"]:
                path = scratch(device, role, operation["operation_id"])
                if device.read(role, "test ! -e " + path + " && echo absent") != ["absent"]:
                    return dict(cleanup_state="held_unknown")
        return result

    def run_case(self, operation, state):
        slot = operation["slot"]
        snapshot = state["snapshot"]
        device = self.device(slot)
        raw = self.raw = dict(
            operation_id=operation["operation_id"],
            payload_sha256=operation["payload_sha256"],
            executor=executor(),
            snapshot=snapshot,
            peer=dict(mode="resident"),
        )
        if raw["executor"] != slot["executor_sha256"]:
            raise ValueError("executor changed")
        for role in field.ROLES:
            raw[role] = dict(boot=snapshot["nodes"][role]["boot"])
        if slot["case_id"].startswith("field."):
            runner.run(self, device, slot, snapshot, raw)
        else:
            from . import external

            external.run(self, device, slot, snapshot, raw)
        values, _ = decode(slot, raw)
        obs = _observations(slot, raw, values)
        for item in obs["metrics"]:
            spec = slot["metrics"][item["metric_id"]]
            item.update(role=spec["role"], clock_domain=spec["clock_type"] + "@" + raw[spec["role"]]["boot"])
        obs["checks"].append(
            dict(
                key=slot["roles"][0] + ".mode",
                value="resident",
                status="verified",
                evidence_refs=["measurement.json"],
            )
        )
        return dict(
            completed=True,
            start_state="confirmed",
            observation_end="endpoint",
            target_state="exited",
            target_exit=0,
            reason_code="partial_measurement" if None in values.values() else "observed",
            **obs,
            **_identity(snapshot),
        )


def register(registry, inventory):
    registry.adapters[ADAPTER] = Adapter((inventory or {}).get("android", {}))
    for key in catalog.catalog()["field"] + catalog.catalog()["external"]:
        kind, role, name = key.split(".", 2)
        roles = [role, "guest" if role == "host" else "host"]
        params = {
            k: dict(type="integer", minimum=0, maximum=7, default=v) for k, v in (("cpu", 2), ("peer_cpu", 5))
        }
        if kind == "field":
            params["policy"] = dict(type="integer", values=[0, 1], default=1)
            caps = {r: ["field-v2"] for r in roles}
            if name == "tcp":
                for r in roles:
                    caps[r].append("private-data-link")
            metrics = evidence.metrics(dict(case_id=key, parameters=dict(cpu=2, peer_cpu=5, policy=1)))
        else:
            from . import external

            caps, metrics = external.describe(role, name)
        registry.cases[key, 1] = dict(
            adapter=ADAPTER,
            roles=roles,
            scenarios=[SCENE],
            parameters=params,
            timeout_s=240,
            capabilities=caps,
            metrics=metrics,
        )


def checked(snap, root):
    slots = {s["slot_id"]: s for s in snap["slots"]}
    ops = {o["attempt_id"]: o for o in snap["operations"]}
    for a in snap["attempts"]:
        slot = slots[a["slot_id"]]
        if slot["adapter"] != ADAPTER or not a["completed"]:
            continue
        aid = a["attempt_id"]
        path = f"attempts/{aid}/raw/measurement.json"
        try:
            raw = read_json(Path(root) / path)
            released = read_json(Path(root) / path.replace("measurement.json", "released.json"))
            op = ops[aid]
            state = raw["snapshot"]
            if (
                raw["operation_id"] != op["operation_id"]
                or raw["payload_sha256"] != op["payload_sha256"]
                or raw["executor"] != slot["executor_sha256"]
                or state["target"] != slot["target_id"]
                or state["components"] != slot["artifact"]["components"]
                or a["cleanup_state"] != "verified"
                or a["host_boot_id"] != state["nodes"]["host"]["boot"]
                or a["guest_instance_id"] != state["nodes"]["guest"]["boot"]
            ):
                raise ValueError("unbound operation")
            receivers = raw["session"]["receivers"]
            if not receivers or set(receivers) != set(released):
                raise ValueError("missing release")
            for role, r in receivers.items():
                if released[role] != {k: r[k] for k in ("pid", "start_ticks", "boot")}:
                    raise ValueError("unbound receiver")
            values, report = decode(slot, raw)
            rows = [m for m in snap["metrics"] if m["attempt_id"] == aid]
            if len(rows) != len(values) or {m["metric_id"] for m in rows} != set(values):
                raise ValueError("incomplete outputs")
            for m in rows:
                if path not in m["evidence_refs"] or encoded(m["value"]) != encoded(values[m["metric_id"]]):
                    raise ValueError("altered metric")
            yield aid, slot["instance_id"], report
        except (KeyError, TypeError, IndexError, ValueError, OSError, OverflowError, AttributeError):
            yield aid, slot["instance_id"], None


def audit(snap, root):
    failed = {a for a, k, v in checked(snap, root) if v is None}
    return {
        (m["attempt_id"], m["metric_id"]): ["invalid_suite_receipt"]
        for m in snap["metrics"]
        if m["attempt_id"] in failed
    }
