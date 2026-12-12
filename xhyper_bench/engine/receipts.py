"""校验适配器回执的身份、执行结局、观测形状和证据引用。

本模块只处理内存中的一批数据，在回执入账前运行。实际目标和产物中的非法标识
被标记并置空，其他合法观测仍可入账。同一计划内哪些观测可以比较，由报告层结合证据判断。
"""
import json
from pathlib import Path

from ..measurements import OPERATION_FIELDS, is_sha256_hex, observation_key, valid_components, validate_slot_owner


def check_bindings(request, row):
    """阶段、回执和观测行显式声明的归属必须与原始请求相符。"""
    if not isinstance(row, dict):
        raise ValueError("expected object")
    validate_slot_owner(row, request.get("slot", {}))
    for key in OPERATION_FIELDS:
        if key in row and row[key] != request[key]:
            raise ValueError(f"operation conflicts with {key}")


def validate(request, receipt, *, previous_evidence_keys=None):
    """整体校验适配器回执，并拆出可序列化字段与原始证据载荷。

    回执若附带计划、尝试、操作标识或请求摘要，必须与原请求相符。预先校验整个证据集、
    各行引用和 JSON 可编码性，保证调用方可将通过的批次交给持久层。

    Args:
        request: 已发出请求的副本，包含 plan_id、attempt_id、operation_id 和 payload_sha256。
        receipt: 后端返回的字典，至少应提供执行结局、checks、metrics 与 evidence。
        previous_evidence_keys: 延迟清理恢复时已发布的旧证据逻辑键集合，允许既有观测引用。

    Returns:
        (data, raw)。data 包含规范化后的状态及观测。raw 为逻辑名称到 bytes 或本地文件 Path 的映射。

    Raises:
        KeyError: 回执或观测行缺少必需字段。
        ValueError: 状态组合、证据名、标识、数值或观测形状不符合协议。
        TypeError: 元数据不能编码为 JSON，或观测键无法作为去重标识。
    """
    check_bindings(request, receipt)
    raw = receipt["evidence"]
    _validate_raw(raw, existing_keys=previous_evidence_keys)
    data = _outcome(receipt)
    valid_refs = set(raw) | set(previous_evidence_keys or ())
    _validate_observations(request, data, raw, valid_refs=valid_refs)
    # Reject non-finite values and non-portable metadata.
    json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return data, raw


def is_valid_evidence_key(key) -> bool:
    """检查原始证据逻辑键是否合法且不会越界或占用保留冲突目录。"""
    return (
        isinstance(key, str)
        and bool(key)
        and "\\" not in key
        and not any(ord(ch) < 32 for ch in key)
        and key.split("/", 1)[0] != ".conflicts"
        and not any(p in (".", "..", "") for p in key.split("/"))
    )


def _validate_raw(raw, *, existing_keys=None):
    """检查原始证据名的组成与载荷类型（bytes 或可读本地文件 Path），防止冲突路径侵占证据目录。"""
    if not isinstance(raw, dict):
        raise ValueError("invalid evidence mapping")
    all_keys = set(raw) | set(existing_keys or ())
    for key, value in raw.items():
        valid_payload = isinstance(value, bytes) or (isinstance(value, Path) and value.is_file())
        if not is_valid_evidence_key(key) or not valid_payload:
            raise ValueError("invalid raw evidence name or bytes")
        if any("/".join(key.split("/")[:i]) in all_keys for i in range(1, len(key.split("/")))):
            raise ValueError("evidence file/directory collision")
        prefix = key + "/"
        if any(other.startswith(prefix) for other in all_keys):
            raise ValueError("evidence file/directory collision")


def _outcome(receipt):
    """提取协议字段并检查完成、启动、观察终点、目标和清理状态之间的一致性。

    Args:
        receipt: 原始回执字典，可额外附带 reason_code 和实际目标、实际产物标识。

    Returns:
        含 checks、metrics 和执行事实的字典。格式错误的实际身份值置为 None，原因记入 identity_issues。

    Raises:
        KeyError: 缺少必填的状态或观测字段。
        ValueError: 状态值、退出码类型或状态组合无效，例如未启动却声称完成。
    """
    # Copy only public protocol fields. Exceptions and connection configs stay local.
    keys = ("completed", "observation_end", "start_state", "target_state", "target_exit",
            "cleanup_state", "metrics", "checks")
    data = {k: receipt[k] for k in keys}
    if "reason_code" in receipt:
        if not isinstance(receipt["reason_code"], str):
            raise ValueError("invalid reason_code")
        data["reason_code"] = receipt["reason_code"]
    if "identity_issues" in receipt and receipt["identity_issues"] is not None:
        issues = receipt["identity_issues"]
        if not isinstance(issues, list) or not all(isinstance(i, str) and i for i in issues):
            raise ValueError("invalid identity_issues")
        if issues:
            data["identity_issues"] = list(dict.fromkeys(issues))
    for unit_key in ("host_boot_id", "guest_instance_id"):
        if unit_key in receipt:
            val = receipt[unit_key]
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise ValueError(f"invalid {unit_key}")
            data[unit_key] = val
    if "actual_target_id" in receipt:
        target = receipt["actual_target_id"]
        if target is not None and not (isinstance(target, str) and target):
            issues_list = data.setdefault("identity_issues", [])
            if "invalid_actual_target_id" not in issues_list:
                issues_list.append("invalid_actual_target_id")
            target = None
        data["actual_target_id"] = target
    if "actual_artifact_sha256" in receipt:
        sha = receipt["actual_artifact_sha256"]
        if sha is not None and not is_sha256_hex(sha):
            issues_list = data.setdefault("identity_issues", [])
            if "invalid_actual_artifact_sha256" not in issues_list:
                issues_list.append("invalid_actual_artifact_sha256")
            sha = None
        data["actual_artifact_sha256"] = sha
    if "actual_artifact_components" in receipt:
        comps = receipt["actual_artifact_components"]
        if comps is not None and not valid_components(comps):
            issues_list = data.setdefault("identity_issues", [])
            if "invalid_actual_artifact_components" not in issues_list:
                issues_list.append("invalid_actual_artifact_components")
            comps = None
        data["actual_artifact_components"] = None if comps is None else dict(comps)
    if (type(data["completed"]) is not bool
            or data["observation_end"] not in (
                "endpoint", "target_exit", "deadline", "prerequisite", "interrupted", "observer_lost"
            )
            or data["start_state"] not in ("confirmed", "not_started", "unknown")
            or data["cleanup_state"] not in ("verified", "partial", "held_unknown", "not_needed")
            or data["target_state"] not in ("running", "exited", "absent", "unknown", "not_started")
            or data["target_exit"] is not None and type(data["target_exit"]) is not int):
        raise ValueError("invalid outcome")
    if (data["completed"] and (data["start_state"] != "confirmed" or
                               data["observation_end"] not in ("endpoint", "target_exit"))
            or data["target_exit"] is not None and data["target_state"] != "exited"
            or data["observation_end"] == "prerequisite" and data["start_state"] != "not_started"):
        raise ValueError("inconsistent outcome")
    return data


def _validate_observations(request, data, raw, *, valid_refs=None):
    """按观测种类检验行结构、证据引用以及批次内的唯一性。"""
    allowed = set(raw) if valid_refs is None else set(valid_refs)
    for collection in ("metrics", "checks"):
        items = data[collection]
        if not isinstance(items, list):
            raise ValueError("expected observation list")
        seen = set()
        for row in items:
            check_bindings(request, row)
            key = observation_key(collection, row)
            refs = row.get("evidence_refs", list(raw))
            if (not isinstance(refs, list) or any(not isinstance(r, str) or r not in allowed for r in refs)
                    or len(set(refs)) != len(refs)):
                raise ValueError("observation refers to missing evidence")
            if key in seen:
                raise ValueError("duplicate observation")
            seen.add(key)
