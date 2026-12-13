"""QEMU 五阶段适配器。默认直接运行，工作机池只负责可选的派发和结果接回。"""
from pathlib import Path
from uuid import UUID

from .. import isolation
from ..files import digest, encoded, mkdir_durable, read_json
from ..planning.validation import descriptor_digest
from ..workloads import tools
from . import cases, dispatch
from .artifacts import bundle_identity, machine_id, sha256
from .profiles import placement

_FILES = ("console.log", "events.jsonl", "stdout.txt", "launch.json", "environment.json")


def _result_files(directory):
    return {name: directory / name for name in (*_FILES, "result.json")
            if (directory / name).is_file() and not (directory / name).is_symlink()}


def _verified_result(request, directory):
    """把归属校验提前到判定 completed 之前，任何缺证都不能生成成功成绩。"""
    result = read_json(directory / "result.json")
    artifact = request["slot"]["artifact"]
    for field, expected in (("operation_id", request["operation_id"]), ("payload_sha256", request["payload_sha256"]),
                            ("actual_target_id", request["worker_id"]), ("actual_artifact_sha256", artifact["sha256"]),
                            ("actual_artifact_components", artifact["components"])):
        if result.get(field) != expected:
            raise ValueError(f"foreign result: {field}")
    files = _result_files(directory)
    if (set(files) != set(_FILES) | {"result.json"}
            or result["evidence_sha256"] != {name: sha256(files[name]) for name in _FILES}):
        raise ValueError("missing or changed worker evidence")
    launch = read_json(files["launch.json"])
    if (launch["code_sha256"] != request["code_sha256"] or launch["worker_id"] != request["worker_id"]
            or launch["components"] != artifact["components"] or launch["placement"] != request["placement"]
            or launch["claim"]["cpus"] != request["cpus"] or launch["claim"]["mode"] != request["isolation"]
            or digest(encoded(launch["normalized"])) != artifact["components"]["launch"]):
        raise ValueError("worker launch differs from request")
    if not dispatch.executor_matches(request["slot"]):
        raise ValueError("controller code changed during run")
    if type(result["completed"]) is not bool:
        raise ValueError("invalid completion")
    if result["completed"]:
        facts = result["facts"]
        if (facts.get("host.driver.xhyper") is not True or not launch.get("kernel_release")
                or facts.get("host.kernel.release") != launch["kernel_release"]
                or facts.get("guest.mode") != "absent" and facts.get("guest.kernel.release") != launch["kernel_release"]):
            raise ValueError("unverified running kernel or driver")
    return result


def _measurements(slot, result, directory):
    name = slot["case_id"]
    provider = cases.PROVIDERS.get(name)
    if provider:
        kwargs = {"elapsed_ns": result["facts"].get("workload.elapsed_ns")} if provider is tools else {}
        values = provider.parse(name, slot["parameters"], (directory / "stdout.txt").read_text(), **kwargs)
    else:
        values = result["values"]
    if values.keys() != slot["metrics"].keys():
        raise ValueError("incomplete workload output")
    rows = []
    for key, definition in slot["metrics"].items():
        worker_time = definition["role"] == "worker"
        fields = {f: definition[f] for f in ("unit", "role", "metric_version", "start_event", "end_event")
                  if f in definition}
        clock = definition.get("clock_type", "host.count" if name == "host.resources" else "host.monotonic")
        domain = "worker.monotonic@" + result["operation_id"] if worker_time else clock + "@" + result["host_boot_id"]
        rows.append(dict(fields, metric_id=key, value=values[key], lower=None, upper=None,
                         observation_kind="point", coverage="complete", reason_code="observed",
                         clock_domain=domain, evidence_refs=["events.jsonl", "console.log", "result.json"]
                         + (["stdout.txt"] if provider or name == "host.vm.lifecycle" else [])))
    return rows


def _checks(slot, result, directory):
    components = result["actual_artifact_components"]
    facts = result["facts"]
    assessment = read_json(directory / "environment.json")["assessment"]
    launch = read_json(directory / "launch.json")
    diagnostics = slot.get("analysis_set") == "diagnostic"
    issues = assessment["issues"]
    unknown = set(assessment["unknown"]) - {"temperature_mc", "frequency_khz", "virtualization"}
    checks = []

    def check(key, value, source, status="verified"):
        checks.append(dict(key=key, value=value, status=status, evidence_refs=[source]))

    for key, part in (("worker.qemu.sha256", "qemu"), ("worker.launch", "launch"),
                      ("host.kernel.identity", "host_kernel"), ("host.initrd.sha256", "host_initrd"),
                      ("manager.sha256", "manager"), ("xhyper.image.sha256", "image")):
        check(key, components[part], "launch.json")
    check("worker.executor", launch["code_sha256"], "launch.json")
    check("worker.qemu.accel", launch["normalized"][-1], "launch.json")
    check("worker.environment", assessment["fingerprint"], "environment.json",
          "mismatch" if issues else "unknown" if unknown and not diagnostics else "verified")
    check("worker.isolation", launch["claim"]["mode"], "launch.json")
    check("worker.placement", launch["placement"], "launch.json")
    if "guest.kernel.release" in facts:
        check("guest.kernel.release", facts["guest.kernel.release"], "result.json")
    for key in ("guest.mode", "host.driver.xhyper", "host.kernel.release", "host.cpu.online_count", "worker.cpus"):
        check(key, facts.get(key), "result.json")
    return checks


class QemuAdapter:
    """一格一次冷启动。重连只清理原操作，不会发起第二次启动。"""

    manages_case_timeout = True
    executor_sha256 = dispatch.LOADED_SHA256

    def __init__(self, state_root, inventory):
        self.root = Path(state_root).resolve() / "qemu"
        self.inventory = inventory or {}
        self.config = self.inventory.get("qemu", {})
        self.runner = self.config.get("runner", "local")
        self.pool = None
        if self.runner == "pool":
            from .pool import PoolRunner
            self.pool = PoolRunner(self.config)
        elif self.runner != "local":
            raise ValueError("unsupported QEMU runner")
        self.checkpoint = None

    def set_checkpoint(self, fn):
        self.checkpoint = fn

    def validate_plan(self, plan):
        if dispatch.code_identity() != self.executor_sha256:
            raise ValueError("restart after changing executor code")
        cases.validate_plan(plan)
        for slot in plan["slots"]:
            settings = slot["profiles"]["worker"]["settings"]
            if settings.get("worker.placement", {}).get("value") != placement(self.config):
                raise ValueError("expected the inventory worker placement")

    def _dir(self, operation):
        return self.root / str(UUID(operation["operation_id"]))

    def _settings(self, slot):
        if slot["profiles"]["worker"]["settings"]["worker.placement"]["value"] != placement(self.config):
            raise ValueError("worker placement changed since planning")
        entry = self.inventory["artifact_sets"][slot["artifact"]["name"]]
        if self.pool:
            cpus = self.config["cpus"]
            if self.config.get("isolation", "exclusive") != "exclusive":
                raise ValueError("pool jobs require exclusive scheduling")
        else:
            cpus = dispatch.claim_for(self.config)["cpus"]
        return dict(bundle=entry["directory"], executable=self.config["executable"],
                    runner=self.runner, worker_id=slot["target_id"], cpus=cpus,
                    isolation=self.config.get("isolation", "exclusive"), placement=placement(self.config))

    def wait_for_capacity(self, slot):
        if self.pool:
            return self.pool.available(slot)
        if not self.config:
            return False
        claim = dispatch.claim_for(self.config)
        return isolation.available(claim) and not isolation.other_emulators(claim)

    def probe(self, slot):
        """检查本地文件和实际工作机。远端文件由工作机再次打开并核实。"""
        try:
            if not dispatch.executor_matches(slot):
                return dict(ready=False, reason_code="executor_mismatch")
            settings = self._settings(slot)
            if self.pool:
                ready = self.pool.available(slot)
                return dict(ready=ready, actual_target_id=slot["target_id"] if ready else None,
                            verification="pending_worker")
            target = machine_id(self.config)
            actual, _, _ = bundle_identity(Path(settings["bundle"]), settings["executable"])
            matches = actual == {k: slot["artifact"].get(k) for k in ("sha256", "components", "commits")}
            return dict(ready=matches and target == slot["target_id"], actual_target_id=target,
                        actual_artifact_sha256=actual["sha256"], actual_artifact_components=actual["components"])
        except (OSError, KeyError, TypeError, ValueError):
            return dict(ready=False, actual_target_id=None if self.pool else machine_id(self.config),
                        reason_code="invalid_qemu_inventory")

    def apply_preset(self, operation, before):
        slot = operation["slot"]
        if not before["ready"]:
            return dict(ready=False, reason_code=before.get("reason_code", "qemu_preflight_mismatch"))
        if not dispatch.executor_matches(slot):
            return dict(ready=False, reason_code="executor_mismatch")
        if descriptor_digest(cases.descriptor(slot["case_id"])) != slot["case_sha256"]:
            return dict(ready=False, reason_code="workload_definition_changed")
        settings = self._settings(slot)
        mkdir_durable(self._dir(operation))
        return dict(ready=True, runner=self.runner, settings_sha256=digest(encoded(settings)))

    def run_case(self, operation, state):
        slot = operation["slot"]
        settings = self._settings(slot)
        if digest(encoded(settings)) != state["settings_sha256"]:
            raise ValueError("execution settings changed")
        if not dispatch.executor_matches(slot):
            raise ValueError("executor changed before launch")
        request = dict(settings, operation_id=operation["operation_id"], payload_sha256=operation["payload_sha256"],
                       slot=slot, command=cases.command(slot), code_sha256=slot["executor_sha256"])
        directory = self._dir(operation)
        if self.pool:
            self.pool.run(request, directory, self.checkpoint)
        else:
            dispatch.execute(request, directory)
        result = _verified_result(request, directory)
        outcome = dict(completed=result["completed"], start_state="confirmed" if result.get("host_boot_id") else "unknown",
                       observation_end="endpoint" if result["completed"] else "deadline"
                       if result.get("reason_code") == "timeout" else "interrupted",
                       target_state="exited" if result["cleanup_state"] == "verified" else "unknown",
                       target_exit=None, **{k: result[k] for k in ("actual_target_id", "actual_artifact_sha256",
                       "actual_artifact_components", "host_boot_id", "guest_instance_id", "reason_code") if k in result})
        if result["completed"]:
            facts = result["facts"]
            mode = slot.get("variant_conditions", {}).get("guest.mode",
                    "lifecycle" if slot["case_id"] == "host.vm.lifecycle" else "absent")
            if (not result.get("host_boot_id") or facts["host.cpu.online_count"] != 2
                    or facts["guest.mode"] != mode or facts["worker.cpus"] != settings["cpus"]
                    or mode != "absent" and not result.get("guest_instance_id")):
                raise ValueError("unverified guest or host")
            outcome["checks"] = _checks(slot, result, directory)
            try:
                outcome["metrics"] = _measurements(slot, result, directory)
            except (KeyError, ValueError, TypeError, OverflowError):
                outcome.update(completed=False, observation_end="interrupted", reason_code="invalid_workload_output")
        return outcome

    def collect(self, operation, run_result, preset_state):
        return {"evidence": _result_files(self._dir(operation))}

    def cleanup_and_restore(self, operation, preset_state, run_result):
        state = preset_state or {}
        directory = self._dir(operation)
        if state.get("runner", self.runner) != self.runner:
            return {"cleanup_state": "held_unknown"}
        if self.pool:
            status = self.pool.cleanup(operation, state, directory)
        elif machine_id(self.config) != operation["slot"]["target_id"]:
            status = "held_unknown"
        else:
            status = dispatch.stop(directory, operation["operation_id"],
                                   operation["slot"].get("stage_timeouts", {}).get("stop_s", 5))
        return dict(cleanup_state=status, evidence=_result_files(directory)
                    if run_result is None and status == "verified" else {})
