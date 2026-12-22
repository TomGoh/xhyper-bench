"""Run bounded resident probes under the normal operation checkpoint."""

from contextlib import ExitStack
from ipaddress import IPv4Address
from pathlib import Path
import re
import shlex
import subprocess
import time

from ..android import accounting
from ..files import read_json, encoded, digest
from ..android.device import _path
from ..android.stream import _line, _send
from ..field_session import exchange
from ..workloads.field import ROLES
from .catalog import phases


def command(device, role, script):
    argv = device.command(role, script)
    if role == "host":
        argv[-1] = "sh -c " + shlex.quote(script)
    return argv


def private_link(config):
    endpoints = {r: IPv4Address(config[r + "_data_ip"]) for r in ROLES}
    if len(set(endpoints.values())) != 2 or any(
        ip.is_reserved or ip.is_loopback or ip.is_multicast or ip.is_unspecified for ip in endpoints.values()
    ):
        raise ValueError("dedicated data pair required")
    return {r: str(ip) for r, ip in endpoints.items()}


def link_identity(device, state):
    """Use both explicit addresses and interfaces. Never infer a peer from the default route."""
    ips = private_link(device.config)
    interfaces = {r: device.config[r + "_data_if"] for r in ROLES}
    for r, other in (("host", "guest"), ("guest", "host")):
        if not re.fullmatch("[A-Za-z0-9_.-]{1,15}", interfaces[r]):
            raise ValueError("invalid data interface")
        lines = device.read(r, "ip route get " + ips[other])
        route = lines[0].split()
        if (
            route[:3] != [ips[other], "dev", interfaces[r]]
            or "via" in route
            or "src" not in route
            or route[route.index("src") + 1] != ips[r]
        ):
            raise ValueError("unverified direct route")
    binding = digest(encoded([ips, interfaces]))
    if binding != state["components"].get("data_link"):
        raise ValueError("link identity mismatch")
    return binding


def check_env(env):
    if "power mWakefulness=Awake" not in env["host"]:
        raise ValueError("screen inactive")
    for side, minimum in zip(ROLES, (3145728, 2097152)):
        (free,) = [int(line.split()[-1]) for line in env[side] if line.startswith("mem MemAvailable:")]
        if free < minimum:
            raise ValueError("insufficient memory reserve")
    if any(int(line.split()[-1]) > 70000 for line in env["host"] if line.startswith("thermal ")):
        raise ValueError("stop due to temperature")


def environment(device, state):
    ram = read_json(Path(device.config["launch_record"]))["guest"]["configuration"]["ram_mib"]
    env = accounting.environment(device, state, ram)
    check_env(env)
    env["host_counters"] = device.telemetry()
    env["guest_counters"] = device.read(
        "guest", "grep -E '^(pswpin|pswpout|pgscan_.*|pgsteal_.*|compact_stall|oom_kill) ' /proc/vmstat"
    )
    return env


def placement(device, state):
    script = (
        accounting.owner(state)
        + r"""
set -eu
test "$(awk '{print $22}' /proc/$owner/stat)" = "$birth"
for task in /proc/$owner/task/*; do
    read -r name < "$task/comm" || continue
    case "$name" in crosvm_vcpu[0-9]*)
        printf "vcpu %s " "${name#crosvm_vcpu}"
        awk '{print $1,$22,$39,$40,$41}' "$task/stat"
        cat "$task/cgroup"
        grep -E '^Cpus_allowed_list|^Mems_allowed_list' "$task/status"
        grep -E '^(se.load.weight|se.nr_migrations|prio|policy)' "$task/sched" || :
    esac
done
test "$(awk '{print $22}' /proc/$owner/stat)" = "$birth"
"""
    )
    return "\n".join(device.read("host", script))


def finish(proc):
    if proc.poll() is None:
        try:
            _send(proc, "END")
            proc.wait(timeout=6)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=3)
    for stream in (proc.stdin, proc.stdout):
        try:
            stream.close()
        except OSError:
            pass


def launch(device, role, state, binary, limit, network):
    folder = Path(device.executable(role)).parent
    exe = _path(str(folder / "xhb-field"))
    link = ""
    if network:
        pair = private_link(device.config)
        other = "guest" if role == "host" else "host"
        link = f"export XHB_LOCAL_ADDR={pair[role]} XHB_REMOTE_ADDR={pair[other]}"
    script = f"""set -eu
test "$(cat /proc/sys/kernel/random/boot_id)" = {state["nodes"][role]["boot"]}
hash=$(sha256sum {exe})
test "${{hash%% *}}" = {binary}
cd {folder}
test "$(df -Pk . | tail -1 | awk '{{print $4}}')" -ge 524288
export XHB_ARMED=1
{link}
exec timeout -k 2 {limit} {exe} --field {limit - 3}"""
    return subprocess.Popen(
        command(device, role, script),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def receive(proc, role, state, device):
    tag, boot, pid = _line(proc).split()
    if tag != "FIELD1" or boot != state["nodes"][role]["boot"] or not pid.isdecimal() or int(pid) < 2:
        raise ValueError("field handshake")
    (start,) = device.read(role, "awk '{print $22}' /proc/" + pid + "/stat")
    return dict(boot=boot, pid=int(pid), start_ticks=int(start))


def run(adapter, device, slot, state, raw):
    limit = slot["timeout_s"] - 12
    deadline = device.config["stop_epoch"]
    if not time.time() + limit + 30 < deadline:
        raise ValueError("insufficient lease")
    binary = state["components"]["field_probe"]
    plan = phases(slot)
    doc = raw["session"] = dict(
        schema=1,
        barrier=True,
        binary=binary,
        plan=plan,
        before=state,
        start=time.time(),
        stop_epoch=deadline,
        budget_s=slot["timeout_s"],
        receivers={},
        receipts=[],
    )
    if slot["case_id"].endswith(".tcp"):
        doc["data_link"] = link_identity(device, state)
    streams = {}
    with ExitStack() as stack:
        for role in reversed(ROLES):
            if time.time() + limit + 15 >= deadline:
                raise ValueError("lease changed")
            adapter.checkpoint(
                {"opening": {role: dict(boot=state["nodes"][role]["boot"], until=time.time() + limit + 15)}}
            )
            p = launch(device, role, state, binary, limit, slot["case_id"].endswith(".tcp"))
            stack.callback(finish, p)
            streams[role] = p
            recv = receive(p, role, state, device)
            doc["receivers"][role] = recv
            adapter.checkpoint({"receivers": {role: dict(recv)}})
        doc["environment_before"] = environment(device, state)
        for i, phase in enumerate(plan):
            if time.time() + 30 >= deadline:
                raise ValueError("lease expired")
            record = {}
            if phase["pause"]:
                time.sleep(phase["pause"])
            if phase["observe"]:
                record["environment_before"] = environment(device, state)
                record["placement_before"] = placement(device, state)
                record["threads_before"] = accounting.capture(device, state)

            def progress(label, task):
                adapter.checkpoint(dict(field_step=i, field_state=label))

            record.update(exchange(streams, phase, progress))
            if phase["observe"]:
                record["threads_after"] = accounting.capture(device, state)
                record["placement_after"] = placement(device, state)
                record["environment_after"] = environment(device, state)
                record["deltas"] = accounting.delta(record["threads_before"], record["threads_after"])
            doc["receipts"].append(record)
        for role, proc in streams.items():
            finish(proc)
            recv = doc["receivers"][role]
            recv.update(exit=proc.returncode, gone=device.gone(role, recv["boot"], recv["pid"]))
    doc["environment_after"] = environment(device, state)
    doc["after"] = device.snapshot(slot)
    doc["end"] = time.time()
