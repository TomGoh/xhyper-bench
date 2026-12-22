"""Drive bounded xhb-field workers over two already verified stdio streams.

The owner enforces the lease, watchdogs, endpoint identity and cleanup. On
transport loss reconcile the saved issue record before starting a new run.
"""
from collections import Counter
from copy import deepcopy
import re
import time

from .android.stream import _send, _line, _clock
from .workloads.coexistence import object_json
from .workloads.field import ROLES

LEAD_NS = 200_000_000


def number(plan):
    """Independently number even repeated references to the same specification."""
    counters = Counter()
    numbered = []
    for phase in plan:
        item = deepcopy(phase)
        requests = item["requests"] = {}
        for role, spec in phase["requests"].items():
            if (role not in ROLES or not re.fullmatch("[a-z]+", spec["op"])
                    or not all(type(spec[k]) is int and 0 <= spec[k] < 2**32 for k in ("cpu", "a", "b"))
                    or spec["cpu"] > 7 or counters[role] >= 4096):
                raise ValueError("invalid field request")
            counters[role] += 1
            requests[role] = dict(spec, id=counters[role])
        if not requests or (item["simultaneous"] and len(requests) != 2):
            raise ValueError("missing phase endpoint")
        numbered.append(item)
    if not numbered:
        raise ValueError("empty field plan")
    return numbered


def exchange(streams, phase, checkpoint):
    """Return raw evidence. GO denotes a release, never proof of concurrency."""
    requests = phase["requests"]
    checkpoint("prepared", phase)
    for side, spec in requests.items():
        _send(streams[side], "{id} {cpu} {op} {a} {b}".format(**spec))
    armed = {}
    clocks = {}
    for side, spec in requests.items():
        label, n, stamp = _line(streams[side]).split()
        if label != "ARMED" or int(n) != spec["id"]:
            raise ValueError("unexpected receiver")
        armed[side] = [int(n), int(stamp)]
    for side in requests:
        clocks[side] = dict(before=_clock(streams[side]))
    checkpoint("issued", phase)
    release = time.monotonic_ns()
    start = release + LEAD_NS if phase["simultaneous"] else 0
    targets = {}
    for side, spec in requests.items():
        if spec["op"] == "network" and not spec["b"]:
            time.sleep(0.15)
        sent, remote, received = min(clocks[side]["before"], key=lambda row: row[2] - row[0])
        targets[side] = start + remote - (sent + received) // 2 if start else 0
        _send(streams[side], f'GO {spec["id"]} {targets[side]}')
    replies = {side: object_json(_line(streams[side])) for side in requests}
    for side in requests:
        clocks[side]["after"] = _clock(streams[side])
    return dict(armed=armed, targets=targets, release_ns=release, planned_start_ns=start,
                replies=replies, clocks=clocks, name=phase["name"])
