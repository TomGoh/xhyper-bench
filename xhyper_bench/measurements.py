"""执行和报告共用的观测数值与公共字段约束。

实时回执和离线快照共用检查与指标的字段约束及唯一键。
上层依据冻结计划决定观测是否满足比较条件。
"""

import math
import re

SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
OPERATION_FIELDS = ("plan_id", "attempt_id", "operation_id", "payload_sha256")
SLOT_FIELDS = ("slot_id", "block_id", "variant_id", "case_id", "case_version",
               "instance_id", "target_id", "adapter")


def validate_slot_owner(row, slot):
    """显式归属须与冻结计划格相同，旧计划以用例标识作为实例标识。"""
    for field in SLOT_FIELDS:
        if field not in row:
            continue
        expected = slot.get(field, slot.get("case_id") if field == "instance_id" else None)
        if type(row[field]) is not type(expected) or row[field] != expected:
            raise ValueError(f"{field} owner mismatch for {row.get('attempt_id')}")


def is_control_evidence_path(path):
    """判断证据路径是否属于控制面生命周期/清理/恢复记录，不能充当正式指标的测量来源。"""
    if not isinstance(path, str) or not path:
        return True
    parts = [p for p in path.split("/") if p]
    if not parts:
        return True
    rel_parts = parts[3:] if len(parts) >= 4 and parts[0] == "attempts" and parts[2] == "raw" else parts
    if not rel_parts:
        return True
    control = {"preflight", "lifecycle", "cleanup", "recovery"}
    return (rel_parts[-1] in {f"{name}.json" for name in control}
            or any(part in control for part in rel_parts[:-1]))


def is_sha256_hex(value):
    """判断值是否为 64 位小写十六进制 SHA-256 摘要字符串。"""
    return isinstance(value, str) and bool(SHA256_HEX_RE.fullmatch(value))


def validate_clock_domain(value, *, plan_id=None, attempt_id=None, metric_id=None):
    """校验可选的 clock_domain 字段必须为 None 或非空字符串。

    Args:
        value: 指标行中的 clock_domain 字段值。
        plan_id: 可选计划标识，用于生成可定位的错误消息。
        attempt_id: 可选尝试标识，用于生成可定位的错误消息。
        metric_id: 可选指标标识，用于生成可定位的错误消息。

    Returns:
        合法的原值（None 或非空字符串）。

    Raises:
        ValueError: clock_domain 非 None 且不是非空字符串。
    """
    if value is None:
        return None
    if isinstance(value, str) and value.strip():
        return value
    parts = []
    if plan_id is not None:
        parts.append(f"plan={plan_id}")
    if attempt_id is not None:
        parts.append(f"attempt={attempt_id}")
    if metric_id is not None:
        parts.append(f"metric={metric_id}")
    context = f" ({', '.join(parts)})" if parts else ""
    raise ValueError(f"invalid clock_domain{context}: {value!r}")


def _number(value):
    """判断该值是否为可参与观测的有限 Python 整数或浮点数，布尔值单独排除。

    Python 整数本身恒为精确有限值，避免经由 float 转换导致大整数（如 10**400）触发 OverflowError。

    Args:
        value: 待检的标量。

    Returns:
        类型和有限性都满足时为 True。
    """
    return type(value) is int or (type(value) is float and math.isfinite(value))


def validate_values(kind, value, lower, upper, metric_id):
    """验证点值、闭区间、右删失下界、竞争事件或未知观测的字段组合。

    Args:
        kind: point、interval、right_censored、competing_event 或 unknown。
        value: 点值；其他种类使用 None。
        lower: 区间或右删失的有限下界；其他种类使用 None。
        upper: 有限区间的上界，必须大于等于下界；其他种类使用 None。
        metric_id: 在数值格式错误时用于定位指标的名称。

    Raises:
        ValueError: 观测类型未知，或值和边界的组合与类型不一致。
    """
    if kind == "point":
        valid = _number(value) and lower is None and upper is None
    elif kind == "interval":
        valid = value is None and _number(lower) and _number(upper) and lower <= upper
    elif kind == "right_censored":
        valid = value is None and _number(lower) and upper is None
    elif kind in ("competing_event", "unknown"):
        valid = value is None and lower is None and upper is None
    else:
        raise ValueError(f"unsupported observation kind {kind}")
    if not valid:
        raise ValueError(f"invalid {kind} observation for {metric_id}")


def valid_components(components):
    """判断组件清单是否将非空名称映射到规范的 SHA-256 摘要。"""
    return isinstance(components, dict) and all(
        isinstance(name, str) and name.strip() and is_sha256_hex(value)
        for name, value in components.items()
    )


def observation_key(table, row, *, historical=False):
    """先验证观测字段再生成可哈希的尝试内唯一键。旧快照可以省略空数值字段。"""
    if not isinstance(row, dict):
        raise ValueError("expected observation object")
    validate_clock_domain(row.get("clock_domain"), plan_id=row.get("plan_id"),
                          attempt_id=row.get("attempt_id"), metric_id=row.get("metric_id"))
    extra_fields = ("start_event", "end_event") if table == "metrics" else ("status",)
    for field in ("role", "window", "stage", "metric_id", *extra_fields):
        value = row.get(field)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"invalid {field}")
    index = row.get("observation_index", 0)
    if type(index) is not int or index < 0:
        raise ValueError("invalid observation_index")

    if table == "checks":
        if not isinstance(row.get("key"), str) or not row["key"].strip() or "value" not in row:
            raise ValueError("invalid check")
        return (row["key"], row.get("role"), row.get("window"), row.get("stage"),
                row.get("metric_id"), index)

    if table != "metrics":
        raise ValueError(f"unexpected observation table {table}")
    if (not row.get("metric_id") or type(row.get("metric_version")) is not int
            or row["metric_version"] < 1 or not isinstance(row.get("unit"), str)
            or not row["unit"].strip() or row.get("coverage") not in ("none", "partial", "complete")
            or not isinstance(row.get("reason_code"), str)):
        raise ValueError("invalid metric descriptor")
    if not historical and not {"value", "lower", "upper"} <= row.keys():
        raise ValueError("metric must supply value, lower and upper")
    validate_values(row.get("observation_kind"), row.get("value"), row.get("lower"),
                    row.get("upper"), row["metric_id"])
    return row["metric_id"], row["metric_version"], row.get("window"), index
