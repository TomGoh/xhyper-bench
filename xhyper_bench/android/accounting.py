"""Read-only accounting around a resident VM operation. No lifecycle actions.

schedstat includes runnable waiting. utime already includes guest_time.
The bracket includes control, preparation, warmup and verification, so a
thread delta is not a decomposition of the probe's measured wall time.
"""
import time

THREADS = r"""
set -eu
test "$(awk '{print $22}' /proc/$owner/stat)" = "$birth"
cat /proc/uptime
getconf CLK_TCK
for task in /proc/$owner/task/*; do
    read -r name < "$task/comm" || continue
    case "$name" in crosvm_vcpu[0-9]*)
        awk -v cpu="${name#crosvm_vcpu}" '
          BEGIN {moves=-1; voluntary=-1; involuntary=-1}
          FILENAME ~ /\/stat$/ {tid=$1; minor=$10; major=$12; user=$14; sys=$15; start=$22; last=$39; guest=$43}
          FILENAME ~ /\/schedstat$/ {runtime=$1; wait_ns=$2; slices=$3}
          $1=="se.nr_migrations" {moves=$3}
          $1=="Cpus_allowed_list:" {allowed=$2}
          $1=="voluntary_ctxt_switches:" {voluntary=$2}
          $1=="nonvoluntary_ctxt_switches:" {involuntary=$2}
          END {print cpu,tid,start,last,allowed,moves,runtime,wait_ns,slices,user,sys,guest,minor,major,voluntary,involuntary}
        ' "$task/stat" "$task/schedstat" "$task/sched" "$task/status";;
    esac
done
cat /proc/uptime
test "$(awk '{print $22}' /proc/$owner/stat)" = "$birth"
"""

MEMORY = r"""
set -eu
awk '/^(MemAvailable|MemTotal|SwapFree|AnonHugePages|ShmemPmdMapped|Mlocked):/ {print "mem",$1,$2}' /proc/meminfo
for kind in cpu memory io; do
    if [ -r /proc/pressure/$kind ]; then
        awk -v k="$kind" '{print "psi",k,$1,$2,$NF}' /proc/pressure/$kind
    fi
done
for kind in enabled shmem_enabled; do
    if [ -r /sys/kernel/mm/transparent_hugepage/$kind ]; then
        echo "thp $kind $(cat /sys/kernel/mm/transparent_hugepage/$kind)"
    fi
done
"""
VM = r"""
test "$(awk '{print $22}' /proc/$owner/stat)" = "$birth"
awk -v size="$ram" '
  /^[0-9a-f]+-/ {guest=($0 ~ /memfd:crosvm_guest/); selected=0}
  guest && $1=="Size:" && $2==size {selected=1}
  selected && $1 ~ /^(Rss|ShmemPmdMapped|AnonHugePages|FilePmdMapped|Size|KernelPageSize):$/ {print "vma",$1,$2}
' /proc/$owner/smaps
echo "cpuset $(cat /proc/$owner/cpuset)"
echo "taint $(cat /proc/sys/kernel/tainted)"
dumpsys battery | awk '/AC powered:|USB powered:|temperature:|level:/ {print "battery",$1,$NF}'
dumpsys power | awk '/mWakefulness=/ {print "power",$1; exit}'
for d in /sys/class/thermal/thermal_zone*; do
    if [ -r "$d/type" ] && [ -r "$d/temp" ] && [ "$(cat "$d/type")" = acpitz ]; then
        echo "thermal ${d##*/} $(cat "$d/temp")"
    fi
done
"""

COUNTERS = ("migrations", "runtime_ns", "wait_ns", "slices", "utime", "stime", "guest_time",
            "minflt", "majflt", "voluntary", "involuntary")


def owner(state):
    guest = state["nodes"]["guest"]
    return f'owner={int(guest["pid"])}; birth={int(guest["start_ticks"])}\n'


def capture(device, state):
    start = time.monotonic_ns()
    lines = device.read("host", owner(state)+THREADS)
    end = time.monotonic_ns()
    result = {}
    for line in lines[2:-1]:
        cpu, tid, birth, last, allowed, *fields = line.split()
        values = dict(zip(COUNTERS, map(int, fields), strict=True))
        if not cpu.isdecimal() or cpu in result or min(values.values()) < 0:
            raise ValueError("invalid vCPU counters")
        result[cpu] = dict(tid=int(tid),start=int(birth),last=int(last),allowed=allowed,**values)
    if set(result) != {str(i) for i in range(state["nodes"]["guest"]["vcpus"])}:
        raise ValueError("missing vCPU")
    return dict(controller_ns=[start,end],host_uptime_s=[float(lines[i].split()[0]) for i in (0,-1)],
                hz=int(lines[1]),threads=result)


def delta(left, right):
    a, b = left["threads"], right["threads"]
    if (not a or a.keys() != b.keys() or left["hz"] <= 0 or left["hz"] != right["hz"]
            or left["controller_ns"][1] >= right["controller_ns"][0]):
        raise ValueError("invalid thread interval")
    output = {}
    for cpu in a:
        if any(a[cpu][k] != b[cpu][k] for k in ("tid","start","allowed")):
            raise ValueError("vCPU identity or affinity changed")
        diff = {k:b[cpu][k]-a[cpu][k] for k in COUNTERS}
        if min(diff.values()) < 0:
            raise ValueError("nonmonotonic vCPU accounting")
        output[cpu] = diff
    return output


def environment(device, state, ram_mib):
    rows = device.read("host", owner(state)+f"ram={int(ram_mib)*1024}\n"+MEMORY+VM)
    guest = device.read("guest", MEMORY)
    mapping = {}
    for row in rows:
        if row.startswith("vma "):
            _, field, value = row.split()
            if field in mapping:
                raise ValueError("multiple main mappings")
            mapping[field] = int(value)
    if (mapping.get("Size:") != ram_mib*1024 or not 0 < mapping["Rss:"] <= mapping["Size:"]
            or not 0 <= mapping["ShmemPmdMapped:"] <= mapping["Rss:"]):
        raise ValueError("unverified shared guest RAM")
    return dict(host=rows,guest=guest,vma_kib=mapping)


def verify(raw):
    """Check the actual bracket and thread deltas, including when replayed offline."""
    left, right = raw["bracket_before"], raw["bracket_after"]
    guest = raw["snapshot"]["nodes"]["guest"]
    if (left["threads"] != raw["threads_before"] or right["threads"] != raw["threads_after"]
            or set(left["threads"]) != {str(i) for i in range(guest["vcpus"])}
            or raw["thread_deltas"] != delta(left,right)):
        raise ValueError("inconsistent vCPU evidence")
    for role in ("host","guest"):
        node = raw[role]
        if (node["before"][-1][2] > left["controller_ns"][0]
                or node["after"][0][0] < right["controller_ns"][1]
                or min(node["migrations"]) < 0):
            raise ValueError("unverified clock or CPU bracket")
    for phase in ("before","after"):
        env = raw["environment_"+phase]
        lines = env["host"]
        values = {line.split()[1]:int(line.split()[2]) for line in lines if line.startswith("vma ")}
        if (values != env["vma_kib"] or not 0 < values["Rss:"] <= values["Size:"]
                or not 0 <= values["ShmemPmdMapped:"] <= values["Rss:"]):
            raise ValueError("invalid VMA accounting")
