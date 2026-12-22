"""双端探针的公共负载和复算协议。

在两端工作前后分别用控制端单调时钟夹住远端采样点。只有最坏偏移下仍位于
正式计时窗内部的进度才计数。启动、分配、预热及计时后的校验均不算重叠。
"""
from bisect import bisect_left, bisect_right
from copy import deepcopy
import json

from . import probes

CASES = tuple(k for k in probes.CASES if k.startswith("host.memory.") or k == "host.cpu.fixed") + tuple(probes.NODE_CASES)
# A bound for each node relative to the controller, not an estimated correction.
DRIFT_PPM = 500
MAX_GAP_NS = 20_000_000


def descriptor(name, role):
    """两侧复用同一负载和参数校验，按执行角色命名指标、时钟域。"""
    if name not in CASES or role not in ("host", "guest"):
        raise ValueError("unsupported workload")
    case = deepcopy((probes.NODE_CASES if name in probes.NODE_CASES else probes.CASES)[name])
    metrics = {}
    for key, definition in case["metrics"].items():
        definition.update(role=role, allowed_observation_kinds=["point"])
        definition.setdefault("evidence_scope", "iteration")
        if name == "host.memory.mapping":
            definition.update(allowed_observation_kinds=["point", "unknown"],
                              required_conditions=[role + ".window_verified"])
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
            or any(b - a < 100000 for a, b in zip([peer["start"], *events], events))
            or peer["copies"] < len(events)
            or (mode == "idle" and (events or peer["copies"]))):
        raise ValueError("invalid progress")
    return events


def pin_result(raw, name, params):
    """诊断只核验接口、数据和释放，不从一次成功推断内核内部迁移。"""
    data = object_json(raw["output"])
    expected = list(probes.validate(name, params).values())
    if (name not in probes.PIN_CASES or data["case"] != name or data["version"] != 1
            or not _uint(data["version"]) or not _uint(data["page_size"])
            or data["page_size"] not in (4096, 16384, 65536)
            or data["args"] != expected or not all(map(_uint, data["args"]))
            or not _uint(data["elapsed_ns"]) or not data["elapsed_ns"]):
        raise ValueError("invalid diagnostic response")
    ((start,),) = raw["starts"]
    if not _uint(start):
        raise ValueError("missing origin")
    end = start + data["elapsed_ns"]
    _bounds(raw["host"], start, end)
    cpus = [params["cpu"]] + ([params["second_cpu"]] if name == probes.SHARED else [])
    workers = data["workers"]
    if not isinstance(workers, list) or len(workers) != len(cpus):
        raise ValueError("missing worker")
    if (any(not _uint(w["tid"]) or not w["tid"] for w in workers)
            or len({w["tid"] for w in workers}) != len(workers)
            or workers[0]["tid"] != raw["host"]["pid"]):
        raise ValueError("unbound pin worker")
    result = dict(pages=params["pages"], bytes_per_worker=params["pages"] * data["page_size"],
                  migration_triggered=None, api_completed=False, registration_calls_overlap=None)
    for cpu, w in zip(cpus, workers):
        if (not _uint(w["cpu"]) or w["cpu"] != cpu or type(w["verified"]) is not bool
                or not all(type(w[k]) is int for k in ("setup", "pin", "read", "release"))
                or not _uint(w["start"]) or not _uint(w["end"])):
            raise ValueError("invalid worker status")
        if not w["setup"] and not start <= w["start"] < w["end"] <= end:
            raise ValueError("request outside window")
    if "vmpin_before_kib" in data or "vmpin_after_kib" in data:
        a, b = data["vmpin_before_kib"], data["vmpin_after_kib"]
        if not _uint(a) or not _uint(b):
            return dict(result, status="residual_unknown")
        result["vmpin_delta_kib"] = b - a
        # VmPin is process-wide. Do not sum the two observations of a shared pair.
        if any("held_kib" in w for w in workers):
            held = [w["held_kib"] for w in workers]
            if any(type(v) is not int or v < -1 for v in held):
                raise ValueError("invalid held memory accounting")
            result["held_delta_kib"] = [v - a if v >= 0 else None for v in held]
        if b != a:
            return dict(result, status="pin_residual")
        for w in workers:
            if not w["pin"] and (not _uint(w["release_start"]) or not _uint(w["release_end"])
                    or not w["end"] <= w["release_start"] < w["release_end"] <= end):
                raise ValueError("invalid release interval")
        if all(not w["pin"] for w in workers):
            if min(w["release_start"] for w in workers) < max(w["end"] for w in workers):
                raise ValueError("missing simultaneous ownership")
            result["pin_ns"] = [w["end"] - w["start"] for w in workers]
            result["release_ns"] = [w["release_end"] - w["release_start"] for w in workers]
    if any(not w["pin"] and w["release"] for w in workers):
        return dict(result, status="release_failed")
    if any(w["setup"] for w in workers):
        return dict(result, status="setup_unavailable" if all(
            w["setup"] in (0, -1, -2, -13, -38, -95) for w in workers) else "setup_failed")
    if any(w["pin"] for w in workers):
        return dict(result, status="pin_failed")
    if any(w["read"] or not w["verified"] for w in workers):
        return dict(result, status="verification_failed")
    if name == probes.SHARED:
        # A barrier proves simultaneous ownership, not simultaneous kernel execution.
        result["registration_calls_overlap"] = max(w["start"] for w in workers) < min(w["end"] for w in workers)
    return dict(result, status="api_verified", api_completed=True, elapsed_ns=data["elapsed_ns"])


def window_evidence(start, end, main_bounds, peer_bounds, peer):
    """按最坏时钟偏移核验单个连续窗口，不跨操作借用相邻进度。"""
    lo, hi = main_bounds
    left, right = peer_bounds
    if peer["start"] + right > start + lo or peer["end"] + left < end + hi:
        return dict(reason="peer_not_resident", points=0)
    if peer["mode"] == "idle":
        return dict(reason="verified", points=0)
    events = peer["events"]
    a = bisect_right(events, start + hi - left)
    b = bisect_left(events, end + lo - right)
    if b - a < 2:
        return dict(reason="insufficient_progress", points=max(0, b - a))
    gap = max(events[a] + right - start - lo, end + hi - events[b - 1] - left,
              max(events[i] - events[i - 1] + right - left for i in range(a + 1, b)))
    return dict(reason="progress_gap" if gap > MAX_GAP_NS else "verified", points=b - a, gap_ns=gap)


class UnverifiedWindows(ValueError):
    """所有计时窗已核验，但没有完整合格的指标。"""


def evaluate(raw, name, params, role, mode, cpu, mib, *, evidence=None):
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
    for iteration, (row, offsets) in enumerate(zip(samples, starts)):
        # Mapping reports touch, map, unmap. Only wall time encloses CPU counters.
        order = [1, 0, 2] if name == "host.memory.mapping" else [0]
        if not isinstance(offsets, list) or len(offsets) != len(order):
            raise ValueError("wrong subwindow count")
        for i in order:
            start = offsets[i]
            if not _uint(start) or start < last or not _uint(start + row[i]):
                raise ValueError("invalid sample order")
            last = start + row[i]
            windows.append((start, last, iteration, i))
    bounds = _bounds(raw[role], windows[0][0], last)
    counts = []
    if mode == "absent":
        if raw.get("peer") is not None or "guest" in raw:
            raise ValueError("unexpected peer")
    else:
        peer = raw["peer"]
        _progress(peer, mode, cpu, mib)
        peer_bounds = _bounds(raw["guest" if role == "host" else "host"], peer["start"], peer["end"])
        for start, end, iteration, field in windows:
            result = window_evidence(start, end, bounds, peer_bounds, peer)
            keys = list(values)
            if name == "host.memory.mapping":
                keys = ["host.memory." + ("touch_ns", "mmap_ns", "munmap_ns")[field]]
            if evidence is not None:
                evidence.append(dict(result, iteration=iteration, field=field, start_ns=start, end_ns=end,
                                     scope="batch" if name == probes.BATCH else "iteration"))
            if mode == "memory":
                counts.append(result["points"])
            if result["reason"] != "verified":
                # Never drop only the difficult iterations from an aggregate.
                for key in keys:
                    values[key] = None
    if all(v is None for v in values.values()):
        raise UnverifiedWindows("no verified metric")
    return {k.replace("host.", role + ".", 1): v for k, v in values.items()}, counts


def migration_result(raw, params):
    """只有不同目的节点、非空迁移请求、逐页成功状态和位置读回可证明普通迁移。"""
    data = object_json(raw["output"])
    args = probes.validate(probes.MOVE, params)
    pages, target = args["pages"], args["target_node"]
    if (data["case"] != probes.MOVE or data["version"] != 1 or not _uint(data["version"])
            or data["args"] != list(args.values()) or not all(map(_uint, data["args"]))
            or not _uint(data["page_size"]) or data["page_size"] not in (4096, 16384, 65536)
            or not all(type(data[k]) is int for k in ("pre", "rc", "post"))
            or not all(type(data[k]) is bool for k in ("requested", "verified"))
            or not _uint(data["elapsed_ns"])):
        raise ValueError("invalid migration receipt")
    for field in ("before", "moved", "after"):
        states = data[field]
        if not isinstance(states, list) or len(states) != pages or any(type(v) is not int for v in states):
            raise ValueError("incomplete page status")
    valid_source = data["pre"] == 0 and all(v >= 0 and v != target for v in data["before"])
    if data["requested"] != valid_source:
        raise ValueError("inconsistent destination")
    result = dict(api_completed=False, migration_triggered=None, retry_triggered=None, pages=pages)
    unavailable = (-38, -1, -13, -19, -95)
    if not data["verified"]:
        return dict(result, status="verification_failed")
    if not valid_source:
        return dict(result, status="query_failed" if data["pre"] and data["pre"] not in unavailable
                    else "setup_unavailable")
    if data["rc"] in unavailable:
        return dict(result, status="setup_unavailable")
    if data["rc"] or data["post"] or any(v != target for v in data["moved"] + data["after"]):
        return dict(result, status="move_failed" if data["rc"] else "move_unverified")
    ((start,),) = raw["starts"]
    if not _uint(start) or not data["elapsed_ns"]:
        raise ValueError("missing migration clock")
    _bounds(raw["host"], start, start + data["elapsed_ns"])
    return dict(status="migration_verified", api_completed=True, migration_triggered=True,
                retry_triggered=None, pages=pages, elapsed_ns=data["elapsed_ns"])
