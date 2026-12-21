"""核对 D52 的核心类型与缓存共享集合，区分逻辑核证据和物理归因。"""
import re

from . import design

# Only cached software descriptions. Do not read peripheral clock/debug registers.
CPU_INFO = """
awk '/^processor[[:space:]]*:/ {id=$NF}
     /^CPU implementer/ {imp=$NF}
     /^CPU part/ {print "core",id,imp,$NF}' /proc/cpuinfo
for d in /sys/devices/system/cpu/cpu[0-9]*/cache/index*; do
    [ -r "$d/shared_cpu_list" ] || continue
    read -r level < "$d/level" || continue
    read -r type < "$d/type" || continue
    read -r shared < "$d/shared_cpu_list" || continue
    case "$type" in Unified|Data) echo cache "$level" "$shared";; esac
done
"""

# These samples surround the measurement, so a migration counter increase
# indicates a potential move, not its exact time relative to a probe iteration.
THREADS = """
for d in /proc/$owner/task/*; do
    read -r comm < "$d/comm" || continue
    case "$comm" in crosvm_vcpu[0-9]*) ;; *) continue ;; esac
    allowed=$(awk '/^Cpus_allowed_list:/ {print $2}' "$d/status")
    moves=$(awk '$1=="se.nr_migrations" {print $3}' "$d/sched" 2>/dev/null)
    runtime=$(awk '{print $1}' "$d/schedstat" 2>/dev/null)
    awk -v cpu="${comm#crosvm_vcpu}" -v allowed="$allowed" -v moves="${moves:--1}" \
        -v runtime="${runtime:--1}" '{print cpu,$1,$22,$39,allowed,moves,runtime}' "$d/stat"
done
"""


def d52(lines):
    cores, caches = {}, set()
    for line in lines:
        fields = line.split()
        if fields[0] == "core":
            _, cpu, vendor, part = fields
            i = int(cpu)
            if i in cores or int(vendor, 0) != 0x41:
                raise ValueError("unexpected core identity")
            cores[i] = int(part, 0)
        elif fields[0] == "cache":
            _, level, shared = fields
            cpus = set()
            for group in shared.split(","):
                a, _, b = group.partition("-")
                if not 0 <= int(a) <= int(b or a) < 8:
                    raise ValueError("invalid cache domain")
                cpus.update(range(int(a), int(b or a) + 1))
            caches.add((int(level), tuple(sorted(cpus))))
        else:
            raise ValueError("invalid topology")
    if cores != {i: 0xd05 if i < 6 else 0xd41 for i in range(8)}:
        raise ValueError("expected six A55 and two A78 cores")
    return dict(parts=[cores[i] for i in range(8)],
                caches=[dict(level=k, cpus=list(v)) for k, v in sorted(caches)])


def threads(lines):
    result = {}
    for row in lines:
        cpu, tid, start, last, allowed, moves, runtime = row.split()
        if (cpu in result or not cpu.isdecimal() or not re.fullmatch("[0-9,-]+", allowed)
                or not all(v.isdecimal() for v in (tid, start, last))):
            raise ValueError("invalid vCPU owner")
        result[cpu] = dict(tid=int(tid), start=int(start), last=int(last), allowed=allowed,
                           migrations=int(moves), runtime_ns=int(runtime))
    return result


def placement(slot, raw):
    """仅在稳定线程、单核亲和性、无迁核和可证执行同时成立时关联宿主核心。"""
    _, _, mode = design.roles(slot)
    result = dict(host_cpu=raw["host"]["cpu"], physical="unverified")
    if mode == "absent":
        return dict(result, relation="no_guest")
    vcpu = str(raw["guest"]["cpu"])
    result.update(guest_vcpu=int(vcpu), relation="unknown")
    a = raw["threads_before"].get(vcpu)
    b = raw["threads_after"].get(vcpu)
    if not a or not b or (a["tid"], a["start"]) != (b["tid"], b["start"]):
        return result
    if any(-1 in raw[key]["migrations"] for key in ("host", "guest")):
        return result
    if a["migrations"] < 0 or b["migrations"] < a["migrations"]:
        return result
    result["migration_delta"] = b["migrations"] - a["migrations"]
    if result["migration_delta"] or not 0 <= a["runtime_ns"] < b["runtime_ns"]:
        return result
    if not (a["allowed"] == b["allowed"] == str(a["last"]) == str(b["last"])):
        return result
    host, peer = result["host_cpu"], a["last"]
    result.update(vcpu_host_cpu=peer, relation="same_host_cpu" if host == peer else "different_host_cpu")
    layout = raw["snapshot"]["nodes"]["host"].get("layout", {})
    result["shared_cache_levels"] = sorted({c["level"] for c in layout.get("caches", [])
                                             if {host, peer} <= set(c["cpus"])})
    return result
