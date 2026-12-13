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


class GuestEndpoints:
    """即使还没有完整回执，也保存本轮已到达的最后一个端点。"""

    ORDER = ("CREATE", "SHELL", "REQUEST_SENT", "READY", "LOADED", "POWER_REQUEST",
             "POWER_SENT", "POWER_ACK", "EXIT")

    def __init__(self, result, event):
        self.result = result
        self.event = event
        self.records = []
        self.seen = {result["host_boot_id"]}
        self.current = {}
        self.last = 0

    def observe(self, nonce, line, *, offset=None):
        seq, pid, stage, when, boot, release, value = line.split()
        seq, pid, when, value = map(int, (seq, pid, when, value))
        row = self.current
        early_exit = stage == "EARLY_EXIT" and bool(row)
        if (seq != len(self.records) + 1 or pid <= 0 or when <= self.last
                or (not early_exit and stage != self.ORDER[len(row)]) or value < 0
                or any(e["pid"] != pid or e["nonce"] != nonce for e in row.values())):
            raise ProtocolError("invalid_endpoint_order")
        if stage == "READY":
            if not UUID(boot).int or str(UUID(boot)) != boot or boot in self.seen:
                raise ProtocolError("invalid_guest_identity")
            self.seen.add(boot)
        elif "READY" in row:
            ready = row["READY"]
            if (boot, release) != (ready["guest_boot_id"], ready["kernel_release"]):
                raise ProtocolError("guest_identity_changed")
        elif (boot, release) != ("-", "-"):
            raise ProtocolError("premature_guest_identity")
        fields = dict(nonce=nonce, cycle=seq, pid=pid, stage=stage, host_ns=when, value=value,
                      guest_boot_id=boot, kernel_release=release, offset=offset,
                      clock_domain="host.monotonic@" + self.result["host_boot_id"],
                      host_boot_id=self.result["host_boot_id"], operation_id=self.result["operation_id"])
        if early_exit:
            fields.update(previous_stage=self.ORDER[len(row) - 1], waiting_for=self.ORDER[len(row)])
        self.event("guest_endpoint", **fields)
        self.result["last_endpoint"] = fields
        if early_exit:
            raise ProtocolError("guest_early_exit")
        row[stage] = fields
        self.last = when
        if stage == "READY":
            self.result["facts"]["guest.kernel.release"] = release
            if release != self.result["facts"]["host.kernel.release"]:
                raise ProtocolError("guest_kernel_mismatch")
        if stage == "EXIT":
            self.records.append(row)
            self.current = {}

    def verify(self, lines, touched):
        if self.current or len(lines) != len(self.records):
            raise ProtocolError("missing_guest_endpoints")
        for line, stages in zip(lines, self.records):
            ready = stages["READY"]
            values = [stages[k]["host_ns"] for k in ("CREATE", "READY", "POWER_REQUEST", "EXIT")]
            expected = ["XHB_VM", str(ready["pid"]), ready["guest_boot_id"], *map(str, values), "0"]
            if (line.split() != expected or stages["EXIT"]["value"]
                    or stages["LOADED"]["value"] != touched):
                raise ProtocolError("conflicting_guest_endpoints")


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


_MAX_GAP_NS = 2_000_000_000


def _window(samples, mode, begin, finish):
    """Bound each unsampled interval including the margins at both endpoints."""
    active = mode in ("cpu", "memory")
    duration = finish - begin
    if len(samples) < 3:
        raise ProtocolError("insufficient_progress_samples")
    previous = None
    gaps = []
    covered = set()
    for index, (seq, sent, received, count) in enumerate(samples, 1):
        if (seq != index or not begin <= sent <= received <= finish
                or count < 0 or count >= 2**64 or (count > 0) != active):
            raise ProtocolError("invalid_progress_sample")
        if previous:
            _, earlier, latest, prior = previous
            if sent - latest < 100_000_000 or (active and count - prior < 2):
                raise ProtocolError("guest_load_stalled")
            # Counter may have been sampled anywhere between send and receive.
            gaps.append(received - earlier)
        else:
            gaps.append(received - begin)
        low = (sent - begin) * 3 // duration
        high = (received - begin) * 3 // duration
        if low == high and low < 3:
            covered.add(low)
        previous = (seq, sent, received, count)
    gaps.append(finish - samples[-1][1])
    if max(gaps) > _MAX_GAP_NS or covered != {0, 1, 2}:
        raise ProtocolError("incomplete_load_window")
    return {"guest.progress_samples": len(samples),
            "guest.progress_batches": samples[-1][3] - samples[0][3],
            "guest.progress_span_ns": samples[-1][1] - samples[0][2],
            "guest.max_sample_gap_ns": max(gaps),
            "guest.covered_thirds": len(covered)}


def _load_result(data, mode, host_id, *, facts=None, endpoints=None):
    """Use only complete Host-window samples and cycles, omitting the warm-up VM."""
    prefix, separator, output = data.partition("XHB_WORKLOAD_OUTPUT\n")
    lines = prefix.splitlines()
    if not separator or not lines:
        raise ProtocolError("missing_load_proof")
    tag, reported, *fields = lines.pop().split()
    begin, finish, before, after, cycles, touched, first, last = map(int, fields)
    if (tag != "XHB_LOAD" or reported != mode or not 0 < begin < finish
            or touched != (64 << 20 if mode == "memory" else 0)):
        raise ProtocolError("invalid_load_proof")
    samples = [tuple(map(int, line.split()[1:])) for line in lines if line.startswith("XHB_SAMPLE ")]
    records_text = [line for line in lines if not line.startswith("XHB_SAMPLE ")]
    if endpoints is not None:
        endpoints.verify(records_text, touched)
    records = _validate_vms(records_text, host_id)
    proof = {"workload.elapsed_ns": finish - begin}
    if mode == "cycle":
        active = records[1:]
        complete = sum(begin <= left[1][2] < right[1][1] <= finish
                       for left, right in zip(active, active[1:]))
        if (not active or records[0][1][3] > begin or active[0][1][1] > begin
                or active[0][1][2] < begin or active[-1][1][2] < finish
                or first or last or before or after or samples or cycles < 1 or cycles != complete):
            raise ProtocolError("invalid_cycle_proof")
        identity = active[0][0]
        proof["guest.complete_cycles"] = complete
    elif mode == "absent":
        if records or cycles or before or after:
            raise ProtocolError("unexpected_guest_activity")
        identity = None
    else:
        if (cycles or len(records) != 1 or begin < records[0][1][1] or finish > records[0][1][2]):
            raise ProtocolError("incomplete_load_window")
        proof.update(_window(samples, mode, begin, finish))
        if (first, last, before, after) != (samples[0][1], samples[-1][2], samples[0][3], samples[-1][3]):
            raise ProtocolError("progress_summary_mismatch")
        identity = records[0][0]
    if facts is not None:
        facts.update(proof)
    return identity, output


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
        console.endpoints.verify(data.splitlines(), touch << 20)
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
    elif "guest.mode" not in slot.get("variant_conditions", {}) and case != "host.cpu.integer":
        if case.startswith("host.vm."):
            _checked(console, _DEVICE, deadline)
        output = _checked(console, command, deadline)
    else:
        _checked(console, _SETUP if mode != "absent" else "test -x " + _HELPER, deadline)
        argv = ["/bin/sh", "-c", command] if isinstance(command, str) else command
        if not argv:
            raise ProtocolError("missing_host_command")
        data = _checked(console, [_HELPER, mode, "256", "64" if mode == "memory" else "0", *argv], deadline)
        identity, output = _load_result(data, mode, host_id, facts=facts, endpoints=console.endpoints)
        if identity:
            result["guest_instance_id"] = identity

    # A fresh frame on the original boot, no surviving VMM.
    boot = _checked(console, 'test -z "$(pidof crosvm)" && cat /proc/sys/kernel/random/boot_id', deadline)
    if boot.strip() != host_id:
        raise ProtocolError("host_boot_changed")
    facts["guest.mode"] = mode
    return output
