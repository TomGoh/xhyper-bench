"""双端探针的公共负载和复算协议。

在两端工作前后分别用控制端单调时钟夹住远端采样点。只有最坏偏移下仍位于
正式计时窗内部的进度才计数。启动、分配、预热及计时后的校验均不算重叠。
"""
from bisect import bisect_left, bisect_right
from copy import deepcopy
import json

from . import probes

CASES = tuple(k for k in probes.CASES if k.startswith("host.memory.") or k == "host.cpu.fixed")
# A bound for each node relative to the controller, not an estimated correction.
DRIFT_PPM = 500
MAX_GAP_NS = 20_000_000


def descriptor(name, role):
    """两侧复用同一负载和参数校验，按执行角色命名指标、时钟域。"""
    if name not in CASES or role not in ("host", "guest"):
        raise ValueError("unsupported workload")
    case = deepcopy(probes.CASES[name])
    metrics = {}
    for key, definition in case["metrics"].items():
        definition.update(role=role, allowed_observation_kinds=["point"])
        definition["clock_type"] = definition["clock_type"].replace("host.", role + ".", 1)
        metrics[key.replace("host.", role + ".", 1)] = definition
    case["metrics"] = metrics
    return case


def object_json(line):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("duplicate key")
        return obj
    return json.loads(line, object_pairs_hook=unique)


def _uint(x):
    return type(x) is int and 0 <= x < 2**64


def _bounds(clock, start, end):
    """将节点时钟转至控制端时钟的偏移区间。交集为空意味着跳时或漂移超界。"""
    if not start < end:
        raise ValueError("empty measurement")
    lower, upper = [], []
    previous = 0
    for phase in ("before", "after"):
        if not clock[phase]:
            raise ValueError("missing clock exchanges")
        for sent, remote, received in clock[phase]:
            if (not all(map(_uint, (sent, remote, received))) or not previous <= sent <= received
                    or (remote > start if phase == "before" else remote < end)):
                raise ValueError("invalid clock exchange")
            previous = received
            # Round outwards, also accounting for integer nanosecond resolution.
            margin = max(abs(remote - start), abs(remote - end)) * DRIFT_PPM // 1_000_000 + 1
            lower.append(sent - remote - margin)
            upper.append(received - remote + margin)
    if max(lower) > min(upper):
        raise ValueError("clock discontinuity")
    return max(lower), min(upper)


def _progress(peer, mode, cpu, mib):
    if (peer["mode"] != mode or not all(_uint(peer[k]) for k in ("cpu", "mib", "start", "end", "copies"))
            or peer["cpu"] != cpu or peer["mib"] != mib or peer["start"] >= peer["end"]):
        raise ValueError("wrong peer settings")
    events = peer["events"]
    if (not isinstance(events, list) or len(events) > 300000 or not all(map(_uint, events))
            or any(a >= b for a, b in zip([peer["start"], *events], [*events, peer["end"]]))
            or peer["copies"] < len(events)
            or (mode == "idle" and (events or peer["copies"]))):
        raise ValueError("invalid progress")
    return events


def evaluate(raw, name, params, role, mode, cpu, mib):
    """复算原生样本，并返回按样本和子区间排列的进度计数及公共指标。"""
    if mode not in ("absent", "idle", "memory") or (role == "guest" and mode == "absent"):
        raise ValueError("invalid treatment")
    values = probes.parse(name, params, raw["output"])
    data = object_json(raw["output"])
    samples = data["samples"]
    starts = raw["starts"]
    if not isinstance(starts, list) or len(starts) != len(samples):
        raise ValueError("missing sample windows")
    windows = []
    last = 0
    for row, offsets in zip(samples, starts):
        # Mapping reports touch, map, unmap. Only wall time encloses CPU counters.
        order = [1, 0, 2] if name == "host.memory.mapping" else [0]
        if not isinstance(offsets, list) or len(offsets) != len(order):
            raise ValueError("wrong subwindow count")
        for i in order:
            start = offsets[i]
            if not _uint(start) or start < last or not _uint(start + row[i]):
                raise ValueError("invalid sample order")
            last = start + row[i]
            windows.append((start, last))
    lo, hi = _bounds(raw[role], windows[0][0], last)
    counts = []
    if mode == "absent":
        if raw.get("peer") is not None or "guest" in raw:
            raise ValueError("unexpected peer")
    else:
        peer = raw["peer"]
        events = _progress(peer, mode, cpu, mib)
        left, right = _bounds(raw["guest" if role == "host" else "host"], peer["start"], peer["end"])
        for start, end in windows:
            if peer["start"] + right > start + lo or peer["end"] + left < end + hi:
                raise ValueError("peer not resident throughout sample")
            if mode == "idle":
                continue
            # A peer timestamp t may occur anywhere in [t+left,t+right].
            a = bisect_right(events, start + hi - left)
            b = bisect_left(events, end + lo - right)
            if b - a < 2:
                raise ValueError("insufficient in-window progress")
            if (events[a] + right - start - lo > MAX_GAP_NS
                    or end + hi - events[b - 1] - left > MAX_GAP_NS
                    or any(events[i] - events[i - 1] + right - left > MAX_GAP_NS for i in range(a+1, b))):
                raise ValueError("progress gap")
            counts.append(b - a)
    return {k.replace("host.", role + ".", 1): v for k, v in values.items()}, counts
