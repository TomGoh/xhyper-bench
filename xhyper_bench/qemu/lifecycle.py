"""Primary 控制与 Guest 负载协议。只从同一个 Primary 的单调时钟求生命周期差值。"""

import re
from uuid import UUID

from .console import ProtocolError

_HELPER = "/sbin/bench-guest-control"
_RESOURCES = "awk '/^(MemTotal|MemAvailable):/ {print $1, $2, $3}' /proc/meminfo"
_DEVICE = (
    "test -d /tmp || mkdir /tmp; "
    "test -c /dev/null || mknod /dev/null c 1 3; "
    "test -c /dev/zero || mknod /dev/zero c 1 5; "
    "test -c /dev/urandom || mknod /dev/urandom c 1 9; "
    "test -c /dev/xhyper || { minor=$(awk '$2==\"xhyper\"{print $1}' /proc/misc); "
    'test -n "$minor" && mknod /dev/xhyper c 10 "$minor"; }; '
    "test -c /dev/xhyper"
)
_SETUP = _DEVICE + " && test -x /sbin/crosvm && test -x " + _HELPER


def _checked(console, command, deadline):
    output, status = console.execute(command, deadline)
    if status:
        raise ProtocolError("host_command_failed")
    return output


def read_resources(console, deadline, cpus):
    """Linux 内存读数以 KiB 报告，保持整数精度。"""
    data = _checked(console, _RESOURCES, deadline)
    rows = re.findall(r"^(MemTotal|MemAvailable): ([0-9]+) kB$", data, re.M)
    fields = {key: int(value) * 1024 for key, value in rows}
    if len(rows) != 2 or len(fields) != 2 or not 0 < fields["MemAvailable"] <= fields["MemTotal"]:
        raise ProtocolError("invalid_meminfo")
    return {"host.memory.total_bytes": fields["MemTotal"],
            "host.memory.available_bytes": fields["MemAvailable"],
            "host.cpu.online_count": cpus}


def _validate_vms(lines, host_id):
    records = []
    ids = {host_id}
    for line in lines:
        tag, pid, boot, start, ready, power, end, status = line.split()
        times = tuple(map(int, (start, ready, power, end)))
        if (tag != "XHB_VM" or int(pid) <= 0 or status != "0" or boot in ids
                or not UUID(boot).int or str(UUID(boot)) != boot or times[0] <= 0
                or not times[0] < times[1] <= times[2] < times[3]
                or (records and times[0] < records[-1][1][-1])):
            raise ProtocolError("invalid_guest_lifecycle")
        ids.add(boot)
        records.append((boot, times))
    return records


def _load_result(data, mode, host_id):
    """只认 Host 子进程实际窗口内的两次活性确认或完整启停。"""
    prefix, separator, output = data.partition("XHB_WORKLOAD_OUTPUT\n")
    lines = prefix.splitlines()
    if not separator or len(lines) < 2:
        raise ProtocolError("missing_load_proof")
    tag, reported, *fields = lines.pop().split()
    begin, finish, before, after, cycles, touched, first, last = map(int, fields)
    records = _validate_vms(lines, host_id)
    if (tag != "XHB_LOAD" or reported != mode or not begin < finish
            or touched != (64 << 20 if mode == "memory" else 0)
            or (mode in ("cpu", "memory") and (before <= 0 or after - before < 2))):
        raise ProtocolError("invalid_load_proof")
    if mode == "cycle":
        # First VM is warm-up. A final transition may straddle workload exit.
        active = records[1:]
        complete = sum(begin <= left[1][2] < right[1][1] <= finish
                       for left, right in zip(active, active[1:]))
        if (not active or records[0][1][3] > begin or active[0][1][1] > begin
                or active[0][1][2] < begin or active[-1][1][2] < finish
                or first or last or cycles < 1 or cycles != complete):
            raise ProtocolError("invalid_cycle_proof")
        return active[0][0], output
    if (cycles or len(records) != 1 or not records[0][1][1] <= begin <= first < last <= finish <= records[0][1][2]
            or last - first < 100_000_000 or (mode == "idle" and (before or after))):
        raise ProtocolError("incomplete_load_window")
    return records[0][0], output


def exercise(console, slot, command, deadline, result):
    """执行一项 Host 工作量，按用例及已冻结的干扰条件决定是否需要 Guest。"""
    mode = slot.get("variant_conditions", {}).get("guest.mode", "absent")
    case = slot["case_id"]
    facts = result["facts"]
    host_id = result["host_boot_id"]
    if mode not in ("absent", "idle", "cpu", "memory", "cycle"):
        raise ProtocolError("unsupported_guest_mode")

    # The active initrd must not autostart another crosvm before our workload.
    _checked(console, "command -v pidof && test -z \"$(pidof crosvm)\"", deadline)
    if case in ("host.boot", "host.resources", "host.vm.lifecycle") and mode != "absent":
        raise ProtocolError("unsupported_guest_mode")
    if case == "host.resources":
        result["values"].update(read_resources(console, deadline, facts["host.cpu.online_count"]))
    if case in ("host.boot", "host.resources"):
        facts["guest.mode"] = "absent"
        return ""
    if case == "host.vm.lifecycle":
        _checked(console, _SETUP, deadline)
        params = slot["parameters"]
        memory = params.get("guest_mem_mib", 256)
        touch = params.get("touch_mib", 64)
        if (params.get("vcpus", 2) != 2 or params.get("shutdown_mode", "guest-poweroff-force") != "guest-poweroff-force"
                or type(memory) is not int or not 128 <= memory <= 1024
                or type(touch) is not int or not 0 <= touch <= 128 or touch >= memory):
            raise ProtocolError("unsupported_vm_configuration")
        data = _checked(console, [_HELPER, "lifecycle", str(memory), str(touch)], deadline)
        first, second = _validate_vms(data.splitlines(), host_id)
        start, ready, requested, exited = first[1]
        result["values"].update({
            "host.vm.create_to_ready_ns": ready - start,
            "host.vm.poweroff_to_exit_ns": exited - requested,
            "host.vm.turnaround_ns": second[1][1] - requested,
        })
        result["guest_instance_id"] = first[0]
        mode = "lifecycle"
        output = data
    elif mode == "absent":
        if case.startswith("host.vm."):
            _checked(console, _DEVICE, deadline)
        output = _checked(console, command, deadline)
    else:
        _checked(console, _SETUP, deadline)
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else command
        if not argv:
            raise ProtocolError("missing_host_command")
        data = _checked(console, [_HELPER, mode, "256", "64" if mode == "memory" else "0", *argv], deadline)
        result["guest_instance_id"], output = _load_result(data, mode, host_id)

    # A fresh frame on the original boot, no surviving VMM.
    boot = _checked(console, 'test -z "$(pidof crosvm)" && cat /proc/sys/kernel/random/boot_id', deadline)
    if boot.strip() != host_id:
        raise ProtocolError("host_boot_changed")
    facts["guest.mode"] = mode
    return output
