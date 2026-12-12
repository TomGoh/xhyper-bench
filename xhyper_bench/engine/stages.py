"""五阶段交付的信任边界。适配器只接触副本，恢复与校验使用引擎持有的原始记录。"""

from copy import deepcopy
import sqlite3

from ..adapters import call_with_timeout, pause_stage_timeout
from . import attempts, receipts


def first(*values):
    return next((v for v in values if v is not None), None)


def check_bindings(request, result):
    receipts.check_bindings(request, result)
    for key in ("ready", "completed"):
        if key in result and type(result[key]) is not bool:
            raise ValueError(f"stage returned invalid {key}")


def _merged(base, patch, path=()):
    """递归更新恢复记录。首次前值（包括 null）和已建立的恢复子树不可被清空。"""
    result = deepcopy(base)
    for key, value in patch.items():
        old = result.get(key)
        if key in result:
            if key == "previous" and path[:1] == ("applied",):
                continue
            if not path and key in ("prepare_entered", "prepare_completed") and old is True:
                continue
            if value is None or (isinstance(old, dict) and not isinstance(value, dict)):
                continue
        if isinstance(value, dict) and isinstance(old, dict):
            result[key] = _merged(old, value, (*path, key))
        else:
            result[key] = deepcopy(value)
    return result


class Checkpoint:
    """每次回调都在返回前提交完整快照。结束交付后拒绝迟到写入。"""

    def __init__(self, db, attempt, operation, observe):
        self.observe = observe
        self.rejected = False
        self.db = db
        self.attempt = attempt
        self.operation = operation
        self.state = None
        self.active = True

    def __call__(self, patch):
        if not self.active:
            raise RuntimeError("checkpoint is closed")
        if not isinstance(patch, dict) or not isinstance(patch.get("applied", {}), dict):
            self.rejected = True
            raise ValueError("invalid checkpoint")
        with pause_stage_timeout():
            try:
                self.observe(patch)
            except (KeyError, TypeError, ValueError):
                self.rejected = True
                raise
            changes = {k: v for k, v in patch.items() if k != "evidence"}
            state = _merged(self.state or {}, changes)
            if state != self.state:
                attempts.save_preset_state(self.db, self.attempt, self.operation, state)
                self.state = state


class Identity:
    """保存跨阶段身份快照和不可撤销的冲突原因。"""

    def __init__(self, target):
        self.expected = target
        self.values = {}
        self.issues = []

    def _issue(self, reason):
        if reason not in self.issues:
            self.issues.append(reason)

    def observe(self, payload, *, measurement=False):
        issues = payload.get("identity_issues") or []
        if not isinstance(issues, list) or any(not isinstance(v, str) or not v for v in issues):
            raise ValueError("invalid identity_issues")
        for issue in issues:
            self._issue(issue)
        target = payload.get("actual_target_id")
        if target is not None and target != self.expected:
            self._issue("target_identity_mismatch")
        self._remember("actual_target_id", target, "cross_stage_target_identity_mismatch")
        for key in ("actual_artifact_sha256", "artifact_sha256"):
            self._remember("actual_artifact_sha256", payload.get(key), "cross_stage_artifact_sha256_mismatch")
        components = payload.get("actual_artifact_components")
        field = "actual_artifact_components"
        known = self.values.get(field)
        if isinstance(components, dict) and isinstance(known, dict):
            for name, sha in components.items():
                if name in known and known[name] != sha:
                    self._issue("cross_stage_artifact_components_mismatch")
                else:
                    known[name] = deepcopy(sha)
        else:
            self._remember(field, components, "cross_stage_artifact_components_mismatch")
        if measurement:
            for key in ("host_boot_id", "guest_instance_id"):
                self._remember(key, payload.get(key), f"cross_stage_{key}_mismatch")

    def _remember(self, field, value, conflict):
        if value is None:
            return
        if field in self.values and self.values[field] != value:
            self._issue(conflict)
        else:
            self.values[field] = deepcopy(value)

    def fields(self):
        return {**self.values, "identity_issues": list(self.issues)}


def cleanup(adapter, request, state, result, timeouts, *, preset_failed=False):
    """首次清理与恢复共用目标核验及释放判据。异常、缺证和自相矛盾的确认都保锁。"""
    try:
        raw = call_with_timeout(timeouts.get("cleanup_s"), adapter.cleanup_and_restore,
                                deepcopy(request), deepcopy(state), deepcopy(result))
    except sqlite3.Error:
        raise
    except Exception:
        return {"cleanup_state": "held_unknown"}
    preset = state or {}
    wrote = preset_failed or bool(preset.get("prepare_entered") or preset.get("applied"))
    if not isinstance(raw, dict) or not raw:
        return {"cleanup_state": "held_unknown"}
    check_bindings(request, raw)
    target = raw.get("actual_target_id")
    if target is not None and target != request["slot"]["target_id"]:
        raise ValueError("cleanup target mismatch")
    status = raw.get("cleanup_state")
    failed = any(row.get("status") in ("fail", "mismatch") for row in raw.get("checks", ()))
    if (status is None or (status == "not_needed" and wrote)
            or (status in ("verified", "not_needed") and failed) or raw.get("identity_issues")):
        status = "held_unknown"
    return {**raw, "cleanup_state": status}
