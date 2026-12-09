"""Measurement shapes shared by adapter receipts and exported observations."""

import math


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def validate_values(kind, value, lower, upper, metric_id):
    """Verify the numeric fields of a point, interval, censored or absent measurement."""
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
