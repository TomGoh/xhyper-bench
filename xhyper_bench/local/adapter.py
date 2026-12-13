"""把一次本地操作分为只读探测、预设、隔离执行、证据交接和恢复。"""
from copy import deepcopy
import math
import os
from pathlib import Path
import time
from uuid import UUID

from .. import isolation
from ..adapters import call_with_timeout, pause_stage_timeout
from ..extensions import load_extension
from ..files import digest, encoded, mkdir_durable, publish, read_json
from ..measurements import OPERATION_FIELDS, SLOT_FIELDS, validate_slot_owner
from .presets import PresetJournal, restore_environment, restore_settings, validate_prepare
from .supervisor import DEFAULT_STOP_S, kill_recorded_worker, run_isolated_case

_UNIT_FIELDS = ("host_boot_id", "guest_instance_id", "actual_artifact_components")
_PROBE_FIELDS = ("actual_target_id", "actual_artifact_sha256", "artifact_sha256", "capabilities",
                 "identity_issues", *_UNIT_FIELDS, *OPERATION_FIELDS, *SLOT_FIELDS)


def _settings(slot):
    return {
        key: spec
        for profile in slot.get("profiles", {}).values()
        for key, spec in profile.get("settings", {}).items()
    }


def _evaluate_profile(slot, facts):
    """按约束强度判定已读回和缺失的设置，保留同一份检查结果。"""
    settings = _settings(slot)
    hard, degraded, checks = [], [], []
    for key in sorted(facts.keys() | settings.keys()):
        value = facts.get(key)
        setting = settings.get(key)
        mode = setting.get("enforcement", "required") if setting else "record_only"
        if mode == "record_only":
            status = "verified" if value is not None else "unknown"
        elif key in facts and encoded(value) == encoded(setting["value"]):
            status = "verified"
        elif mode == "best_effort":
            status = "degraded"
            degraded.append(key)
        else:
            status = "mismatch"
            hard.append(key)
        checks.append({"key": key, "value": value, "status": status})
    return hard, degraded, checks


def _public_probe(slot, observed):
    """只允许探测身份、能力和计划声明的环境项进入公开接口。"""
    validate_slot_owner(observed, slot)
    allowed = _settings(slot).keys() | set(slot.get("condition_policy", {}))
    facts = {k: v for k, v in (observed.get("facts") or {}).items() if k in allowed}
    result = {key: observed[key] for key in _PROBE_FIELDS if key in observed}
    return deepcopy({**result, "facts": facts})


def _identity(observed):
    sha = observed.get("actual_artifact_sha256")
    return {
        "actual_target_id": observed.get("actual_target_id"),
        "actual_artifact_sha256": sha if sha is not None else observed.get("artifact_sha256"),
        **{key: observed[key] for key in (*_UNIT_FIELDS, "identity_issues") if observed.get(key) is not None},
    }


class LocalAdapter:
    """用可信扩展文件实现本机五阶段用例执行与崩溃后安全还原。"""

    manages_case_timeout = True

    def __init__(self, state_root, extension_path, *, prepare_timeout_s=60, worker_env_keys=()):
        if (type(prepare_timeout_s) is bool
                or not isinstance(prepare_timeout_s, (int, float))
                or not math.isfinite(prepare_timeout_s)
                or prepare_timeout_s <= 0):
            raise ValueError("prepare_timeout_s must be a positive finite number")
        if (not isinstance(worker_env_keys, (tuple, list))
                or any(not isinstance(k, str) or not k or "=" in k or "\x00" in k for k in worker_env_keys)):
            raise ValueError("worker_env_keys must be a list of environment variable names")
        self.worker_env_keys = tuple(worker_env_keys)
        self.prepare_timeout_s = prepare_timeout_s
        self.root = Path(state_root).resolve() / "receivers"
        self.extension = Path(extension_path).resolve()
        self._pinned_module = None
        self._pinned_sha = None
        self._pinned_manifest = None
        self._checkpoint_fn = None
        self._preparing = set()

    def _pin_extension(self, module, sha256):
        """固定注册阶段已通过校验的扩展模块与摘要，避免阶段间重复加载或绕过严格校验。"""
        if hasattr(module, "prepare"):
            validate_prepare(module.prepare)
        self._pinned_module = module
        self._pinned_sha = sha256
        self._pinned_manifest = deepcopy(getattr(module, "__xhyper_bench_manifest__", None))

    def set_checkpoint(self, fn):
        """安装或解绑引擎的同步回调。前值只保存在私有记录，账本保存键名与摘要。"""
        self._checkpoint_fn = fn

    def _module(self):
        if self._pinned_module is not None:
            return self._pinned_module
        module, manifest = load_extension(
            self.extension,
            self._pinned_sha,
            strict=bool(self._pinned_sha),
            include_git=False,
        )
        self._pin_extension(module, manifest["sha256"])
        return module

    def _directory(self, operation):
        key = str(UUID(operation["operation_id"]))
        return self.root / key

    def _persist_preset(self, directory, state):
        with pause_stage_timeout():
            publish(directory / "preset_state.json", encoded(state), replace=True)
            if callable(self._checkpoint_fn):
                self._checkpoint_fn(deepcopy(state))

    def probe(self, slot):
        """调用插件的只读 probe(slot) 获取目标身份、产物摘要与环境事实。"""
        return _public_probe(slot, self._module().probe(deepcopy(slot)))

    def wait_for_capacity(self, slot):
        """使用本机 CPU 或内存的目标可通过 worker:local 加入共享工作机仲裁。"""
        if "worker:local" not in slot.get("resources", ()):
            return True
        claim = isolation.reservation(sorted(os.sched_getaffinity(0)), "exclusive")
        return isolation.available(claim) and not isolation.other_emulators(claim)

    def apply_preset(self, operation, before):
        """应用预设（WAL 预写前值）、按强弱策略回读验证并执行带超时保护的校准短测。"""
        slot = operation["slot"]
        directory = self._directory(operation)
        mkdir_durable(directory)
        if "worker:local" in slot.get("resources", ()):
            claim = isolation.reservation(sorted(os.sched_getaffinity(0)), "exclusive")
            if not isolation.acquire(operation["operation_id"], claim, isolation.owner(directory)):
                return {"ready": False, "reason_code": "worker_occupied"}
        module = self._module()
        preset_timeout = slot.get("stage_timeouts", {}).get("preset_s", self.prepare_timeout_s)
        preset_deadline = time.monotonic() + float(preset_timeout)

        def _remaining_preset_s():
            left = preset_deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"apply_preset timed out after {preset_timeout}s")
            return left

        request = {
            "operation": operation,
            "extension": str(self.extension),
            "extension_sha256": self._pinned_sha,
            "extension_manifest": self._pinned_manifest,
            "prepare_timeout_s": self.prepare_timeout_s,
            "worker_env_keys": self.worker_env_keys,
        }
        publish(directory / "request.json", encoded(request))

        state = dict(ready=False, applied={}, env_keys=[], prepare_entered=False, prepare_completed=True,
                     **_identity(before))
        prepare = getattr(module, "prepare", None)
        if callable(prepare):
            self._preparing.add(directory)
            journal = PresetJournal(directory, operation, state, self._persist_preset)
            journal.prepare(prepare, slot, _remaining_preset_s)

        after = call_with_timeout(_remaining_preset_s(), self.probe, slot)
        hard_mismatch, degraded, checks = _evaluate_profile(slot, after["facts"])
        required_caps = set(slot.get("capabilities", []))
        if "capabilities" in after and after["capabilities"] is not None:
            missing_caps = sorted(required_caps - set(after["capabilities"]))
        else:
            missing_caps = sorted(set(slot.get("missing_capabilities", [])))
        state.update(_identity(after))
        identity_matches = (
            state["actual_target_id"] == slot["target_id"]
            and state["actual_artifact_sha256"] == slot["artifact"]["sha256"]
        )
        ready = identity_matches and not hard_mismatch and not missing_caps

        if ready and hasattr(module, "calibrate"):
            smoke = call_with_timeout(_remaining_preset_s(), module.calibrate, deepcopy(slot))
            if not isinstance(smoke, list):
                raise ValueError("calibrate must return a list of checks")
            existing = {(c["key"], c.get("role"), c.get("window")) for c in checks}
            for item in smoke:
                if not isinstance(item, dict):
                    raise ValueError("invalid calibration check")
                ck = (item.get("key"), item.get("role"), item.get("window"))
                if (not isinstance(item.get("key"), str)
                        or not item["key"] or ck in existing or "value" not in item
                        or item.get("status") not in {"verified", "mismatch", "unknown", "degraded"}):
                    raise ValueError("invalid or duplicate calibration check")
                existing.add(ck)
                checks.append(item)

        state.update(
            ready=ready, reason_code=None if ready else "preflight_mismatch",
            degraded=degraded, hard_mismatch=hard_mismatch, missing_capabilities=missing_caps,
            checks=checks,
        )
        self._persist_preset(directory, state)
        return {**state, "evidence": {"preflight.json": encoded(state)}}

    def run_case(self, operation, preset_state):
        """在独立进程组与私有工作目录内执行正式负载，准备时间不占用用例超时。"""
        directory = self._directory(operation)
        request = read_json(directory / "request.json")
        private_env_path = directory / "private_env.json"
        private_env = read_json(private_env_path) if private_env_path.is_file() else {}
        env_overrides = {
            key: info["applied"]
            for key, info in (private_env.items() if isinstance(private_env, dict) else ())
            if isinstance(info, dict) and "applied" in info
        }
        result = run_isolated_case(directory, request, env_overrides=env_overrides)
        result.setdefault("operation_id", operation["operation_id"])
        publish(directory / "receipt.json", encoded(result))
        return result

    def collect(self, operation, run_result, preset_state):
        """交付回执文件和已停止写入的标准流。引擎直接读取运行阶段的指标和检查。"""
        directory = self._directory(operation)
        names = ["receipt.json"]
        if (run_result or {}).get("worker_cleanup") in ("verified", "not_needed"):
            names.extend(("stdout", "stderr"))
        return {"evidence": {name: directory / name for name in names if (directory / name).is_file()}}

    def _restore_device(self, directory, operation, state):
        """只有目标和已登记的启动身份仍然匹配时才允许恢复器修改设备。"""
        incomplete = state.get("prepare_entered") and not state.get("prepare_completed")
        if not (state.get("applied") or incomplete):
            return "not_needed", []
        slot = operation["slot"]
        observed = call_with_timeout(self.prepare_timeout_s, self.probe, slot)
        boot = state.get("host_boot_id")
        if (observed.get("actual_target_id") != slot["target_id"]
                or state.get("actual_target_id") != slot["target_id"]
                or (boot and observed.get("host_boot_id") != boot)):
            return "held_unknown", []
        return restore_settings(directory, operation, state, getattr(self._module(), "restore", None))

    def cleanup_and_restore(self, operation, preset_state, run_result):
        """退出证明、进程环境和设备恢复各自核实。仍有写入者时推迟设备恢复。"""
        directory = self._directory(operation)
        limits = operation["slot"].get("stage_timeouts", {})
        if run_result is None or "worker_cleanup" not in run_result:
            proc = kill_recorded_worker(directory, timeout_s=limits.get("stop_s", DEFAULT_STOP_S))
        else:
            proc = run_result["worker_cleanup"]

        if preset_state is None and (directory / "preset_state.json").is_file():
            preset_state = read_json(directory / "preset_state.json")
        state = preset_state or {}
        checks = restore_environment(directory, state, same_process=directory in self._preparing)
        self._preparing.discard(directory)

        stopped = proc in ("verified", "not_needed")
        device = "held_unknown"
        if stopped:
            device, rows = self._restore_device(directory, operation, state)
            checks.extend(rows)

        if device == "held_unknown":
            cleanup = "held_unknown"
        elif device == "partial" or any(row.get("status") == "mismatch" for row in checks):
            cleanup = "partial"
        elif proc == "verified" or device == "verified" or checks or state.get("prepare_completed"):
            cleanup = "verified"
        else:
            cleanup = "not_needed"

        if cleanup in ("verified", "partial", "not_needed") and "worker:local" in operation["slot"].get("resources", ()):
            isolation.release(operation["operation_id"], isolation.owner(directory))
        raw = {}
        if stopped and (run_result is None or "worker_cleanup" not in run_result):
            for name in ("stdout", "stderr"):
                path = directory / name
                if path.is_file():
                    raw[name] = path
        details = encoded({
            "proc_cleanup": proc,
            "device_cleanup": device,
            "cleanup_state": cleanup,
            "restored_env_keys": [r["key"] for r in checks if r["key"].startswith("restore.env.")
                                  and r.get("status") == "verified"],
            "restored_applied_keys": sorted(state.get("applied", {})) if device == "verified" else [],
        })
        raw[f"cleanup/{digest(details)[:12]}.json"] = details
        return {
            "cleanup_state": cleanup,
            "target_state": "exited" if proc == "verified" else "unknown",
            "checks": checks,
            "evidence": raw,
            **_identity(state),
        }
