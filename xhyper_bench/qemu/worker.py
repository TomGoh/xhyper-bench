"""单格工作机执行器。先登记进程身份，再授权实际启动。工作机与 Host 各自独立计时。"""
import argparse
import os
from pathlib import Path
import subprocess
import sys
import time

from ..files import encoded, mkdir_durable, publish, read_json
from ..local.supervisor import _authorize_worker, _stop_child
from .console import Console, ProtocolError
from .lifecycle import GuestEndpoints, exercise


# The gate runs in the new process session. The kernel stops the emulator if
# the worker disappears before its cleanup path (including worker SIGKILL).
_GATE = """
import ctypes, os, signal, sys
gate = int(sys.argv[1])
if ctypes.CDLL(None).prctl(1, int(signal.SIGKILL), 0, 0, 0) or os.getppid() != int(sys.argv[2]):
    sys.exit(125)
if os.read(gate, 1) != b'1':
    sys.exit(125)
os.close(gate)
os.execvp(sys.argv[3], sys.argv[3:])
"""


def _wait_exec(child, argv, executable, deadline):
    """Exclude an optional memory guard shim before the observed exec boundary."""
    proc = Path("/proc") / str(child.pid)
    wanted = [os.fsencode(a) for a in argv[1:]]
    while time.monotonic() < deadline:
        if child.poll() is not None:
            raise ProtocolError("launch_failed")
        try:
            if (proc / "exe").samefile(executable):
                args = (proc / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                if args[1:] == wanted:
                    return time.monotonic_ns()
        except (FileNotFoundError, ProcessLookupError):
            pass
        time.sleep(.001)
    raise TimeoutError


def _machine(pid):
    """Save the actual process placement, not the invoking shell's resource limits."""
    proc = Path("/proc") / str(pid)
    cgroup = (proc / "cgroup").read_text().splitlines()
    limits = {}
    for entry in cgroup:
        if not entry.startswith("0::/"):
            continue
        name = entry[4:]
        if ".." in Path(name).parts:
            continue
        base = Path("/sys/fs/cgroup")
        level = base / name
        while level.is_relative_to(base):
            fields = {}
            for field in ("cpu.max", "cpuset.cpus.effective", "cpuset.mems.effective", "cpu.stat",
                          "memory.max", "memory.high", "memory.current", "memory.swap.max", "memory.events"):
                try:
                    fields[field] = (level / field).read_text().strip()
                except OSError:
                    continue
            limits[str(level.relative_to(base))] = fields
            level = level.parent
    threads = {}
    for thread in (proc / "task").iterdir():
        try:
            threads[thread.name] = sorted(os.sched_getaffinity(int(thread.name)))
        except ProcessLookupError:
            pass
    return dict(cgroup=cgroup, limits=limits, threads=threads)


def _execute(request, directory, event, raw, result):
    slot = request["slot"]
    limits = slot.get("stage_timeouts", {})
    argv = request["argv"]
    executable = request.get("executable") or os.environ.get("QP_QEMU_REAL") or argv[0]
    boot_deadline = time.monotonic() + limits.get("boot_s", 240)
    stop_s = limits.get("stop_s", 5)
    identity_dir = directory / "qemu-process"
    mkdir_durable(identity_dir)
    child = None
    cpus = request.get("cpus")
    if cpus is not None and (
        not isinstance(cpus, list) or not cpus or any(type(c) is not int or c < 0 for c in cpus)
        or len(set(cpus)) != len(cpus)
    ):
        raise ProtocolError("invalid_cpu_affinity")

    def snapshot(kind):
        placement = _machine(child.pid)
        event(kind, **placement)
        if cpus is not None:
            masks = placement["threads"]
            if str(child.pid) not in masks or any(set(mask) != set(cpus) for mask in masks.values()):
                raise ProtocolError("emulator_affinity_changed")

    read, write = os.pipe()
    try:
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", _GATE, str(read), str(os.getpid()), *argv],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 pass_fds=(read,), start_new_session=True, bufsize=0)
        if cpus is not None:
            os.sched_setaffinity(child.pid, cpus)
            if os.sched_getaffinity(child.pid) != set(cpus):
                raise ProtocolError("emulator_affinity_unavailable")
            result["facts"]["worker.cpus"] = sorted(cpus)
        if not _authorize_worker(child, identity_dir):
            raise ProtocolError("worker_identity_unavailable")
        publish(identity_dir / "started.json", encoded({"operation_id": request["operation_id"]}))
        event("launch_authorized", **read_json(identity_dir / "worker.json"))
        os.write(write, b"1")
        started = _wait_exec(child, argv, executable, boot_deadline)
        event("exec_confirmed", at=started)
        channel = Console(child, raw, event)
        boot, release, online, response = channel.activate(boot_deadline)
        event("host_ready", at=response, host_boot_id=boot)
        result["host_boot_id"] = boot
        result["facts"].update({"host.kernel.release": release, "host.cpu.online_count": online})
        if slot["case_id"] == "host.boot":
            result["values"]["host.boot.exec_to_response_ns"] = response - started

        if request.get("kernel_release") != release:
            raise ProtocolError("host_kernel_mismatch")
        channel.endpoints = GuestEndpoints(result, event)
        snapshot("placement_before")
        deadline = time.monotonic() + slot["timeout_s"]
        minor, status = channel.execute("awk '$2==\"xhyper\" {print $1}' /proc/misc", deadline)
        if status or not minor.strip().isdecimal():
            raise ProtocolError("host_driver_missing")
        result["facts"]["host.driver.xhyper"] = True
        event("host_driver", minor=int(minor.strip()))
        output = exercise(channel, slot, request.get("command"), deadline, result)
        snapshot("placement_after")
        if child.poll() is not None:
            raise ProtocolError("emulator_early_exit")
        publish(directory / "stdout.txt", output.encode("utf-8"))
        result["completed"] = True
    finally:
        os.close(read)
        os.close(write)
        if child is not None:
            try:
                code, state = _stop_child(child, identity_dir, stop_s)
                result["cleanup_state"] = "verified" if state in ("not_needed", "verified") else "held_unknown"
                event("emulator_stop", returncode=code, cleanup_state=state)
            finally:
                child.stdin.close()
                child.stdout.close()


def run(request, directory):
    """Run one prevalidated attempt and publish its evidence before result.json."""
    directory = Path(directory)
    mkdir_durable(directory)
    result = {
        "operation_id": request["operation_id"], "payload_sha256": request["payload_sha256"],
        "actual_target_id": request["worker_id"], "actual_artifact_sha256": request["actual_artifact_sha256"],
        "actual_artifact_components": request["actual_artifact_components"],
        "completed": False, "cleanup_state": "held_unknown", "values": {}, "facts": {},
    }
    with (directory / "events.jsonl").open("xb", buffering=0) as events, \
            (directory / "console.log").open("xb", buffering=0) as raw:
        def event(kind, *, at=None, **fields):
            events.write(encoded(dict(kind=kind, when_ns=at or time.monotonic_ns(), **fields)))

        event("operation", operation_id=request["operation_id"], payload_sha256=request["payload_sha256"])
        try:
            _execute(request, directory, event, raw, result)
        except (ProtocolError, TimeoutError, OSError, ValueError, OverflowError, TypeError, KeyError) as error:
            if isinstance(error, ProtocolError):
                reason = str(error)
            else:
                reason = "timeout" if isinstance(error, TimeoutError) else "invalid_worker_observation"
            result.update(completed=False, reason_code=reason, values={})
            event("failure", reason_code=reason)
        os.fsync(raw.fileno())
        os.fsync(events.fileno())
    if not (directory / "stdout.txt").exists():
        publish(directory / "stdout.txt", b"")
    publish(directory / "result.json", encoded(result))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("request", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    result = run(read_json(args.request), args.directory)
    return 0 if result["completed"] and result["cleanup_state"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
