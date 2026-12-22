"""Primary Linux 用户态探针。每份回执绑定执行参数，保留逐轮原值供离线复算。"""

import json
from statistics import median

from ..planning.validation import checked_value

PROGRAM = "/usr/bin/xhb-probe"
_SHA256 = "30e14955ebf1352266dc2ff8067e68104607e750abb9d3b36582b8af909fcb58"


def _integer(default, low, high):
    return {"type": "integer", "default": default, "minimum": low, "maximum": high}


def _metric(name, unit):
    if name == "host.cpu.sha256_process_cpu_ns":
        clock = "host.wait4"
    elif unit in ("B", "count", "ratio"):
        clock = "host.count"
    else:
        clock = "host.monotonic"
    neutral = unit == "B" or name in ("host.timer.event.reads", "host.timer.event.expirations")
    return dict(unit=unit, metric_version=1, ratio_scale=True, clock_type=clock,
                direction="neutral" if neutral else "higher" if unit == "B/s" else "lower")


def _case(metrics, *, tail=False, **extra):
    # Insertion order below is the probe's argv protocol, independent of frozen JSON key order.
    return {
        "timeout_s": 120,
        "parameters": {
            "cpu": _integer(0, 0, 1023),
            "warmup": _integer(10 if tail else 1, 0, 1024),
            "repetitions": _integer(1000, 100, 4096) if tail else _integer(5, 1, 4096),
            **extra,
        },
        "metrics": {key: _metric(key, unit) for key, unit in metrics.items()},
    }


def _latency(prefix):
    return {f"{prefix}.{field}_ns": "ns" for field in ("median", "p95", "p99", "max")}


_SIZE = _integer(16384, 64, 131072)
CASES = {
    "host.cpu.fixed": _case({
        "host.cpu.sha256_elapsed_ns": "ns",
        "host.cpu.sha256_process_cpu_ns": "ns",
        "host.cpu.sha256_bytes": "B",
    }),
    "host.memory.first-touch": _case({
        "host.memory.first_touch_ns": "ns",
        "host.memory.first_touch_ns_per_page": "ns/page",
    }, size_kib=_SIZE),
    "host.memory.mapping": _case({
        "host.memory.mmap_ns": "ns",
        "host.memory.touch_ns": "ns",
        "host.memory.munmap_ns": "ns",
    }, size_kib=_SIZE),
    "host.memory.random": _case({"host.memory.random_ns_per_access": "ns/access"},
                                size_kib=_SIZE, seed=_integer(42, 1, 2**32 - 1)),
    "host.memory.page-stride": _case(
        {"host.memory.stride_ns_per_access": "ns/access"},
        size_kib=_SIZE,
        stride_bytes={"type": "integer", "values": [64, 4096, 65536, 2097152], "default": 4096},
    ),
    "host.timer.event": _case({
        **_latency("host.timer.event"),
        "host.timer.event.reads": "count",
        "host.timer.event.expirations": "count",
        "host.timer.event.missed_periods": "count",
        "host.timer.event.missed_ratio": "ratio",
    }, tail=True, interval_us=_integer(1000, 100, 10000)),
    **{name: _case(_latency(name), tail=True, peer_cpu=_integer(1, 0, 1023))
       for name in ("host.ipc.pipe", "host.ipc.futex")},
    **{name: _case({name + "_ns": "ns"})
       for name in ("host.vm.open", "host.vm.create", "host.vm.close")},
    "host.vm.memory-register": _case({"host.vm.register_ns": "ns"}, size_kib=_SIZE),
}


COPY = "host.memory.copy"
DEPENDENT = "host.memory.dependent"
PAGE_WORK = ("host.memory.cow", "host.memory.shared", "host.memory.refault")
ACCOUNTED = (COPY, DEPENDENT, *PAGE_WORK)
for _name in ACCOUNTED:
    _extra = {}
    if _name == COPY:
        _metrics = {"host.memory.copy_Bps": "B/s", "host.memory.copy_bytes": "B"}
        _extra["passes"] = _integer(4, 1, 64)
    elif _name == DEPENDENT:
        _metrics = {"host.memory.dependent_ns_per_access": "ns/access"}
        _extra["seed"] = _integer(42, 1, 2**32 - 1)
    else:
        _metrics = {_name+"_ns_per_page": "ns/page"}
    _spec = _case(_metrics, size_kib=_integer(8192, 64, 32768), **_extra)
    _spec["parameters"]["warmup"]["maximum"] = 8
    _spec["parameters"]["repetitions"]["maximum"] = 256
    CASES[_name] = _spec


def accounting(name, args, page_size):
    """每个正式样本的有效字节、依赖访问或实际写页数，以及独立计算的校验值。"""
    size = args["size_kib"] * 1024
    if name == COPY:
        checksum = sum(((j * 73 + 19) % 256) * (j + 1) for j in range(256))
        return size * args["passes"], checksum * (size // 256)
    if name == DEPENDENT:
        nodes = size // 64
        return nodes * ((65536 + nodes - 1) // nodes), 16 * nodes * (nodes - 1) // 2
    if name in PAGE_WORK:
        return size // page_size, 165 * (size // page_size)
    raise ValueError("unknown accounting unit")


# Explicit opt-in: legacy runners cannot emit per-operation batch evidence.
BATCH = "host.memory.mmap-batch"
TOUCH_BASE = "host.memory.first-touch-base"
INTEGER = "host.cpu.integer"
NODE_CASES = {
    TOUCH_BASE: _case({"host.memory.first_touch_base_ns":"ns",
                       "host.memory.first_touch_base_ns_per_page":"ns/page"}, size_kib=_SIZE),
    INTEGER: _case({"host.cpu.integer_wall_ns":"ns", "host.cpu.integer_thread_ns":"ns"}),
    BATCH: _case({"host.memory.mmap_batch_ns_per_op": "ns/op"},
                 size_kib=_SIZE, batch_size=_integer(2048, 2, 4096)),
}
NODE_CASES[TOUCH_BASE]["parameters"]["warmup"]["maximum"] = 8
NODE_CASES[TOUCH_BASE]["parameters"]["repetitions"]["maximum"] = 64
NODE_CASES[INTEGER]["parameters"]["warmup"]["maximum"] = 8
NODE_CASES[INTEGER]["parameters"]["repetitions"]["maximum"] = 64
NODE_CASES[INTEGER]["metrics"]["host.cpu.integer_thread_ns"]["clock_type"] = "host.thread_cpu"
NODE_CASES[BATCH]["parameters"]["repetitions"]["maximum"] = 64
NODE_CASES[BATCH]["parameters"]["warmup"]["maximum"] = 8
NODE_CASES[BATCH]["metrics"]["host.memory.mmap_batch_ns_per_op"].update(
    metric_version=2, evidence_scope="batch", clock_type="host.monotonic")


PIN = "host.memory.pin-longterm"
FIXED = "host.memory.uring-fixed"
SHARED = "host.memory.memfd-concurrent"
PIN_CASES = (PIN, FIXED, SHARED)
MOVE = "host.memory.move-pages"
DIAGNOSTICS = (*PIN_CASES, MOVE)
NODE_CASES[MOVE] = _case({MOVE+".roundtrip_ns": "ns"}, pages=_integer(64, 1, 256),
                         target_node=_integer(1, 0, 1023))
NODE_CASES[MOVE]["parameters"].update(warmup=_integer(0, 0, 0), repetitions=_integer(1, 1, 1))
for _name in PIN_CASES:
    _spec = _case({_name + ".roundtrip_ns": "ns"}, pages=_integer(64, 1, 256))
    _spec["parameters"].update(warmup=_integer(0, 0, 0), repetitions=_integer(1, 1, 1))
    if _name == SHARED:
        _spec["parameters"]["second_cpu"] = _integer(1, 0, 1023)
    NODE_CASES[_name] = _spec


def validate(case_id, parameters):
    """检查参数、补齐默认值并约束链长，避免工作集退化为单点访问。"""
    table = NODE_CASES if case_id in NODE_CASES else CASES
    if case_id not in table or not isinstance(parameters, dict):
        raise ValueError("unknown probe or invalid parameters")
    specs = table[case_id]["parameters"]
    if parameters.keys() - specs.keys():
        raise ValueError(f"unknown parameter for {case_id}")
    args = {name: checked_value(parameters.get(name, spec["default"]), spec, name)
            for name, spec in specs.items()}
    if case_id == SHARED and args["second_cpu"] == args["cpu"]:
        raise ValueError("shared pin workers need separate CPUs")
    if "size_kib" in args:
        size = args["size_kib"]
        if case_id == COPY and size * args["passes"] > 256 * 1024:
            raise ValueError("copy exceeds 256 MiB per sample")
        if case_id == BATCH and size * args["batch_size"] > 64 * 1024**2:
            raise ValueError("batch exceeds 64 GiB virtual address limit")
        if size & (size - 1):
            raise ValueError("size_kib must be a power of two")
        if size * 1024 < 16 * args.get("stride_bytes", 64):
            raise ValueError("stride must leave at least 16 nodes")
    return args


def invocation(case_id, parameters):
    """生成目标 Linux 文件系统内的绝对路径及纯数字参数。"""
    args = validate(case_id, parameters)
    return [PROGRAM, case_id, *map(str, args.values())]


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate probe field")
    return result


def _uint(value):
    return type(value) is int and 0 <= value < 2**64


def _samples(stdout, case_id, args):
    if not isinstance(stdout, str) or len(stdout) > (6 * 1024 * 1024 if case_id == BATCH else 512 * 1024):
        raise ValueError("invalid probe response")
    try:
        doc = json.loads(stdout, object_pairs_hook=_object)
    except RecursionError as exc:
        raise ValueError("malformed probe JSON") from exc
    keys = {"case", "args", "samples", "page_size", "resolution_ns", "version",
            "completed", "clock_pair_ns", "empty_ns"}
    if case_id == "host.cpu.fixed":
        keys.add("sha256")
    if case_id == TOUCH_BASE or (case_id == "host.memory.first-touch" and isinstance(doc, dict) and "faults" in doc):
        keys.update(("faults", "page_policy"))
        if (not isinstance(doc, dict) or doc.get("page_policy") != ("nohugepage" if case_id == TOUCH_BASE else "default")
                or not isinstance(doc.get("faults"), list) or len(doc["faults"]) != args["repetitions"]
                or any(not isinstance(pair, list) or len(pair)!=2 or not all(map(_uint,pair)) for pair in doc["faults"])):
            raise ValueError("invalid fault counters")
    if case_id == INTEGER:
        keys.update(("work", "checksum"))
    if case_id == BATCH:
        keys.add("durations_ns")
    if case_id in ACCOUNTED:
        keys.update(("work", "checksum", "page_policy", "verified"))
    if not isinstance(doc, dict) or doc.keys() != keys:
        raise ValueError("unexpected probe fields")
    if (not all(_uint(doc[k]) for k in keys - {"case", "args", "samples", "sha256", "durations_ns", "page_policy", "verified", "faults"})
            or doc["version"] != 1 or doc["case"] != case_id or not doc["resolution_ns"]
            or doc["page_size"] not in (4096, 16384, 65536)
            or doc["args"] != list(args.values()) or not all(map(_uint, doc["args"]))):
        raise ValueError("probe identity, clock or parameter mismatch")
    if case_id in ACCOUNTED and (doc["verified"] is not True or doc["page_policy"] != "nohugepage"
            or (doc["work"], doc["checksum"]) != accounting(case_id, args, doc["page_size"])):
        raise ValueError("memory work or checksum mismatch")
    rows = doc["samples"]
    if (not isinstance(rows, list) or doc["completed"] != args["repetitions"]
            or len(rows) != doc["completed"]):
        raise ValueError("incomplete sample set")
    fields = {"host.memory.mapping": 3, "host.timer.event": 2, "host.cpu.fixed": 2, INTEGER: 2}.get(case_id, 1)
    for row in rows:
        if not isinstance(row, list) or len(row) != fields or not all(map(_uint, row)):
            raise ValueError("invalid timing sample")
        if case_id == "host.timer.event":
            if row[1] * args["interval_us"] * 1000 > row[0]:
                raise ValueError("inconsistent missed timer periods")
        elif case_id == "host.cpu.fixed":
            # wait4 exports struct timeval at microsecond precision, independent of CLOCK_MONOTONIC.
            if row[0] < doc["resolution_ns"] or not row[1] or row[1] % 1000:
                raise ValueError("invalid hash timing or wait4 precision")
        elif min(row) < doc["resolution_ns"]:
            raise ValueError("duration below clock resolution")
    if case_id == INTEGER and (doc["work"] != 8388608 or doc["checksum"] != 1876142836090308924):
        raise ValueError("integer work mismatch")
    if case_id == "host.cpu.fixed" and doc["sha256"] != _SHA256:
        raise ValueError("invalid workload checksum")
    if case_id == BATCH:
        batches = doc["durations_ns"]
        if not isinstance(batches, list) or len(batches) != len(rows):
            raise ValueError("missing batch")
        for durations, (elapsed,) in zip(batches, rows):
            if (not isinstance(durations, list) or len(durations) != args["batch_size"]
                    or not all(_uint(v) and v >= doc["resolution_ns"] for v in durations)
                    or sum(durations) != elapsed):
                raise ValueError("invalid per-operation timing")
    return rows, doc["page_size"]


def parse(case_id, parameters, stdout):
    """对严格核验的测量窗求中位数。尾部百分位采用有序样本的上取整秩。"""
    args = validate(case_id, parameters)
    rows, page_size = _samples(stdout, case_id, args)
    times = sorted(row[0] for row in rows)
    duration = median(times)
    if case_id in ACCOUNTED:
        work, _ = accounting(case_id, args, page_size)
        if case_id == COPY:
            return {"host.memory.copy_Bps": median(work * 10**9 / t for t in times),
                    "host.memory.copy_bytes": work}
        return {next(iter(CASES[case_id]["metrics"])): duration / work}
    if case_id == INTEGER:
        return {"host.cpu.integer_wall_ns":duration, "host.cpu.integer_thread_ns":median(v[1] for v in rows)}
    if case_id == BATCH:
        return {"host.memory.mmap_batch_ns_per_op": duration / args["batch_size"]}
    if case_id == "host.cpu.fixed":
        return {
            "host.cpu.sha256_elapsed_ns": duration,
            "host.cpu.sha256_process_cpu_ns": median(row[1] for row in rows),
            "host.cpu.sha256_bytes": 1024**2,
        }
    if case_id == "host.memory.mapping":
        return {"host.memory.touch_ns": duration, "host.memory.mmap_ns": median(row[1] for row in rows),
                "host.memory.munmap_ns": median(row[2] for row in rows)}
    if case_id == TOUCH_BASE:
        pages = args["size_kib"] * 1024 // page_size
        return {"host.memory.first_touch_base_ns":duration, "host.memory.first_touch_base_ns_per_page":duration/pages}
    if case_id == "host.memory.first-touch":
        pages = args["size_kib"] * 1024 // page_size
        return {"host.memory.first_touch_ns": duration, "host.memory.first_touch_ns_per_page": duration / pages}
    if case_id.startswith("host.memory."):
        nodes = args["size_kib"] * 1024 // args.get("stride_bytes", 64)
        accesses = nodes * ((65536 + nodes - 1) // nodes)
        duration /= accesses
    if case_id.startswith(("host.ipc.", "host.timer.")):
        result = {case_id + ".median_ns": duration, case_id + ".max_ns": times[-1]}
        for pct in (95, 99):
            result[f"{case_id}.p{pct}_ns"] = times[(len(rows) * pct - 1) // 100]
        if case_id == "host.timer.event":
            missed = sum(row[1] for row in rows)
            expirations = len(rows) + missed
            result["host.timer.event.reads"] = len(rows)
            result["host.timer.event.expirations"] = expirations
            result["host.timer.event.missed_periods"] = missed
            result["host.timer.event.missed_ratio"] = missed / expirations
        return result
    return {next(iter(CASES[case_id]["metrics"])): duration}
