"""本地预设的私有写前记录、公开检查点和恢复证明。"""
from copy import deepcopy
import inspect
import os

from ..adapters import call_with_timeout, pause_stage_timeout
from ..files import digest, encoded, publish, read_json


class PresetJournal:
    """每次操作独立登记恢复信息。同步写入私有前值和公开键名后插件才可以动手。"""

    def __init__(self, directory, operation, state, save):
        self.directory = directory
        self.operation_id = operation["operation_id"]
        self.state = state
        self.save = save
        self.applied = {}
        self.checkpoint_keys = set()
        self.active = False

    def _record(self, entries, *, before_write=False):
        if not isinstance(entries, dict):
            raise TypeError("prepare must return an applied mapping or None")
        updated = deepcopy(self.applied)
        for key, raw in entries.items():
            if not isinstance(key, str) or not key:
                raise ValueError("invalid preset key")
            entry = deepcopy(raw)
            if before_write and (not isinstance(entry, dict) or not {"previous", "applied"} <= entry.keys()):
                raise ValueError("checkpoint requires previous and applied values")
            if key in updated:
                first = updated[key]
                if not isinstance(entry, dict) or not isinstance(first, dict):
                    raise ValueError("conflicting preset records")
                entry = {**first, **entry}
                if "previous" in first:
                    entry["previous"] = first["previous"]
            updated[key] = entry
        if not updated:
            return
        if before_write:
            self.checkpoint_keys.update(entries)
        data = encoded({
            "operation_id": self.operation_id,
            "applied": updated,
            "checkpoint_keys": sorted(self.checkpoint_keys),
        })
        # publish 通过 NamedTemporaryFile 以 0600 建立文件并同步文件及目录。
        publish(self.directory / "private_preset.json", data, replace=True)
        self.applied = updated
        self.state["private_preset_sha256"] = digest(data)
        self.state["applied"] = {key: {} for key in updated}

    def checkpoint(self, patch):
        """prepare 调用者必须先同步登记每项前值和拟写值，再改变外部设置。"""
        if not self.active or not isinstance(patch, dict) or set(patch) != {"applied"} or not patch["applied"]:
            raise ValueError("expected an active prepare checkpoint with applied entries")
        with pause_stage_timeout():
            self._record(patch["applied"], before_write=True)
            self.save(self.directory, self.state)

    def prepare(self, fn, slot, remaining):
        """先记录进入标志。旧 prepare(slot) 返回的字典也只保存在本地。"""
        self.state.update(prepare_entered=True, prepare_completed=False)
        self.save(self.directory, self.state)
        before_env = dict(os.environ)
        try:
            params = inspect.signature(fn).parameters
            accepts = "checkpoint" in params or any(p.kind == p.VAR_KEYWORD for p in params.values())
            kwargs = {"checkpoint": self.checkpoint} if accepts else {}
            self.active = True
            result = call_with_timeout(remaining(), fn, deepcopy(slot), **kwargs)
            self.active = False
            with pause_stage_timeout():
                if result is not None:
                    self._record(result)
                self.state["prepare_completed"] = True
        finally:
            self.active = False
            with pause_stage_timeout():
                changes = {
                    key: {"previous": before_env.get(key), "applied": os.environ.get(key)}
                    for key in set(before_env) | set(os.environ)
                    if before_env.get(key) != os.environ.get(key)
                }
                if changes:
                    try:
                        publish(self.directory / "private_env.json", encoded(changes), replace=True)
                    except Exception:
                        _restore_environment(changes)
                        raise
                    self.state["env_keys"] = sorted(changes)
                self.save(self.directory, self.state)


def _restore_environment(changes):
    checks = []
    for key, info in sorted(changes.items()):
        current = os.environ.get(key)
        if not isinstance(info, dict) or not {"applied", "previous"} <= info.keys():
            result = "missing_restore_record"
        elif current not in (info["applied"], info["previous"]):
            result = "third_party_modified"
        else:
            if info["previous"] is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = info["previous"]
            result = "restored"
        checks.append({
            "key": f"restore.env.{key}", "value": result, "window": "restore",
            "status": "verified" if result == "restored" else "mismatch",
        })
    return checks


def restore_environment(directory, state, *, same_process):
    """只恢复执行 prepare 的进程环境。延迟对账保留已经确认的第三方修改。"""
    record = directory / "restore_env.json"
    if record.is_file():
        return read_json(record)
    if not same_process:
        return []
    private = directory / "private_env.json"
    changes = read_json(private) if private.is_file() else {}
    for key in state.get("env_keys", ()):
        changes.setdefault(key, None)
    if not changes:
        return []
    checks = _restore_environment(changes)
    publish(record, encoded(checks))
    return checks


def _load_applied(directory, operation, state):
    recorded = state.get("applied") or {}
    expected = state.get("private_preset_sha256")
    path = directory / "private_preset.json"
    if not expected:
        if path.exists():
            raise ValueError("uncommitted private restore record")
        # 兼容旧账本中直接登记的前值。
        return deepcopy(recorded), set()
    journal = read_json(path)
    if (digest(encoded(journal)) != expected or journal["operation_id"] != operation["operation_id"]
            or journal["applied"].keys() != recorded.keys()):
        raise ValueError("private restore record differs from checkpoint")
    return journal["applied"], set(journal["checkpoint_keys"])


def restore_settings(directory, operation, state, restore):
    """验证设备恢复证明。工作进程退出和环境还原均不能替代设备的独立回读。"""
    incomplete = state.get("prepare_entered") and not state.get("prepare_completed")
    try:
        applied, required = _load_applied(directory, operation, state)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "held_unknown", []
    if not callable(restore):
        return "held_unknown", []
    result = restore(deepcopy(operation["slot"]), applied)
    if not isinstance(result, dict):
        return "held_unknown", []
    rows = result.get("checks", [])
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return "held_unknown", []
    checks = [dict(row, window="restore") for row in rows]
    status = result.get("cleanup_state")
    if status == "partial" and not incomplete:
        return "partial", checks
    if status != "verified":
        return "held_unknown", checks
    if any(row.get("status") in ("mismatch", "fail") for row in checks):
        return ("held_unknown" if incomplete else "partial"), checks
    if any(row.get("status") != "verified" or not isinstance(row.get("key"), str)
           or not row["key"] or row.get("value") in (None, "", "unknown") or row["value"] is False
           for row in checks):
        return "held_unknown", checks
    verified = {row["key"] for row in checks}
    if (incomplete and not verified) or any(f"restore.{key}" not in verified for key in required):
        return "held_unknown", checks
    return "verified", checks
