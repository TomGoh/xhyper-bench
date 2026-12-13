"""采集工作机当前执行域的公开资源配置和窗口两端的计数，不读取任务列表或连接配置。"""

from fractions import Fraction
import os
from pathlib import Path
import platform
import re
import time

from ..files import digest, encoded

_PROC = Path("/proc")
_SYS = Path("/sys")
_MEMORY_LIMITS = ("memory.max", "memory.high", "memory.swap.max")
_CPUSETS = ("cpuset.cpus.effective", "cpuset.mems.effective")
_PRESSURE = ("cpu", "memory", "io")


def _read(path, *, unavailable=None):
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip() or None
    except FileNotFoundError:
        return None
    except OSError:
        if unavailable is not None:
            unavailable.add(path.name)
        return None


def _integer(text):
    if text is not None and re.fullmatch(r"[0-9]{1,20}", text):
        return int(text)
    return None


def _cpulist(value):
    """只接受 Linux cpulist 形式的编号和闭区间。"""
    if not value:
        return None
    result = set()
    for item in value.split(","):
        first, _, last = item.partition("-")
        lo, hi = _integer(first), _integer(last or first)
        if lo is None or hi is None or item.endswith("-") or lo > hi or hi > 1048575:
            return None
        result.update(range(lo, hi + 1))
    return sorted(result)


def _numbers(path, names):
    data = dict.fromkeys(names)
    for line in (_read(path) or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and (key := parts[0].rstrip(":")) in data:
            data[key] = _integer(parts[1])
    return data


def _pressure(directory, *, suffix=""):
    totals = {}
    for item in _PRESSURE:
        file = directory / (item + suffix)
        for line in (_read(file) or "").splitlines():
            m = re.fullmatch(r"(some|full) .*\btotal=(\d+)", line)
            if m:
                totals[f"{item}.{m[1]}"] = int(m[2])
    return totals


def _quota(text):
    if text:
        pieces = text.split()
        if (len(pieces) == 2 and _integer(pieces[1])
                and (pieces[0] == "max" or _integer(pieces[0]))):
            return text
    return None


def _mount_path(text):
    return Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text))


def _hierarchy(unknown):
    """从统一层级的实际挂载点反推当前 cgroup，止于可见根。"""
    entry = next((s[3:] for s in (_read(_PROC / "self/cgroup") or "").splitlines()
                  if s.startswith("0::/")), None)
    if not entry or ".." in Path(entry).parts:
        unknown.add("cgroup.v2")
        return []
    for line in (_read(_PROC / "self/mountinfo") or "").splitlines():
        fields = line.split()
        if " - cgroup2 " not in line or len(fields) < 6:
            continue
        root, mount = map(_mount_path, fields[3:5])
        if not mount.is_absolute() or not Path(entry).is_relative_to(root):
            continue
        path = mount / Path(entry).relative_to(root)
        if not path.is_dir():
            continue
        if root != Path("/"):
            unknown.add("cgroup.hidden_ancestors")
        directories = [path]
        while path != mount:
            path = path.parent
            directories.append(path)
        return directories
    unknown.add("cgroup.v2")
    return []


def _cgroup(unknown):
    levels, unavailable = [], set()
    for directory in _hierarchy(unknown):
        limits = {}
        for key in (*_CPUSETS, *_MEMORY_LIMITS, "cpu.max", "cpu.weight"):
            value = _read(directory / key, unavailable=unavailable)
            if key in _CPUSETS:
                limits[key] = _cpulist(value)
            elif key == "cpu.max":
                limits[key] = _quota(value)
            else:
                limits[key] = "max" if key in _MEMORY_LIMITS and value == "max" else _integer(value)
            if value is not None and limits[key] is None:
                unavailable.add(key)
        try:
            inode = directory.stat().st_ino
        except OSError:
            inode = None
            unknown.add("cgroup.identity")
        levels.append({
            "id": inode, "limits": limits,
            "memory.current": _integer(_read(directory / "memory.current")),
            "memory.swap.current": _integer(_read(directory / "memory.swap.current")),
            "memory.events": _numbers(directory / "memory.events", ("high", "max", "oom", "oom_kill")),
            "cpu.stat": _numbers(directory / "cpu.stat", ("usage_usec", "nr_throttled", "throttled_usec")),
            "pressure_us": _pressure(directory, suffix=".pressure"),
        })

    def values(key):
        return [row["limits"][key] for row in levels if row["limits"][key] is not None]

    # cpuset.effective 已经包括可见祖先限制。CPU 带宽按配额与周期的比值比较。
    effective = {key: next(iter(values(key)), None) for key in _CPUSETS}
    for key in _MEMORY_LIMITS:
        bounds = values(key)
        effective[key] = min((n for n in bounds if n != "max"), default="max" if bounds else None)
    quotas = values("cpu.max")
    effective["cpu.max"] = min(
        (q for q in quotas if q.split()[0] != "max"),
        key=lambda q: Fraction(*map(int, q.split())), default=quotas[0] if quotas else None,
    )
    for key in unavailable:
        if key in effective:
            effective[key] = None
        unknown.add(f"cgroup.{key}")
    unknown.update(f"cgroup.{key}" for key, value in effective.items() if value is None)
    if levels:
        if levels[0]["cpu.stat"]["throttled_usec"] is None:
            unknown.add("cgroup.cpu.throttling")
        if levels[0]["memory.events"]["oom_kill"] is None:
            unknown.add("cgroup.memory.events")
        unknown.update(f"cgroup.pressure.{k}" for k in _PRESSURE if k + ".some" not in levels[0]["pressure_us"])
    return {"levels": levels, "effective": effective}


def _cpu_info(cpus, kernel):
    # Deliberately skip serial numbers, host names and per-task data.
    info = _read(_PROC / "cpuinfo") or ""
    models = {}
    for section in info.split("\n\n"):
        fields = {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in section.splitlines())}
        num = _integer(fields.get("processor"))
        if num in cpus:
            models[str(num)] = {name: fields[name] for name in (
                "model name", "vendor_id", "cpu family", "model", "stepping",
                "CPU implementer", "CPU architecture", "CPU part", "CPU revision"
            ) if name in fields}
    if "microsoft" in kernel.lower() or "wsl" in kernel.lower():
        kind = "wsl"
    elif re.search(r"^flags\s*:.*\bhypervisor\b", info, re.MULTILINE):
        kind = "virtual-machine"
    else:
        kind = "unconfirmed"
    return models, kind


def _cpu_state(cpus, unknown):
    cpu_dir = _SYS / "devices/system/cpu"
    online = _cpulist(_read(cpu_dir / "online"))
    topology, policies, current_khz, steal = {}, {}, {}, {}
    if online is None:
        unknown.add("online")
    for cpu in cpus:
        k = str(cpu)
        directory = cpu_dir / f"cpu{cpu}"
        info = directory / "topology"
        siblings = _cpulist(_read(info / "thread_siblings_list") or _read(info / "core_cpus_list"))
        topology[k] = {
            "package_id": _integer(_read(info / "physical_package_id")),
            "core_id": _integer(_read(info / "core_id")),
            "thread_siblings": siblings if siblings and cpu in siblings else None,
        }
        if None in topology[k].values():
            unknown.add("topology")
        freq = directory / "cpufreq"
        policies[k] = {
            "driver": _read(freq / "scaling_driver"),
            "governor": _read(freq / "scaling_governor"),
            "min_khz": _integer(_read(freq / "scaling_min_freq")),
            "max_khz": _integer(_read(freq / "scaling_max_freq")),
        }
        current_khz[k] = _integer(_read(freq / "scaling_cur_freq"))
        if None in policies[k].values():
            unknown.add("frequency_policy")
        if current_khz[k] is None:
            unknown.add("frequency_khz")
    for line in (_read(_PROC / "stat") or "").splitlines():
        fields = line.split()
        if len(fields) >= 9 and fields[0][3:] in topology and fields[0].startswith("cpu"):
            steal[fields[0][3:]] = _integer(fields[8])
    if set(steal) != set(topology) or None in steal.values():
        unknown.add("steal_ticks")
    return dict(online=online, topology=topology, frequency_policy=policies,
                frequency_khz=current_khz, steal_ticks=steal)


def snapshot(cpus: list[int]) -> dict:
    """在执行者的 cgroup 中采样。文件缺失时提供观测缺口，保留已取得的其他证据。"""
    if not cpus or any(type(c) is not int or not 0 <= c <= 1048575 for c in cpus):
        raise ValueError("expected nonempty CPU list")
    cpus = sorted(set(cpus))
    start = time.monotonic_ns()
    unknown = set()
    kernel = platform.release()
    models, virtualization = _cpu_info(cpus, kernel)
    if len(models) != len(cpus) or not all(models.values()):
        unknown.add("cpu_model")
    unknown.add("virtualization" if virtualization == "unconfirmed" else "physical_host")
    mem = _numbers(_PROC / "meminfo", ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"))
    memory = {}
    for key, field in (("MemTotal", "total_bytes"), ("MemAvailable", "available_bytes"),
                       ("SwapTotal", "swap_total_bytes"), ("SwapFree", "swap_free_bytes")):
        memory[field] = None if mem[key] is None else mem[key] * 1024
        if mem[key] is None:
            unknown.add(f"memory.{field}")
    swap = _numbers(_PROC / "vmstat", ("pswpin", "pswpout"))
    if None in swap.values():
        unknown.add("swap_pages")
    pressure = _pressure(_PROC / "pressure")
    unknown.update(f"pressure.{k}" for k in _PRESSURE if k + ".some" not in pressure)
    temps = {}
    try:
        for path in (_SYS / "class/thermal").glob("thermal_zone*/temp"):
            value = _read(path)
            if value and re.fullmatch(r"-?\d{1,7}", value):
                temps[path.parent.name] = int(value)
            else:
                unknown.add("temperature_mc")
    except OSError:
        unknown.add("temperature_mc")
    if not temps:
        unknown.add("temperature_mc")
    try:
        affinity = sorted(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        affinity = None
        unknown.add("affinity")
    return {
        "start_ns": start, "kernel": kernel, "architecture": platform.machine(),
        "virtualization": virtualization, "cpu_model": models, "cpus": cpus,
        "affinity": affinity, **_cpu_state(cpus, unknown),
        "memory": memory, "swap_pages": swap,
        "temperature_mc": temps, "pressure_us": pressure, "cgroup": _cgroup(unknown),
        "end_ns": time.monotonic_ns(), "unknown": sorted(unknown),
    }


def _stable(sample):
    fields = ("kernel", "architecture", "virtualization", "cpu_model", "cpus", "online",
              "topology", "affinity", "frequency_policy")
    return {
        **{key: sample[key] for key in fields},
        "swap_total": sample["memory"]["swap_total_bytes"],
        "memory_total": sample["memory"]["total_bytes"],
        "limits": [row["limits"] for row in sample["cgroup"]["levels"]],
        "effective": sample["cgroup"]["effective"],
    }


def _changed(a, b):
    """只比较双方可见的限制。可见性丢失时保留缺证标记。"""
    if a is None or b is None:
        return False
    if isinstance(a, dict) and isinstance(b, dict):
        return any(_changed(a[k], b[k]) for k in a.keys() & b.keys())
    if isinstance(a, list) and isinstance(b, list):
        return len(a) != len(b) or any(_changed(x, y) for x, y in zip(a, b))
    return a != b


def assess(before: dict, after: dict) -> dict:
    """比较两端的配置与确定性异常。利用率、压力、温度和瞬时频率只提供原始观察。"""
    left, right = map(_stable, (before, after))
    unknown = set(before["unknown"]) | set(after["unknown"])
    issues = {f"changed.{k}" for k in left if _changed(left[k], right[k])}
    if "cgroup.v2" in unknown:
        issues.discard("changed.limits")
    for sample in (before, after):
        for name, allowed in (("online", sample["online"]), ("affinity", sample["affinity"]),
                              ("cpuset", sample["cgroup"]["effective"]["cpuset.cpus.effective"])):
            if allowed is not None and not set(sample["cpus"]) <= set(allowed):
                issues.add("outside." + name)

    def compare(key, a, b):
        if a is None or b is None:
            return
        if b > a:
            issues.add(key)
        if b < a:
            unknown.add(f"counter_reset.{key}")

    for cpu, ticks in before["steal_ticks"].items():
        compare("cpu.steal", ticks, after["steal_ticks"].get(cpu))
    old, new = before["cgroup"]["levels"], after["cgroup"]["levels"]
    if old and new and _changed([level["id"] for level in old], [level["id"] for level in new]):
        issues.add("changed.cgroup")
    else:
        for a, b in zip(old, new):
            for key in ("nr_throttled", "throttled_usec"):
                compare("cpu.throttled", a["cpu.stat"][key], b["cpu.stat"][key])
            for key in ("oom", "oom_kill"):
                compare("memory.oom", a["memory.events"][key], b["memory.events"][key])
    fingerprint = left if left == right else {"before": left, "after": right}
    return {"fingerprint": digest(encoded(fingerprint)), "issues": sorted(issues), "unknown": sorted(unknown)}
