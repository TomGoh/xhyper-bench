"""单操作的双端流。先记录远端身份再放行工作，等待终态后才允许计分。"""
from contextlib import ExitStack
import time

from ..files import digest, encoded
from ..workloads import probes
from ..workloads.coexistence import object_json
from .design import roles, workload
from . import accounting


def _close(proc):
    try:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)
    finally:
        proc.stdout.close()
        proc.stdin.close()


def _line(proc):
    line = proc.stdout.readline(8 << 20)
    if not line.endswith(b"\n"):
        raise ValueError("incomplete node reply")
    return line.decode("ascii").strip()


def _send(proc, cmd):
    proc.stdin.write((cmd + "\n").encode("ascii"))
    proc.stdin.flush()


def _clock(proc):
    samples = []
    for _ in range(5):
        start = time.monotonic_ns()
        _send(proc, "PING")
        pong = _line(proc)
        end = time.monotonic_ns()
        tag, stamp = pong.split()
        if tag != "PONG" or not stamp.isdecimal():
            raise ValueError("clock probe failed")
        samples.append([start, int(stamp), end])
    return samples


def measure(device, operation, snapshot, checkpoint, raw):
    slot = operation["slot"]
    main, other, mode = roles(slot)
    name, params = workload(slot)
    commands = {main:["measure", *probes.invocation(name, params)[1:]]}
    if mode != "absent":
        commands[other] = [mode, str(slot["parameters"]["peer_cpu"]), str(slot["parameters"]["peer_mib"])]
    with ExitStack() as stack:
        streams = {}
        for role, args in commands.items():
            token = digest(encoded([operation["operation_id"], operation["payload_sha256"], role, args]))
            record = raw[role] = dict(token=token, args=args)
            proc = device.start(role, token, args, snapshot)
            stack.callback(_close, proc)
            streams[role] = proc
            hello, proof, boot, pid = _line(proc).split()
            if (hello != "HELLO2" or proof != token or boot != snapshot["nodes"][role]["boot"]
                    or not pid.isdecimal() or int(pid) <= 1):
                raise ValueError("foreign node")
            record.update(boot=boot, pid=int(pid))
            checkpoint({"receivers":{role:dict(boot=boot, pid=int(pid), token=token)}})
            record["before"] = _clock(proc)
        detailed = slot["profiles"].get("guest", {}).get("id") == "guest.v10"
        if detailed:
            raw["bracket_before"] = accounting.capture(device, snapshot)
            raw["threads_before"] = raw["bracket_before"]["threads"]
        if other in streams:
            _send(streams[other], "GO")
            marker, stamp = _line(streams[other]).split()
            if marker != "READY":
                raise ValueError("peer not ready")
            raw["ready"] = int(stamp)
        _send(streams[main], "GO")
        raw["output"] = _line(streams[main])
        raw["starts"] = object_json(_line(streams[main]))
        if other in streams:
            _send(streams[other], "STOP")
            raw["peer"] = object_json(_line(streams[other]))
            if raw["peer"]["start"] != raw["ready"]:
                raise ValueError("foreign peer response")
        if detailed:
            raw["bracket_after"] = accounting.capture(device, snapshot)
            raw["threads_after"] = raw["bracket_after"]["threads"]
        for role, proc in streams.items():
            record = raw[role]
            record["after"] = _clock(proc)
            _send(proc, "QUIT")
            done, token, first, last, begin, end = _line(proc).split()
            if done != "DONE" or token != record["token"] or proc.stdout.read(1):
                raise ValueError("out of sequence")
            cpu = slot["parameters"]["cpu" if role == main else "peer_cpu"]
            record.update(cpu=int(first), last_cpu=int(last), migrations=[int(begin), int(end)])
            if record["cpu"] != cpu or record["last_cpu"] != cpu or begin != end:
                raise ValueError("probe placement changed")
            record["exit"] = proc.wait(timeout=5)
            if record["exit"] != 0:
                raise ValueError("nonzero receiver exit")
