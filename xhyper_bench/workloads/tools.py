"""现成 Linux 负载的调用与结果校验。只处理已锁定版本的工具输出。"""

import json
import math
import re
import shlex

from ..planning.validation import checked_value

_BIN = "/opt/xhyper-bench/bin"
_MEMORY_KIB = [64, 256, 1024, 4096, 16384, 65536, 131072]
_KERNELS = ("Copy", "Scale", "Add", "Triad")
_COPIES = dict(type="integer", values=[1, 2], default=1)
_REPEATS = dict(type="integer", minimum=1, maximum=31, default=5)
_NUMBER = r"[0-9]+(?:\.[0-9]+)?"


def _metric(unit, direction="lower", *, version=1, clock="host.gettimeofday"):
    return dict(metric_version=version, unit=unit, direction=direction, ratio_scale=True,
                clock_type="host.count" if unit == "count" else clock)


def _latency(metric, **settings):
    return dict(parameters={"repetitions": _REPEATS, **settings},
                metrics={metric: _metric("us")}, timeout_s=300)


def _tails(prefix, middle="p90", *, clock="host.gettimeofday"):
    return {f"{prefix}.{name}_us": _metric("us", clock=clock) for name in ("p50", middle, "p99", "max")}


CASES = {
    "host.cpu.integer": dict(
        parameters=dict(copies=_COPIES, seconds=dict(type="integer", minimum=2, maximum=60, default=10)),
        metrics={"host.cpu.dhrystone_lps": _metric("loops/s", "higher", version=2, clock="host.monotonic"),
                 "host.cpu.dhrystone_loops": _metric("count", "neutral"),
                 "host.cpu.dhrystone_elapsed_ns": _metric("ns", "neutral", clock="host.monotonic")},
        timeout_s=120),
    "host.cpu.float": dict(
        parameters=dict(copies=_COPIES),
        metrics={"host.cpu.whetstone_mwips": _metric("MWIPS", "higher")}, timeout_s=180),
    "host.syscall": _latency("host.syscall.null_us"),
    "host.process": _latency("host.process.fork_exit_us"),
    "host.pipe": _latency("host.pipe.roundtrip_us"),
    "host.context-switch": _latency("host.context_switch.us"),
    "host.memory.latency": dict(
        parameters=dict(repetitions=_REPEATS, size_kib=dict(type="integer", values=_MEMORY_KIB, default=16384),
                        stride_bytes=dict(type="integer", values=[64, 4096, 65536, 2097152], default=64)),
        metrics={"host.memory.stride_ns": _metric("ns/access")}, timeout_s=300),
    "host.memory.bandwidth": dict(
        parameters={}, metrics={f"host.memory.stream.{name.lower()}": _metric("MB/s", "higher")
                                for name in _KERNELS}, timeout_s=240),
    "host.scheduler.wakeup": dict(
        parameters=dict(seconds=dict(type="integer", minimum=5, maximum=120, default=30)),
        metrics={**_tails("host.scheduler.wakeup"), **_tails("host.scheduler.request"),
                 "host.scheduler.average_rps": _metric("requests/s", "higher"),
                 "host.scheduler.wakeup.samples": _metric("count", "neutral"),
                 "host.scheduler.request.samples": _metric("count", "neutral")}, timeout_s=240),
    "host.scheduler.contention": dict(
        parameters=dict(groups=dict(type="integer", minimum=1, maximum=4, default=1),
                        loops=dict(type="integer", minimum=100, maximum=10000, default=100)),
        metrics={"host.scheduler.hackbench_s": _metric("s")}, timeout_s=300),
    "host.timer.latency": dict(
        parameters=dict(period_us=dict(type="integer", minimum=100, maximum=2000, default=1000),
                        loops=dict(type="integer", minimum=1000, maximum=30000, default=10000)),
        metrics={**_tails("host.timer.wakeup", "p95", clock="host.monotonic"),
                 "host.timer.cycles": _metric("count", "neutral")},
        timeout_s=180),
}


# The source identity participates in the frozen case descriptor. Binary identity is
# checked separately through the immutable Host initrd and its build manifest.
for _case_id, _case in CASES.items():
    if _case_id.startswith("host.cpu."):
        _case["tool"] = "UnixBench 6.0.0"
    elif _case_id == "host.memory.bandwidth":
        _case["tool"] = "STREAM 5.10 6703f7504a38a8da96b353cadafa64d3c2d7a2d3"
    elif _case_id == "host.scheduler.wakeup":
        _case["tool"] = "schbench 6300b8f3a8922c61ea6bb2cdfa1901a42c0cc6fc"
    elif _case_id in ("host.scheduler.contention", "host.timer.latency"):
        _case["tool"] = "rt-tests 2.10"
    else:
        _case["tool"] = "lmbench 106eafd753226d10bfe5b542392bce44c06f3adb"


def validate(case_id, parameters):
    """检查参数类型、范围和组合，并补全版本化的默认值。"""
    if not isinstance(case_id, str) or case_id not in CASES:
        raise ValueError(f"unknown tool case {case_id}")
    specs = CASES[case_id]["parameters"]
    if not isinstance(parameters, dict) or parameters.keys() - specs.keys():
        raise ValueError("unexpected tool parameters")
    values = {k: checked_value(parameters.get(k, spec["default"]), spec, k) for k, spec in specs.items()}
    if case_id == "host.memory.latency" and values["size_kib"] * 1024 < 8 * values["stride_bytes"]:
        raise ValueError("lat_mem_rd requires at least eight addresses in the working set")
    return values


def _command(tool, *args):
    return "LC_ALL=C " + shlex.join([f"{_BIN}/{tool}", *map(str, args)]) + " 2>&1"


def _copies(command, copies):
    if copies == 1:
        return command
    # Each copy writes its own log. Keep both statuses and read logs only after the timed runs.
    return ("(d=$(mktemp -d /tmp/ub.XXXXXX) || exit 1; trap 'rm -rf \"$d\"' EXIT; "
            f"({command}) >\"$d/a\" & a=$!; ({command}) >\"$d/b\" & b=$!; "
            'rc=0; wait "$a" || rc=1; wait "$b" || rc=1; '
            'cat "$d/a" "$d/b" && exit "$rc")')


_LMBENCH = {
    "host.syscall": ("lat_syscall", ["null"], "Simple syscall"),
    "host.process": ("lat_proc", ["fork"], "Process fork+exit"),
    "host.pipe": ("lat_pipe", [], "Pipe latency"),
}


def _cyclic_args(p):
    return ["--policy=other", "-q", "-t1", f"-i{p['period_us']}", f"-l{p['loops']}",
            "-h100000", "--histfile=/dev/null", "--json=-", "--laptop"]


def invocation(case_id, parameters):
    """构造固定可执行文件和校验过的整数参数。工具可写标准错误，外层核对命令退出状态。"""
    p = validate(case_id, parameters)
    if case_id == "host.cpu.integer":
        return _copies(_command("dhry2reg", p["seconds"]), p["copies"])
    if case_id == "host.cpu.float":
        return _copies(_command("whetstone-double"), p["copies"])
    if case_id in _LMBENCH:
        name, args, _ = _LMBENCH[case_id]
        return _command(name, "-N", p["repetitions"], *args)
    if case_id == "host.context-switch":
        return _command("lat_ctx", "-N", p["repetitions"], "-s", 0, 2)
    if case_id == "host.memory.latency":
        size = p["size_kib"] * 1024
        return _command("lat_mem_rd", "-N", p["repetitions"], "-s", size, "-e", size,
                        max(1, p["size_kib"] // 1024), p["stride_bytes"])
    if case_id == "host.memory.bandwidth":
        return _command("stream")
    if case_id == "host.scheduler.wakeup":
        return _command("schbench", "-F", 256, "-n", 5, "-m", 1, "-t", 2,
                        "-r", p["seconds"], "-w", 1, "-i", p["seconds"] + 10)
    if case_id == "host.scheduler.contention":
        return _command("hackbench", "-g", p["groups"], "-f", 8, "-l", p["loops"], "-s", 100, "-T")
    if case_id == "host.timer.latency":
        return _command("cyclictest", *_cyclic_args(p))
    raise ValueError("unsupported case")


def _one(pattern, text):
    found = re.findall(pattern, text, flags=re.MULTILINE)
    if len(found) != 1:
        raise ValueError("missing or duplicated benchmark result")
    return found[0]


def _compatible_product(x, y, expected):
    """在两个打印值各自的半个末位舍入误差内，乘积必须能达到预期工作量。"""
    return (2 * x - 1) * (2 * y - 1) <= 4 * expected <= (2 * x + 1) * (2 * y + 1)


def _unixbench(case_id, p, text, elapsed_ns):
    integer = case_id == "host.cpu.integer"
    pattern = r"^COUNT\|([0-9]+)\|1\|lps$" if integer else rf"^COUNT\|({_NUMBER})\|0\|MWIPS$"
    scores = re.findall(pattern, text, flags=re.MULTILINE)
    if len(scores) != p["copies"] or len(re.findall("^COUNT", text, re.M)) != len(scores):
        raise ValueError("missing or inconsistent UnixBench copy")
    if integer:
        if any(len(n) > 19 or not 1 <= int(n) < 2**63 for n in scores):
            raise ValueError("invalid Dhrystone COUNT")
        # Each copy sets its own alarm *inside* the common fork-to-wait interval.
        # The requested duration is only a lower bound on that window.
        if type(elapsed_ns) is not int or not p["seconds"] * 10**9 <= elapsed_ns < 2**64:
            raise ValueError("missing or short Host Dhrystone interval")
        loops = sum(map(int, scores))
        return {"host.cpu.dhrystone_lps": loops * 10**9 / elapsed_ns,
                "host.cpu.dhrystone_loops": loops, "host.cpu.dhrystone_elapsed_ns": elapsed_ns}
    times = re.findall(r"^TIME\|([0-9]+\.[0-9]{3})$", text, re.MULTILINE)
    passes = re.findall(r"^Use ([0-9]{1,10})  passes \(x 100\)$", text, re.MULTILINE)
    summaries = re.findall(r"^MWIPS[ \t]+([0-9]{1,16}\.[0-9]{3})[ \t]+([0-9]+\.[0-9]{3})$", text, re.MULTILINE)
    if ("Wrong answer" in text or len(times) != len(scores) or len(passes) != len(scores)
            or summaries != list(zip(scores, times))):
        raise ValueError("invalid Whetstone calibration")
    for (rate, duration), count in zip(summaries, passes):
        # MWIPS = 10 * passes / TimeUsed. Both measurements print three decimals.
        x, y = int(rate.replace(".", "")), int(duration.replace(".", ""))
        if not x or not y or not _compatible_product(x, y, 10**7 * int(count)):
            raise ValueError("inconsistent Whetstone pass count")
    return {"host.cpu.whetstone_mwips": sum(map(float, scores))}


def _stream_quantum(text):
    """STREAM 5.10 将亚微秒探测结果向上取成 1 微秒，再按整数截断校准值。"""
    header = _one(r"^Your clock granularity.*$", text)
    if header == "Your clock granularity appears to be less than one microsecond.":
        quantum = 1
    else:
        quantum = int(_one(r"^Your clock granularity/precision appears to be ([0-9]{1,9}) microseconds\.$", header))
    elapsed = int(_one(r"^Each test below will take on the order of ([0-9]{1,10}) microseconds\.$", text))
    ticks = int(_one(r"^[ \t]*\(= ([0-9]{1,10}) clock ticks\)$", text))
    if not quantum or ticks != elapsed // quantum or ticks < 20:
        raise ValueError("invalid STREAM timer calibration")
    return quantum


def _stream(text):
    """核对固定的执行规模、原始校准和四个内核各自的带宽与时间。"""
    _one(r"^STREAM version \$Revision: 5\.10 \$$", text)
    _one(r"^This system uses 8 bytes per array element\.$", text)
    _one(r"^Array size = 8388608 \(elements\), Offset = 0 \(elements\)$", text)
    _one(r"^Each kernel will be executed 10 times\.$", text)
    _one(r"^Solution Validates: avg error less than 1\.000000e-13 on all three arrays$", text)
    labels = re.findall(r"^(Copy|Scale|Add|Triad):", text, re.MULTILINE)
    if "Failed Validation" in text or tuple(labels) != _KERNELS:
        raise ValueError("STREAM validation failed")
    quantum = _stream_quantum(text)
    values = {}
    for name in _KERNELS:
        # Pinned printf formats: MB/s to 0.1 and seconds to 0.000001.
        rate, avg, low, high = (int(field.replace(".", "")) for field in _one(
            rf"^{name}:[ \t]+([0-9]{{1,16}}\.[0-9])" + r"[ \t]+([0-9]{1,10}\.[0-9]{6})" * 3 + "$", text))
        if not 20 * quantum <= low <= avg <= high:
            raise ValueError("invalid or unresolved STREAM time")
        # The true rate and min time must be consistent within half a printed
        # unit each. In decimal MB/s times microseconds, the product is bytes.
        amount = 8 * 8388608 * (2 if name in ("Copy", "Scale") else 3)
        if not _compatible_product(rate, low, 10 * amount):
            raise ValueError(f"STREAM {name} rate does not match minimum time")
        values[f"host.memory.stream.{name.lower()}"] = rate / 10
    return values


def _bucket_center(sample):
    """按 schbench 的 PLAT_BITS=8 换算分桶中点。每档有 256 个桶，前 512 个值按整数保存。"""
    shift = max(0, sample.bit_length() - 9)
    return ((sample >> shift) << shift) + (1 << shift) // 2


def _schbench(p, text):
    """单次输出最终汇总，避免把区间统计混入正式指标。"""
    values = {}
    warmups = text.splitlines().count("warmup done, zeroing stats")
    if warmups != int(p["seconds"] >= 30):
        raise ValueError("schbench warmup mismatch")
    for section, prefix in (("Wakeup", "host.scheduler.wakeup"), ("Request", "host.scheduler.request")):
        header = rf"^{section} Latencies percentiles \(usec\) runtime {p['seconds']} \(s\) \(([0-9]+) total samples\)$"
        count, body, low, high = _one(
            header + r"\n((?:[ \t*]+[0-9].*\n)+)[ \t]+min=([0-9]+), max=([0-9]+)$", text)
        count, low, high = int(count), int(low), int(high)
        if count < 1000:
            raise ValueError("insufficient schbench tail samples")
        rows = re.findall(r"^[ \t*]*([0-9.]+)th:[ \t]+([0-9]+)[ \t]+\(([0-9]+) samples\)$", body, re.M)
        if [row[0] for row in rows] != ["50.0", "90.0", "99.0", "99.9"] or len(body.splitlines()) != 4:
            raise ValueError("invalid schbench percentile list")
        quantiles = [int(row[1]) for row in rows]
        # The 20th percentile is collected but omitted from the printed latency table.
        # Bucket centres can exceed the exact max even for a valid percentile.
        if (sum(int(row[2]) for row in rows) > count or high < low or high >= 1 << 26
                or sorted(quantiles) != quantiles or quantiles[0] < _bucket_center(low)
                or quantiles[-1] > _bucket_center(high) or any(_bucket_center(n) != n for n in quantiles)):
            raise ValueError("invalid schbench percentiles")
        for n, value in zip((50, 90, 99), quantiles):
            values[f"{prefix}.p{n}_us"] = value
        values[f"{prefix}.max_us"] = high
        values[f"{prefix}.samples"] = count
    rps = _one(r"^average rps: ([0-9]{1,16}\.[0-9]{2})$", text)
    # reset_thread_stats clears latency samples, but not total completed loops.
    if (2 * int(rps.replace(".", "")) + 1) * p["seconds"] < 200 * values["host.scheduler.request.samples"]:
        raise ValueError("schbench throughput cannot account for observed requests")
    values["host.scheduler.average_rps"] = float(rps)
    return values


def _unique_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate cyclictest field")
    return fields


def _cyclictest(p, text):
    """基于原始微秒直方图计算最近秩。尾部溢出或未跑满循环时拒绝报告。"""
    if "{" not in text:
        raise ValueError("missing cyclictest JSON")
    try:
        data = json.loads(text[text.index("{"):], object_pairs_hook=_unique_object)
        if (data["file_version"] != 1 or data["thread"].keys() != {"0"}
                or data["cmdline:"].split() != [f"{_BIN}/cyclictest", *_cyclic_args(p)]):
            raise ValueError("cyclictest invocation mismatch")
        row = data["thread"]["0"]
        cycles = row["cycles"]
        low, high = row["min"], row["max"]
        meta = [data["return_code"], data["num_threads"], data["resolution_in_ns"], cycles, low, high]
        if any(type(v) is not int for v in meta) or meta[:4] != [0, 1, 0, p["loops"]]:
            raise ValueError("cyclictest incomplete or wrong clock units")
        bins = []
        for key, count in row["histogram"].items():
            if (not re.fullmatch(r"0|[1-9][0-9]*", key) or type(count) is not int
                    or count <= 0 or int(key) >= 100000):
                raise ValueError("invalid cyclictest bin")
            bins.append((int(key), count))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid cyclictest output") from exc
    bins.sort()
    if not bins or sum(n for _, n in bins) != cycles or (bins[0][0], bins[-1][0]) != (low, high):
        raise ValueError("cyclictest histogram incomplete")
    mean = row.get("avg")
    actual = sum(value * count for value, count in bins) / cycles
    if type(mean) not in (int, float) or not low <= mean <= high or abs(mean - actual) > 0.005000001:
        raise ValueError("cyclictest average inconsistent with histogram")
    values = {"host.timer.wakeup.max_us": high, "host.timer.cycles": cycles}
    seen = 0
    for value, count in bins:
        seen += count
        for percentile in (50, 95, 99):
            if 100 * seen >= percentile * cycles:
                values.setdefault(f"host.timer.wakeup.p{percentile}_us", value)
    return values


def parse(case_id, parameters, stdout, *, elapsed_ns=None):
    """调用方先检查进程正常退出，再交付该次完整输出。错误或缺证不会产生零分占位。"""
    p = validate(case_id, parameters)
    if not isinstance(stdout, str):
        raise ValueError("expected text from benchmark")
    text = stdout.replace("\r\n", "\n").strip()
    metrics = CASES[case_id]["metrics"]
    if case_id.startswith("host.cpu."):
        values = _unixbench(case_id, p, text, elapsed_ns)
    elif case_id == "host.memory.bandwidth":
        values = _stream(text)
    elif case_id == "host.scheduler.wakeup":
        values = _schbench(p, text)
    elif case_id == "host.timer.latency":
        values = _cyclictest(p, text)
    else:
        if case_id in _LMBENCH:
            label = re.escape(_LMBENCH[case_id][2])
            score = float(_one(rf"\A{label}: ({_NUMBER}) microseconds\Z", text))
        elif case_id == "host.context-switch":
            score = float(_one(rf'\A"size=0k ovr={_NUMBER}\n2 ({_NUMBER})\Z', text))
        elif case_id == "host.memory.latency":
            mib, score = _one(rf'\A"stride={p["stride_bytes"]}\n({_NUMBER}) ({_NUMBER})\Z', text)
            if float(mib) != p["size_kib"] / 1024:
                raise ValueError("lat_mem_rd size mismatch")
            score = float(score)
        elif case_id == "host.scheduler.contention":
            score = float(_one(
                rf"\ARunning in threaded mode with {p['groups']} groups using 16 file descriptors each "
                rf"\(== {16*p['groups']} tasks\)\nEach sender will pass {p['loops']} messages of 100 bytes\n"
                rf"Time: ({_NUMBER})\Z", text))
        else:
            raise ValueError("unsupported case")
        values = {next(iter(metrics)): score}
    for name, value in values.items():
        if ((type(value) is int and value.bit_length() > 64) or not math.isfinite(value)
                or value < 0 or (value == 0 and metrics[name]["unit"] != "us")):
            raise ValueError(f"invalid value for {name}")
    return values
