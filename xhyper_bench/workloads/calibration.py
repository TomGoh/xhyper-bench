"""重放时钟校准和不确定性敏感性。时间均为纳秒，附加误差分别应用到两个节点。"""
from statistics import median

from . import coexistence as co


def uncertainty(clock, start, end):
    """报告偏移包络与恒定相对频差的可行区间。后者不约束瞬态漂移。"""
    low, high = co._bounds(clock, start, end)
    rtts = [b - a for a, _, b in clock["before"] + clock["after"]]
    # At remote times t and u, the corresponding controller stamps must
    # lie inside [a,b] and [c,d]. Do not assume symmetric transport latency.
    lows, highs = [], []
    for a, t, b in clock["before"]:
        for c, u, d in clock["after"]:
            if u <= t:
                raise ValueError("clock reversal")
            lows.append(1e6 * ((c - b) - (u - t)) / (u - t))
            highs.append(1e6 * ((d - a) - (u - t)) / (u - t))
    interval = [max(lows), min(highs)]
    return dict(min_rtt=min(rtts), median_rtt=median(rtts), max_rtt=max(rtts),
                offset=[low, high], width=high-low, drift_budget_ppm=co.DRIFT_PPM,
                constant_skew_ppm=interval if interval[0] <= interval[1] else None)


def analyze(raw, name, params, role, mode, cpu, mib, margins):
    """按原始样本逐窗复算。额外误差只能拓宽区间，不能替换实际判据。"""
    if mode not in ("memory", "idle"):
        raise ValueError("dual clocks required")
    if any(type(d) is not int or d < 0 for d in margins):
        raise ValueError("expected nonnegative integer margins")
    windows = []
    try:
        co.evaluate(raw, name, params, role, mode, cpu, mib, evidence=windows)
    except co.UnverifiedWindows:
        pass  # Completely rejected measurements still belong in the denominator.
    if not windows or windows != raw["windows"]:
        raise ValueError("unverified window evidence")
    peer = raw["peer"]
    other = "guest" if role == "host" else "host"
    clocks = {role: uncertainty(raw[role], windows[0]["start_ns"], windows[-1]["end_ns"]),
              other: uncertainty(raw[other], peer["start"], peer["end"])}
    lo, hi = clocks[role]["offset"]
    left, right = clocks[other]["offset"]
    results = []
    for window in windows:
        start, end = window["start_ns"], window["end_ns"]
        reasons = {}
        for delta in margins:
            reasons[str(delta)] = co.window_evidence(
                start, end, (lo-delta, hi+delta), (left-delta, right+delta), peer)["reason"]
        results.append(dict(iteration=window["iteration"], field=window["field"], duration=end-start,
                            reason=window["reason"], extra_ns=reasons))
    return dict(clocks=clocks, windows=results)
