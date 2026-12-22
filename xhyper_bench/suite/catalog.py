"""Portable actions and profiles. Each case owns its complete allocation lifetime."""

from collections import defaultdict
from ..field_session import number
from ..workloads import tools
from ..workloads.field import ROLES
from ..resident_tools import SCENE

FIELD = {
    "compute": ("compute", "primitives"),
    "scheduling": ("ipc", "activity", "wake"),
    "memory": ("occupancy", "walk", "lifecycle", "resident"),
    "wake-placement": ("wake-peer",),
    "bracket": ("bracket", "bookend"),
    "concurrent": ("copy", "integer", "dependent"),
    "mixed": ("compute-memory", "storage-memory", "pulse", "futex-memory", "steady"),
    "storage": ("io", "aliases"),
    "network": ("tcp",),
}
PLACEMENTS = {"same": (2, 2), "within": (2, 1), "across": (2, 5), "reverse": (5, 2)}
EXTRA = {
    "coremark": ["coremark"],
    "netperf": ["netperf"],
    "fio": ["fio-read", "fio-write", "fio-seq"],
    "fs-mark": ["fs-mark"],
    "iperf3": ["iperf3"],
    "graphics": ["egl"],
    "glmark2": ["glmark2"],
    "media": ["video", "audio"],
}


def catalog():
    result = defaultdict(list)
    for role in ROLES:
        for original in tools.CASES:
            key = "installed." + role + "." + original[5:]
            result["installed"].append(key)
            if original in (
                "host.syscall",
                "host.pipe",
                "host.context-switch",
                "host.process",
                "host.memory.latency",
            ):
                group = "lmbench"
            else:
                group = {"cpu": "unixbench", "memory": "stream", "timer": "cyclictest"}.get(
                    original.split(".")[1]
                )
                group = group or ("hackbench" if original.endswith(".contention") else "schbench")
            result[group].append(key)
        for group, names in FIELD.items():
            for name in names:
                if name in ("copy", "tcp") and role == "guest":
                    continue
                result[group].append(f"field.{role}.{name}")
        for group, names in EXTRA.items():
            if group in ("media", "glmark2") and role != "guest":
                continue
            result[group].extend(f"external.{role}.{name}" for name in names)
    result["smoke"] = ["field.host.copy", "field.guest.pulse", "field.host.lifecycle"]
    result["external"] = [item for group in EXTRA for item in result[group]]
    result["field"] = [item for group in FIELD for item in result[group]]
    result["all"] = result["field"] + result["installed"] + result["external"]
    return dict(result)


def compose(select, placements=("across",), repeats=1, policy=1):
    suites = catalog()
    if not 1 <= repeats <= 8 or policy not in (0, 1) or not placements:
        raise ValueError("invalid suite size or page policy")
    cases = []
    names = list(dict.fromkeys(item for key in select for item in suites.get(key, [key])))
    if not names or any(key not in suites["all"] for key in names):
        raise ValueError("unknown suite or case")
    for key in names:
        kind, role, name = key.split(".", 2)
        for place in dict.fromkeys(placements):
            host, guest = PLACEMENTS[place]
            cpu, peer = (host, guest) if role == "host" else (guest, host)
            p = dict(cpu=cpu, peer_cpu=peer)
            if kind == "field":
                p.update(policy=policy)
                if name == "compute" and cpu > 4:
                    p["cpu"] = 4  # four consecutive online workers in the upper cluster
            if kind == "installed":
                defaults = tools.validate("host." + name, {})
                options = dict(
                    copies=1,
                    repetitions=3,
                    seconds=12 if name == "scheduler.wakeup" else 5,
                    loops=2000 if name == "timer.latency" else 100,
                    groups=1,
                    period_us=1000,
                )
                p.update({k: v for k, v in options.items() if k in defaults})
            cases.append(dict(case_id=key, case_version=1, instance_id=key + "." + place, parameters=p))
    if len(cases) * repeats > 512:
        raise ValueError("split large campaigns")
    return dict(
        schema_version=1,
        scenario=SCENE,
        analysis_set="diagnostic",
        pairing="paired",
        order_seed=13,
        max_attempts_per_slot=1,
        cases=cases,
        blocks=[dict(block_id=f"round{i}", variant_order=["installed"]) for i in range(repeats)],
        variants=dict(
            installed=dict(
                target="tablet",
                artifact_set="installed",
                variant_conditions={"host.mode": "resident", "guest.mode": "resident"},
            )
        ),
    )


def phases(slot):
    _, front, name = slot["case_id"].split(".", 2)
    other = "guest" if front == "host" else "host"
    p = slot["parameters"]
    cpu = {front: p["cpu"], other: p["peer_cpu"]}
    order = [front, other]
    plan = []

    def spec(r, op, a=0, b=0):
        return r, dict(op=op, cpu=cpu[r], a=a, b=b)

    def add(label, *actions, sync=False, observe=True, pause=0):
        plan.append(dict(name=label, requests=dict(actions), simultaneous=sync, observe=observe, pause=pause))

    def each(label, op, a=0, b=0, **opts):
        add(label, *(spec(r, op, a, b) for r in order), **opts)

    def prepare():
        each("map", "map", 16, p["policy"], observe=False)
        each("init", "touch", observe=False)

    def dual(a, b):
        for request in (a, b):
            add("job-solo-" + request[0], request)
        add("job-dual", a, b, sync=True)

    def mixed(job, peer):
        add("before", job)
        add("loaded", job, peer, sync=True)
        add("free-peer", spec(other, "release"))
        add("recover", job, pause=0.3)
        add("free", spec(front, "release"), observe=False)

    if name == "compute":
        for kind in (0, 1):
            for n in (1, 2, 4):
                add(f"compute-{kind}-{n}", spec(front, "compute", n, kind))
    elif name == "primitives":
        for op, n in (("thread", 64), ("fork", 32), ("syscall", 128)):
            add(op, spec(front, op, n))
    elif name in ("ipc", "activity", "wake"):
        ops = {"ipc": ["pipe", "futex"], "activity": ["pipebusy", "futexbusy"], "wake": ["timer"]}
        for op in ops[name]:
            add(op, spec(front, op, cpu[other], 1000))
    elif name == "wake-peer":
        # Hold the two IPC participants fixed while moving the copy worker
        # between the responder and its same-cluster neighbour, in ABBA order.
        prepare()
        responder = cpu[other]
        cluster = (0, 1, 2) if responder < 4 else (4, 5, 6)
        spare = next(c for c in reversed(cluster) if c not in (responder, cpu[front]))
        request = spec(front, "futex", responder, 2048)
        add("before", request)
        for i, place in enumerate((responder, spare, spare, responder)):
            load = dict(op="copy", a=4096, b=0, cpu=place)
            add("paired-" + str(i), request, (other, load), sync=True, pause=0.25)
        add("free-peer", spec(other, "release"))
        add("recover", request, pause=0.5)
        add("free", spec(front, "release"), observe=False)
    elif name == "tcp":
        add("tcp", spec("host", "network", 39721, 1), spec("guest", "network", 39721, 0))
    elif name == "io":
        add("io", spec(front, "io"))
    elif name == "aliases":
        add("map", spec(front, "map", 16, 2), observe=False)
        for op in ("touch", "private", "shared", "release"):
            add(op, spec(front, op))
    elif name == "lifecycle":
        for stagger in (True, False):
            tag = "stagger" if stagger else "sync"
            each(tag + "-map", "map", 64, p["policy"], observe=False)
            for op in ("touch", "repeat", "drop", "refault", "release"):
                a = 256 if op == "repeat" else 0
                if stagger:
                    for r in order:
                        add(tag + "-" + op + "-" + r, spec(r, op, a), pause=0.05)
                else:
                    each(tag + "-" + op, op, a, sync=op in ("touch", "repeat", "refault"))
    elif name == "occupancy":
        run = spec(front, "copy", 768)
        add("map", spec(front, "map", 16, p["policy"]), observe=False)
        add("warm", spec(front, "touch"), observe=False)
        add("control", run, spec(other, "sample"))
        add("peer-map", spec(other, "map", 64, p["policy"]), observe=False)
        add("allocate", spec(other, "touch"))
        add("held", run, spec(other, "sample"))
        mixed(run, spec(other, "copy", 2048))
    elif name == "storage-memory":
        each("reserve", "map", 16, p["policy"], observe=False)
        each("fault", "touch", observe=False)
        add("replace", spec(front, "release"), observe=False)
        add("map", spec(front, "map", 16, 3), observe=False)
        add("touch", spec(front, "touch"), observe=False)
        add("sync", spec(front, "sync"), observe=False)
        for direct in (0, 1):
            read = spec(front, "read", 256 if direct else 1024, direct)
            add(f"held-{direct}", read)
            add(f"busy-{direct}", read, spec(other, "copy", 2048), sync=True)
        each("free", "release")
    elif name in ("bracket", "bookend"):
        prepare()
        a = spec(front, "integer") if name == "bracket" else spec(front, "copy", 1024)
        b = spec(other, "copy", 1024)
        dual(a, b)
        for request in (b, a):
            add("recheck-" + request[0], request)
        each("release", "release", observe=False)
    elif name == "walk":
        prepare()
        add("prepare", spec(front, "prepare"), observe=False)
        add("walk", spec(front, "walk", 4))
        each("release", "release", observe=False)
    elif name == "steady":
        for i in range(2):
            prepare()
            add(f"rest-{i}", spec(front, "copy", 768))
            add(f"work-{i}", spec(front, "copy", 768), spec(other, "copy", 1024), sync=True)
            add(f"pulse-{i}", spec(front, "timer", 0, 250), spec(other, "copy", 3072), sync=True)
            add(f"free-peer-{i}", spec(other, "release"))
            add(f"recover-{i}", spec(front, "copy", 768), pause=1)
            add(f"free-{i}", spec(front, "release"), observe=False)
    else:
        prepare()
        if name in ("copy", "integer", "dependent", "resident"):
            if name == "dependent":
                add("build", spec(front, "prepare"), observe=False)
            job = {
                "copy": ("copy", 1024),
                "integer": ("integer", 0),
                "resident": ("repeat", 512),
                "dependent": ("walk", 4),
            }[name]
            dual(spec(front, *job), spec(other, "copy", 1024))
            each("release", "release", observe=False)
        elif name in ("compute-memory", "pulse", "futex-memory"):
            job = {
                "compute-memory": spec(front, "integer"),
                "pulse": spec(front, "timer", 0, 250),
                "futex-memory": spec(front, "futex", cpu[other], 1500),
            }[name]
            mixed(job, spec(other, "copy", 3072))
        else:
            raise ValueError(name)
    return number(plan)
