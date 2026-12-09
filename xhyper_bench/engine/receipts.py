"""校验适配器回执的身份、执行结局、观测形状和证据引用。

本模块只处理内存中的一批数据，在任何文件发布前运行。实际目标和产物中的非法标识
被标记并置空，其他合法观测仍可入账。同一计划内哪些观测可以比较，由报告层结合证据判断。
"""
import json
import re

from ..measurements import validate_values


def validate(request, receipt):
    """整体校验适配器回执，并拆出可序列化字段与原始字节。

    回执若附带计划、尝试、操作标识或请求摘要，必须与原请求相符。预先校验整个证据集、
    各行引用和 JSON 可编码性，保证调用方可将通过的批次交给持久层。

    Args:
        request: 已发出请求的副本，包含 plan_id、attempt_id、operation_id 和 payload_sha256。
        receipt: 后端返回的字典，至少应提供执行结局、checks、metrics 与 evidence。

    Returns:
        (data, raw)。data 包含规范化后的状态及观测。raw 为逻辑名称到 bytes 的映射。

    Raises:
        KeyError: 回执或观测行缺少必需字段。
        ValueError: 状态组合、证据名、标识、数值或观测形状不符合协议。
        TypeError: 元数据不能编码为 JSON，或观测键无法作为去重标识。
    """
    if not isinstance(receipt, dict):
        raise ValueError("receipt must be an object")
    for key in ("plan_id", "attempt_id", "operation_id", "payload_sha256"):
        if key in receipt and receipt[key] != request[key]:
            raise ValueError("receipt does not identify the issued operation")
    raw = receipt["evidence"]
    _validate_raw(raw)
    data = _outcome(receipt)
    _validate_observations(data, raw)
    # Reject non-finite values and non-portable metadata.
    json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return data, raw


def _validate_raw(raw):
    """检查原始证据名的组成和字节类型，防止冲突路径侵占证据目录。

    Args:
        raw: 逻辑相对路径到 bytes 的字典。路径采用正斜线分层，首段 .conflicts 保留给引擎。

    Raises:
        ValueError: 数据类型错误，名称有空段、控制字符、反斜线、点路径，或一个文件名也是另一个路径的目录。
    """
    if not isinstance(raw, dict):
        raise ValueError("invalid evidence mapping")
    for key, value in raw.items():
        if (not isinstance(key, str) or not key or "\\" in key or any(ord(ch) < 32 for ch in key)
                or key.split("/", 1)[0] == ".conflicts"
                or any(p in (".", "..", "") for p in key.split("/"))
                or not isinstance(value, bytes)):
            raise ValueError("invalid raw evidence name or bytes")
        if any("/".join(key.split("/")[:i]) in raw for i in range(1, len(key.split("/")))):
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
    if "actual_target_id" in receipt:
        target = receipt["actual_target_id"]
        if target is not None and not (isinstance(target, str) and target):
            data.setdefault("identity_issues", []).append("invalid_actual_target_id")
            target = None
        data["actual_target_id"] = target
    if "actual_artifact_sha256" in receipt:
        sha = receipt["actual_artifact_sha256"]
        if sha is not None and not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
            data.setdefault("identity_issues", []).append("invalid_actual_artifact_sha256")
            sha = None
        data["actual_artifact_sha256"] = sha
    if (type(data["completed"]) is not bool
            or data["observation_end"] not in ("endpoint", "target_exit", "deadline", "prerequisite")
            or data["start_state"] not in ("confirmed", "not_started")
            or data["cleanup_state"] not in ("verified", "held_unknown", "not_needed")
            or data["target_state"] not in ("running", "exited", "absent", "unknown", "not_started")
            or data["target_exit"] is not None and type(data["target_exit"]) is not int):
        raise ValueError("invalid outcome")
    if (data["completed"] and (data["start_state"] != "confirmed" or
                               data["observation_end"] not in ("endpoint", "target_exit"))
            or data["target_exit"] is not None and data["target_state"] != "exited"
            or data["observation_end"] == "prerequisite" and data["start_state"] != "not_started"):
        raise ValueError("inconsistent outcome")
    return data


def _validate_observations(data, raw):
    """按观测种类检验行结构、证据引用以及批次内的唯一性。

    Args:
        data: 含 checks 和 metrics 的规范化回执。检查行按名称、角色、窗口去重。
        raw: 原始证据映射。省略 evidence_refs 时将所有证据名视为该行的引用。

    Raises:
        KeyError: 观测行缺少必需字段。
        ValueError: 行结构或值非法，引用不存在、重复，或同一类观测的标识重复。
        TypeError: 提供的引用或标识成分无法用作集合键。
    """
    for collection in ("metrics", "checks"):
        items = data[collection]
        if not isinstance(items, list):
            raise ValueError("expected observation list")
        seen = set()
        for row in items:
            if not isinstance(row, dict):
                raise ValueError("expected observation object")
            refs = row.get("evidence_refs", list(raw))
            if (not isinstance(refs, list) or len(set(refs)) != len(refs)
                    or any(r not in raw for r in refs)):
                raise ValueError("observation refers to missing evidence")
            if collection == "checks":
                if not isinstance(row["key"], str) or not row["key"] or "value" not in row:
                    raise ValueError("invalid check")
                key = (row["key"], row.get("role"), row.get("window"))
            else:
                key = _metric_key(row)
            if key in seen:
                raise ValueError("duplicate observation")
            seen.add(key)


def _metric_key(row):
    """校验单条实时指标并生成回执内的去重标识。

    Args:
        row: 含指标名、版本、单位、覆盖度、原因码和观测数值的行。实时回执显式提供
            value、lower、upper 三项，缺失的数值用 None 表示。

    Returns:
        (metric_id, metric_version, window, observation_index)。省略的窗口为 None，序号默认为 0。

    Raises:
        KeyError: 描述或观测必填字段缺失。
        ValueError: 版本、覆盖度、数值形态、序号或描述字段无效。
    """
    if (not isinstance(row["metric_id"], str) or not row["metric_id"]
            or type(row["metric_version"]) is not int or row["metric_version"] < 1
            or not isinstance(row["unit"], str) or not row["unit"]
            or row["coverage"] not in ("none", "partial", "complete")
            or not isinstance(row["reason_code"], str)):
        raise ValueError("invalid metric descriptor")
    validate_values(row["observation_kind"], row["value"], row["lower"], row["upper"], row["metric_id"])
    index = row.get("observation_index", 0)
    if type(index) is not int or index < 0:
        raise ValueError("invalid observation_index")
    return row["metric_id"], row["metric_version"], row.get("window"), index
