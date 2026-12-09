"""执行和报告共用的观测数值约束。

kind 确定 value、lower、upper 的组合。实时回执与已有快照各自决定如何读取缺失字段，再用同一规则验证数值。单位、指标版本、采样覆盖和公平性由上层核对。
"""

import math


def _number(value):
    """判断该值是否为可参与观测的有限 Python 整数或浮点数，布尔值单独排除。

    Args:
        value: 待检的标量。

    Returns:
        类型和有限性都满足时为 True。
    """
    return type(value) in (float, int) and math.isfinite(value)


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
