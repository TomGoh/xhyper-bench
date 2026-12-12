"""执行和报告共用的观测数值与公共字段约束。

kind 确定 value、lower、upper 的组合。实时回执与已有快照各自决定如何读取缺失字段，再用同一规则验证数值、时钟域与组件摘要格式。单位、指标版本、采样覆盖和公平性由上层核对。
"""

import math
import re

SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")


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
