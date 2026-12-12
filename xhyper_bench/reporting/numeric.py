"""报告和趋势共用的数值口径。

整数计数的加减和分位数插值先用整数或有理数完成，避免把大整数转换成
浮点数后再求差。比例和含浮点读数的估计采用有限浮点数。
"""
import math
from fractions import Fraction


def _as_float(value):
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError("statistic exceeds the finite floating-point range") from exc
    if not math.isfinite(result):
        raise ValueError("statistic exceeds the finite floating-point range")
    return result


def _number(value):
    """把计数估计发布为精确整数或可表示的小数。拒绝将半个计数舍去。"""
    if isinstance(value, Fraction):
        if value.denominator == 1:
            return value.numerator
        result = _as_float(value)
        if result.is_integer():
            raise ValueError("insufficient precision for a fractional counter statistic")
        return result
    return value if type(value) is int else _as_float(value)


def median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    high = ordered[mid]
    if len(ordered) % 2:
        return high
    low = ordered[mid - 1]
    if type(low) is int and type(high) is int:
        total = low + high
        if total % 2 == 0:
            return total // 2
        return _number(Fraction(total, 2))
    low, high = _as_float(low), _as_float(high)
    total = low + high
    return total / 2 if math.isfinite(total) else low / 2 + high / 2


def _interpolate(ordered, q):
    """在两个次序统计量之间精确插值，q 使用十进制分位点。"""
    pos = Fraction(str(q)) * (len(ordered) - 1)
    left = int(pos)
    if left == pos:
        return ordered[left]
    lo, hi = ordered[left:left + 2]
    weight = pos - left
    value = Fraction(lo) * (1 - weight) + Fraction(hi) * weight
    return value if type(lo) is int and type(hi) is int else _as_float(value)


def percentile(ordered, q):
    return _number(_interpolate(ordered, q))


def difference(value, baseline):
    """两个整数相减保留精度。浮点运算不发布无穷值。"""
    if type(value) is float or type(baseline) is float:
        value, baseline = _as_float(value), _as_float(baseline)
    return _number(value - baseline)


def interquartile_range(ordered):
    return difference(_interpolate(ordered, 0.75), _interpolate(ordered, 0.25))


def percent(numerator, denominator):
    """百分比按先取差再除的顺序计算，避免相近整数相除后丢失增量。"""
    if type(numerator) is int and type(denominator) is int:
        return _as_float(Fraction(100 * numerator, denominator))
    return _as_float(100 * (_as_float(numerator) / _as_float(denominator)))


def relative_change(value, baseline, enabled):
    if enabled and baseline > 0:
        return percent(difference(value, baseline), baseline)
    return None
