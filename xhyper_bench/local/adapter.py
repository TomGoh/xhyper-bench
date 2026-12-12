"""用五阶段生命周期实现本机后端：探测、软硬分级预设、隔离执行、采集与必达还原。

LocalAdapter 实现了 StagedAdapter 协议：
  1. probe: 只读回读目标身份、产物摘要与当前事实（复用已校验插件模块，避免反复重载与派生 git）。
  2. apply_preset: 在进入 prepare 外部写入前即通过 WAL 落盘 preset_state.json 与引擎 checkpoint；环境变量原值仅存于本机 0o600 的 private_env.json，不进入导出或报告；按 required / best_effort / record_only 回读验证并限时校准。
  3. run_case: 在独立进程组（pidfd 监督与严格插件摘要校验）内运行负载并执行严格超时。
  4. collect: 以本地文件 Path 流式交付 stdout、stderr、receipt.json，并透传指标、检查行与非空单元标识。
  5. cleanup_and_restore: 核对进程启动刻度与全进程组成员清理残留树，按本机私有记录还原环境变量并调用插件 restore（含非空 applied 缺 restore 或恢复检查失败时拒绝返回 verified），以内容散列命名的清理证据支持延迟恢复。
"""

import math
import os
from pathlib import Path
import tempfile
import time
from uuid import UUID

from ..adapters import call_with_timeout, pause_stage_timeout
from ..extensions import load_extension
from ..files import digest, encoded, publish, read_json, sync_directory
from .supervisor import kill_recorded_worker, run_isolated_case


def _first_not_none(*values):
    for value in values:
        if value is not None:
            return value
    return None


def _publish_private(path: Path, data: bytes) -> None:
    """以 0o600 权限原子发布仅限本机读取的私有文件，不进入账本或导出证据。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
            sync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


class LocalAdapter:
    """用可信扩展文件实现本机五阶段用例执行与崩溃后安全还原。"""

    def __init__(self, state_root, extension_path, *, prepare_timeout_s=60):
        if (type(prepare_timeout_s) is bool
                or not isinstance(prepare_timeout_s, (int, float))
                or not math.isfinite(prepare_timeout_s)
                or prepare_timeout_s <= 0):
            raise ValueError("prepare_timeout_s must be a positive finite number")
        self.prepare_timeout_s = prepare_timeout_s
        self.root = Path(state_root).resolve() / "receivers"
        self.extension = Path(extension_path).resolve()
        self._pinned_module = None
        self._pinned_sha = None
        self._checkpoint_fn = None

    def _pin_extension(self, module, sha256):
        """固定注册阶段已通过校验的扩展模块与摘要，避免阶段间重复加载或绕过严格校验。"""
        self._pinned_module = module
        self._pinned_sha = sha256

    def set_checkpoint(self, fn):
        """由执行引擎注入增量持久化回调，在 prepare 完成后立即同步前值到账本。"""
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
        self._pinned_module = module
        self._pinned_sha = manifest["sha256"]
        return module

    def _directory(self, operation):
        key = str(UUID(operation["operation_id"]))
        return self.root / key

    def _persist_preset(self, directory, state):
        with pause_stage_timeout():
            publish(directory / "preset_state.json", encoded(state), replace=True)
            if callable(self._checkpoint_fn):
                self._checkpoint_fn(state)

    def _persist_private_env(self, directory, env_changes):
        with pause_stage_timeout():
            _publish_private(directory / "private_env.json", encoded(env_changes))

    def probe(self, slot):
        """调用插件的只读 probe(slot) 获取目标身份、产物摘要与环境事实。"""
        return self._module().probe(slot)

    def apply_preset(self, operation, before):
        """应用预设（WAL 预写前值）、按强弱策略回读验证并执行带超时保护的校准短测。"""
        slot = operation["slot"]
        directory = self._directory(operation)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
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
            "prepare_timeout_s": self.prepare_timeout_s,
        }
        publish(directory / "request.json", encoded(request))

        before_env = dict(os.environ)
        applied = {}
        env_changes = {}
        prepare_entered = False
        prepare_completed = True

        def _wal_snapshot(*, env_keys=()):
            wal = {
                "ready": False,
                "applied": applied,
                "env_keys": list(env_keys),
                "prepare_entered": prepare_entered,
                "prepare_completed": prepare_completed,
                "actual_target_id": (before or {}).get("actual_target_id"),
                "actual_artifact_sha256": _first_not_none(
                    (before or {}).get("actual_artifact_sha256"),
                    (before or {}).get("artifact_sha256"),
                ),
            }
            for extra_key in ("host_boot_id", "guest_instance_id", "actual_artifact_components"):
                val = (before or {}).get(extra_key)
                if val is not None:
                    wal[extra_key] = val
            return wal

        prepare_fn = getattr(module, "prepare", None)
        if callable(prepare_fn):
            prepare_entered = True
            prepare_completed = False
            # WAL before external writes: persist prepare_entered=True, prepare_completed=False
            # to both preset_state.json and SQLite before invoking module.prepare(slot) so even
            # a hard crash (os._exit / SIGKILL) inside prepare cannot unlock a dirty target.
            self._persist_preset(directory, _wal_snapshot())
        try:
            if prepare_entered:
                returned = call_with_timeout(_remaining_preset_s(), prepare_fn, slot)
                if isinstance(returned, dict):
                    applied.update(returned)
                prepare_completed = True
        finally:
            for key in set(before_env) | set(os.environ):
                if before_env.get(key) != os.environ.get(key):
                    env_changes[key] = {"previous": before_env.get(key), "applied": os.environ.get(key)}
            if env_changes:
                self._persist_private_env(directory, env_changes)
            if prepare_entered or env_changes or applied:
                self._persist_preset(directory, _wal_snapshot(env_keys=sorted(env_changes.keys())))

        after = call_with_timeout(_remaining_preset_s(), module.probe, slot)
        facts = dict(after.get("facts") or {})
        hard_mismatch = []
        degraded = []
        checks = []

        all_settings = {
            key: meta
            for role in slot.get("profiles", {}).values()
            for key, meta in role.get("settings", {}).items()
        }
        for key, value in sorted(facts.items()):
            meta = all_settings.get(key)
            if meta is None:
                checks.append({"key": key, "value": value, "status": "verified" if value is not None else "unknown"})
                continue
            enforcement = meta.get("enforcement", "required")
            matches = encoded(value) == encoded(meta["value"])
            if enforcement == "record_only":
                checks.append({"key": key, "value": value, "status": "verified" if value is not None else "unknown"})
            elif matches:
                checks.append({"key": key, "value": value, "status": "verified"})
            elif enforcement == "best_effort":
                degraded.append(key)
                checks.append({"key": key, "value": value, "status": "degraded"})
            else:
                hard_mismatch.append(key)
                checks.append({"key": key, "value": value, "status": "mismatch"})

        for key, meta in sorted(all_settings.items()):
            if key in facts:
                continue
            enforcement = meta.get("enforcement", "required")
            if enforcement == "record_only":
                checks.append({"key": key, "value": None, "status": "unknown"})
            elif enforcement == "best_effort":
                degraded.append(key)
                checks.append({"key": key, "value": None, "status": "degraded"})
            else:
                hard_mismatch.append(key)
                checks.append({"key": key, "value": None, "status": "mismatch"})

        required_caps = set(slot.get("capabilities", []))
        if "capabilities" in after and after["capabilities"] is not None:
            missing_caps = sorted(required_caps - set(after["capabilities"]))
        else:
            missing_caps = sorted(set(slot.get("missing_capabilities", [])))
        observed_target = after.get("actual_target_id")
        observed_artifact = _first_not_none(after.get("actual_artifact_sha256"), after.get("artifact_sha256"))
        identity_matches = (
            observed_target == slot["target_id"]
            and observed_artifact == slot["artifact"]["sha256"]
        )
        ready = identity_matches and not hard_mismatch and not missing_caps

        if ready and hasattr(module, "calibrate"):
            smoke = call_with_timeout(_remaining_preset_s(), module.calibrate, slot)
            if not isinstance(smoke, list):
                raise ValueError("calibrate must return a list of checks")
            existing = {(c["key"], c.get("role"), c.get("window")) for c in checks}
            for item in smoke:
                ck = (item.get("key"), item.get("role"), item.get("window"))
                if (not isinstance(item, dict) or not isinstance(item.get("key"), str)
                        or not item["key"] or ck in existing or "value" not in item
                        or item.get("status") not in {"verified", "mismatch", "unknown", "degraded"}):
                    raise ValueError("invalid or duplicate calibration check")
                existing.add(ck)
                checks.append(item)

        preset_state = {
            "ready": ready,
            "reason_code": None if ready else "preflight_mismatch",
            "applied": applied,
            "env_keys": sorted(env_changes.keys()),
            "prepare_entered": prepare_entered,
            "prepare_completed": prepare_completed,
            "degraded": degraded,
            "hard_mismatch": hard_mismatch,
            "missing_capabilities": missing_caps,
            "actual_target_id": observed_target,
            "actual_artifact_sha256": observed_artifact,
            "checks": checks,
            "preflight": {"before": before, "after": after},
        }
        for extra_key in ("host_boot_id", "guest_instance_id", "actual_artifact_components"):
            val = _first_not_none(after.get(extra_key), (before or {}).get(extra_key))
            if val is not None:
                preset_state[extra_key] = val
        self._persist_preset(directory, preset_state)
        return {**preset_state, "evidence": {"preflight.json": encoded(preset_state)}}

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
        result["operation_id"] = operation["operation_id"]
        publish(directory / "receipt.json", encoded(result))
        return result

    def collect(self, operation, run_result, preset_state):
        """以 Path 流式交付 stdout、stderr、回执文件，并透传指标、检查行与非空单元身份。"""
        directory = self._directory(operation)
        raw = {}
        for name in ("stdout", "stderr", "receipt.json"):
            path = directory / name
            if path.is_file():
                raw[name] = path
        out = {
            "metrics": list((run_result or {}).get("metrics", [])),
            "checks": list((run_result or {}).get("checks", [])),
            "evidence": raw,
        }
        for extra_key in ("host_boot_id", "guest_instance_id", "actual_artifact_components"):
            val = (run_result or {}).get(extra_key)
            if val is not None:
                out[extra_key] = val
        return out

    def cleanup_and_restore(self, operation, preset_state, run_result):
        """安全清理残留进程组，并按持久化前值还原环境变量及插件级设备预设。"""
        directory = self._directory(operation)
        if preset_state is None and (directory / "preset_state.json").is_file():
            preset_state = read_json(directory / "preset_state.json")
        preset_state = preset_state or {}

        proc_cleanup = kill_recorded_worker(directory)
        worker_exited = proc_cleanup in ("verified", "not_needed")
        restore_checks = []
        restored_env_keys = []
        partial = False

        # Restore process-local environment variables modified during this process's apply_preset
        # using the local-only restricted private_env.json (never exported).
        # On cross-process crash recovery (run_result is None), the crashed controller's env is already gone.
        private_env_path = directory / "private_env.json"
        private_env = read_json(private_env_path) if private_env_path.is_file() else {}
        if not isinstance(private_env, dict):
            private_env = {}
        expected_env_keys = set(preset_state.get("env_keys") or ())
        if run_result is not None:
            for key in sorted(expected_env_keys - set(private_env)):
                partial = True
                restore_checks.append({
                    "key": f"restore.env.{key}",
                    "value": "missing_restore_record",
                    "status": "mismatch",
                    "window": "restore",
                })
            for key, info in sorted(private_env.items()):
                if not isinstance(info, dict):
                    partial = True
                    restore_checks.append({
                        "key": f"restore.env.{key}",
                        "value": "missing_restore_record",
                        "status": "mismatch",
                        "window": "restore",
                    })
                    continue
                current = os.environ.get(key)
                applied_val = info.get("applied")
                prev_val = info.get("previous")
                if current != applied_val:
                    # Third party changed this env var after preset application; do not overwrite.
                    partial = True
                    restore_checks.append({
                        "key": f"restore.env.{key}",
                        "value": "third_party_modified",
                        "status": "mismatch",
                        "window": "restore",
                    })
                    continue
                if prev_val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = prev_val
                restored_env_keys.append(key)
                restore_checks.append({
                    "key": f"restore.env.{key}",
                    "value": "restored",
                    "status": "verified",
                    "window": "restore",
                })

        module = self._module()
        applied = preset_state.get("applied") or {}
        prepare_incomplete = (
            bool(preset_state.get("prepare_entered"))
            and not bool(preset_state.get("prepare_completed", True))
        )
        restore_fn = getattr(module, "restore", None)
        has_restore = callable(restore_fn)
        plugin_cleanup = None
        if has_restore and (applied or prepare_incomplete):
            res = restore_fn(operation["slot"], applied)
            if isinstance(res, dict):
                plugin_cleanup = res.get("cleanup_state")
                for row in res.get("checks", []):
                    item = dict(row)
                    item.setdefault("window", "restore")
                    restore_checks.append(item)
        if plugin_cleanup not in (None, "verified", "partial", "held_unknown", "not_needed"):
            plugin_cleanup = "held_unknown"

        restore_failed = any(
            row.get("status") in ("mismatch", "fail")
            for row in restore_checks
        )
        unrestored_applied = bool(applied) and not has_restore

        if proc_cleanup == "held_unknown" or plugin_cleanup == "held_unknown":
            cleanup_state = "held_unknown"
        elif unrestored_applied:
            cleanup_state = "held_unknown"
        elif prepare_incomplete and (plugin_cleanup != "verified" or restore_failed):
            cleanup_state = "held_unknown"
        elif partial or plugin_cleanup == "partial" or restore_failed:
            cleanup_state = "partial"
        elif proc_cleanup == "verified" or restore_checks or plugin_cleanup == "verified":
            cleanup_state = "verified"
        else:
            cleanup_state = "not_needed"

        raw = {}
        # Only attach stdout/stderr after target process exit is verified, and avoid
        # re-publishing already collected streams during delayed recovery.
        if worker_exited and (
            run_result is not None or not (directory / "receipt.json").is_file()
        ):
            for name in ("stdout", "stderr"):
                path = directory / name
                if path.is_file():
                    raw[name] = path
        cleanup_payload = encoded({
            "proc_cleanup": proc_cleanup,
            "cleanup_state": cleanup_state,
            "restored_env_keys": restored_env_keys,
            "restored_applied_keys": sorted(applied.keys()),
        })
        raw[f"cleanup/{digest(cleanup_payload)[:12]}.json"] = cleanup_payload
        out = {
            "cleanup_state": cleanup_state,
            "target_state": "exited" if proc_cleanup == "verified" else "unknown",
            "checks": restore_checks,
            "evidence": raw,
            "actual_target_id": preset_state.get("actual_target_id"),
            "actual_artifact_sha256": preset_state.get("actual_artifact_sha256"),
        }
        for extra_key in ("host_boot_id", "guest_instance_id", "actual_artifact_components"):
            val = preset_state.get(extra_key)
            if val is not None:
                out[extra_key] = val
        return out
