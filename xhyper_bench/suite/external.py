"""Pinned workloads with independent upstream outputs."""

import json
from contextlib import ExitStack
from pathlib import Path
import math
import re
import shlex
import subprocess
import time

from ..android import accounting
from ..android.device import _path
from ..android.stream import _line, _send
from ..files import digest
from ..workloads.coexistence import object_json
from ..reporting.field import render
from . import runner
from .evidence import metric

NETWORK = ("iperf3", "netperf")


def binary(name):
    if name in ("coremark", "netperf", "glmark2"):
        return name
    if name.startswith("fio-"):
        return "fio"
    return {"fs-mark": "fs_mark", "iperf3": "iperf3", "egl": "render", "video": "ffmpeg", "audio": "ffmpeg"}[
        name
    ]


def describe(role, name):
    tool = binary(name)
    cap = "suite-" + tool
    caps = {role: [cap]}
    if tool in NETWORK:
        caps = {r: [cap, "private-data-link"] for r in ("host", "guest")}
    if name == "netperf":
        caps["host" if role == "guest" else "guest"] = ["suite-netserver-pair", "private-data-link"]
    component = "tool_" + tool + ("_" + role if tool == "render" else "")
    measures = {
        "glmark2": ["build_fps", "shading_fps"],
        "coremark": ["iterations_s"],
        "netperf": ["transactions_s", "mean_us"],
        "fio": ["iops", "p99_ns"],
        "fs_mark": ["files_s"],
        "iperf3": ["send_bps", "receive_bps"],
        "ffmpeg": ["encode_ns", "decode_ns"],
        "render": ["init_ns", "median_ns"],
    }[tool]
    units = {
        "build_fps": "frames/s",
        "shading_fps": "frames/s",
        "iterations_s": "iterations/s",
        "transactions_s": "transactions/s",
        "iops": "IOPS",
        "files_s": "files/s",
        "send_bps": "bits/s",
        "receive_bps": "bits/s",
    }
    return caps, {
        f"{role}.{name}.{k}": metric(
            role,
            units.get(k, "us" if k == "mean_us" else "ns"),
            component,
            direction="higher" if k in units else "lower",
        )
        for k in measures
    }


def arguments(name, serving=False):
    if name == "glmark2":
        fixed = [
            "--data-path",
            "@data",
            "--off-screen",
            "--size",
            "640x360",
            "--frame-end",
            "finish",
            "-b",
            "build:duration=1:use-vbo=true",
            "-b",
            "shading:duration=1:shading=gouraud",
        ]
        return [fixed + ["--validate"], fixed]
    if name == "coremark":
        return [["0", "0", "0x66", "0", "7", "1", "2000"]]
    if name == "netperf":
        if serving:
            return [["-D", "-f", "-N", "-4", "-L", "@self,inet", "-p", "39737"]]
        return [
            [
                "-4",
                "-H",
                "@peer",
                "-L",
                "@self",
                "-p",
                "39737",
                "-l",
                "-2048",
                "-t",
                "TCP_RR",
                "-v",
                "2",
                "--",
                "-r",
                "64,64",
            ]
        ]
    if name.startswith("fio-"):
        mode = {"fio-read": "randread", "fio-write": "randwrite", "fio-seq": "read"}[name]
        return [
            [
                "--name=xhb",
                "--filename=io.bin",
                "--ioengine=psync",
                "--iodepth=1",
                "--size=8m",
                "--bs=4k",
                "--rw=" + mode,
                "--randrepeat=1",
                "--thread=1",
                "--end_fsync=1",
                "--unlink=1",
                "--output-format=json",
                "--eta=never",
            ]
        ]
    if name == "fs-mark":
        return [["-d", ".", "-n", "32", "-s", "4096", "-t", "1", "-S", "1", "-L", "1", "-l", "result.log"]]
    if name == "iperf3":
        port = ["-B", "@self", "-p", "39735"]
        if serving:
            return [["-s", *port, "-1", "-J"]]
        return [["-c", "@peer", *port, "-t", "2", "-b", "16000000", "-l", "32768", "-P", "1", "-J"]]
    if name == "egl":
        return [["offscreen"]]
    if name not in ("video", "audio"):
        raise ValueError("unknown tool")
    video = name == "video"
    base = ["-nostdin", "-benchmark", "-hide_banner", "-nostats", "-threads", "1"]
    source = [
        "-f",
        "lavfi",
        "-i",
        (
            "testsrc2=size=640x360:rate=30:duration=2"
            if video
            else "sine=frequency=441:duration=5:sample_rate=48000"
        ),
    ]
    options = ["-c:v", "rawvideo", "-pix_fmt", "yuv420p"] if video else ["-c:a", "pcm_s16le"]
    check = (
        options
        + ["-f", "hash", "-hash", "sha256", "-"]
        + options
        + ["-f", "framehash", "-hash", "sha256", "-"]
    )
    codec = ["-c:v", "ffv1", "-threads", "1", "-f", "matroska"] if video else ["-c:a", "flac", "-f", "flac"]
    return [
        base + source + check,
        base + source + codec + ["-n", "clip.dat"],
        base + ["-i", "clip.dat"] + check,
    ]


def component(role, name, serving=False):
    if serving and name == "netperf":
        return "tool_netserver_pair"
    return "tool_" + binary(name) + ("_" + role if name == "egl" else "")


def scratch(device, role, operation):
    return _path(str(Path(device.executable(role)).parent / ("job-" + digest(operation.encode())[:24])))


def invocation(device, slot, raw, role, name, serving):
    folder = Path(device.executable(role)).parent
    tool = "netserver-pair" if serving and name == "netperf" else binary(name)
    exe = _path(str(folder / tool)) if name not in ("audio", "video") else "/usr/bin/ffmpeg"
    expected = raw["snapshot"]["components"][component(role, name, serving)]
    boot = raw["snapshot"]["nodes"][role]["boot"]
    work = scratch(device, role, raw["operation_id"])
    commands = arguments(name, serving)
    cpu = slot["parameters"]["peer_cpu" if serving else "cpu"]
    names = {}
    if name in NETWORK:
        pair = runner.private_link(device.config)
        names = {"@self": pair[role], "@peer": pair["host" if role == "guest" else "guest"]}
    if name == "netperf":
        names["@self,inet"] = names["@self"] + ",inet"
    body = []
    if name == "glmark2":
        data = _path(str(folder / "glmark2-data"))
        names["@data"] = data
        manifest = raw["snapshot"]["components"]["gl_assets"]
        body.append(f"""(cd {data}
v=$(sha256sum SHA256SUMS)
test "${{v%% *}}" = {manifest}
sha256sum -c SHA256SUMS >/dev/null)""")
    for i, cmd in enumerate(commands):
        args = shlex.join([exe, *(names.get(v, v) for v in cmd)])
        body.extend(
            [
                f"echo BEGIN {i} $(date +%s%N)",
                f"taskset {1 << cpu:x} {args} 2>&1",
                f"echo; echo FINISH {i} $(date +%s%N)",
            ]
        )
    if name == "netperf" and serving:
        body = [
            f"""export XHB_LOCAL_ADDR={names["@self"]} XHB_REMOTE_ADDR={names["@peer"]}
echo BEGIN 0 $(date +%s%N)
taskset {1 << cpu:x} {args} 2>&1 &
child=$!
read -r stop
test "$stop" = STOP
test "$(readlink /proc/$child/exe)" = {exe}
kill -TERM "$child"
status=0
wait "$child" 2>/dev/null || status=$?
child=
test "$status" = 143
echo
echo FINISH 0 $(date +%s%N)"""
        ]
    script = f"""set -eu
export LC_ALL=C DISPLAY=:0
test "$(cat /proc/sys/kernel/random/boot_id)" = {boot}
hash=$(sha256sum {exe})
test "${{hash%% *}}" = {expected}
cd {folder}
test "$(df -Pk . | tail -1 | awk '{{print $4}}')" -ge 524288
echo READY {boot} $$ $(awk '{{print $22}}' /proc/$$/stat) "${{hash%% *}}"
read -r command
test "$command" = GO
umask 077
mkdir {work}
cd {work}
child=
finish_job() {{
  if [ -n "$child" ];then
    if [ "$(readlink /proc/$child/exe || true)" = {exe} ];then
        kill -TERM "$child" 2>/dev/null || :
        wait "$child" 2>/dev/null || :
    fi
  fi
  rm -f ./io.bin ./clip.dat ./result.log ./result.log.* ./*~~~~~~~~*
  cd ..
  rmdir {work}
}}
trap finish_job EXIT
{chr(10).join(body)}
echo DONE"""
    return (
        runner.command(device, role, "exec timeout -k 3 65 sh -c " + shlex.quote(script)),
        dict(args=commands, cpu=cpu, sha256=expected),
    )


def clean_network(data, role, config):
    """Retain the observed link binding, never the connection parameters or session token."""

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                # iperf 3.18 emits this field twice in its server start banner.
                if key != "target_bitrate" or type(value) is not int or result[key] != value:
                    raise ValueError("conflicting iperf output")
            result[key] = value
        return result

    parsed = json.loads(data, object_pairs_hook=unique)
    start = parsed["start"]
    (link,) = start["connected"]
    peer = "host" if role == "guest" else "guest"
    pair = runner.private_link(config)
    if link["local_host"] != pair[role] or link["remote_host"] != pair[peer]:
        raise ValueError("unexpected data peer")
    for label, r in (("local_host", role), ("remote_host", peer)):
        link[label] = r
    for key in ("system_info", "connecting_to", "accepted_connection", "cookie"):
        start.pop(key, None)
    return parsed


def run(adapter, device, slot, state, raw):
    _, front, name = slot["case_id"].split(".", 2)
    peer = "guest" if front == "host" else "host"
    roles = [peer, front] if name in NETWORK else [front]
    end = device.config["stop_epoch"]
    if time.time() + 120 >= end:
        raise ValueError("insufficient lease")
    s = raw["session"] = dict(start=time.time(), stop_epoch=end, receivers={}, runs={})
    if name in NETWORK:
        s["data_link"] = runner.link_identity(device, state)
    s["environment_before"] = runner.environment(device, state)
    s["threads_before"] = accounting.capture(device, state)
    procs = {}
    with ExitStack() as stack:
        for r in roles:
            argv, rec = invocation(device, slot, raw, r, name, r != front)
            p = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
            stack.callback(runner.finish, p)
            procs[r] = p
            label, boot, pid, ticks, sha = _line(p).split()
            if (
                label != "READY"
                or boot != state["nodes"][r]["boot"]
                or int(pid) < 2
                or int(ticks) < 1
                or sha != rec["sha256"]
            ):
                raise ValueError("invalid tool handshake")
            receiver = dict(boot=boot, pid=int(pid), start_ticks=int(ticks))
            s["receivers"][r] = receiver
            s["runs"][r] = rec
            adapter.checkpoint(dict(receivers={r: dict(receiver)}, scratch=True))
        for r in roles:
            if name in NETWORK and r == front:
                port = 39735 if name == "iperf3" else 39737
                # The one-shot server must have completed its normal authorization.
                for i in range(15):
                    if device.read(
                        peer,
                        f"ss -lnt | grep -F '{runner.private_link(device.config)[peer]}:{port} ' | wc -l",
                    ) == ["1"]:
                        break
                    time.sleep(0.5)
                else:
                    raise ValueError("server not ready")
            adapter.checkpoint(dict(issued={r: True}))
            _send(procs[r], "GO")
        for r in roles[::-1]:
            if name == "netperf" and r == peer:
                _send(procs[peer], "STOP")
            proc = procs[r]
            output = proc.stdout.read(2**21)
            code = proc.wait(timeout=4)
            rec = s["runs"][r]
            rec["exit"] = code
            if code or not output.endswith(b"DONE\n"):
                rec["failure_sha256"] = digest(output)
                if name not in NETWORK:
                    rec["failure"] = output[:1024].decode(errors="replace")
                raise ValueError("tool failed or incomplete")
            chunks = re.findall(r"^BEGIN (\d+) (\d+)\n(.*?)\nFINISH \1 (\d+)\n", output.decode(), re.M | re.S)
            rec["out"] = []
            for n, begin, text, stop in chunks:
                payload = clean_network(text, r, device.config) if name == "iperf3" else text.strip()
                if name == "netperf":
                    for side, address in runner.private_link(device.config).items():
                        payload = payload.replace(address, side)
                rec["out"].append(dict(index=int(n), begin=int(begin), end=int(stop), output=payload))
            node = s["receivers"][r]
            node["gone"] = device.gone(r, node["boot"], node["pid"])
    s["threads_after"] = accounting.capture(device, state)
    s["deltas"] = accounting.delta(s["threads_before"], s["threads_after"])
    s["environment_after"] = runner.environment(device, state)
    s["after"] = device.snapshot(slot)
    s["end"] = time.time()


def fio(name, text):
    result = object_json(text)
    (job,) = result["jobs"]
    expected = dict(a[2:].split("=", 1) for a in arguments(name)[0][:-2])
    if result["fio version"] != "fio-3.41" or job["error"] != 0 or job["job options"] != expected:
        raise ValueError("fio invocation")
    row = job["write" if name == "fio-write" else "read"]
    if (
        row["io_bytes"] != 8388608
        or row["total_ios"] != 2048
        or row["short_ios"] != 0
        or row["drop_ios"] != 0
        or row["clat_ns"]["N"] != 2048
        or row["runtime"] <= 0
        or abs(row["iops"] - 2048000 / row["runtime"]) > 0.01
    ):
        raise ValueError("short fio job")
    return dict(iops=row["iops"], p99_ns=row["clat_ns"]["percentile"]["99.000000"])


def iperf(client, server, role):
    for d in (client, server):
        spec = d["start"]["test_start"]
        if (
            d.get("error")
            or d["start"]["version"] != "iperf 3.18"
            or any(
                spec[k] != v
                for k, v in dict(
                    protocol="TCP",
                    num_streams=1,
                    reverse=0,
                    bidir=0,
                    omit=0,
                    duration=2,
                    blksize=32768,
                    target_bitrate=16000000,
                    bytes=0,
                ).items()
            )
        ):
            raise ValueError("iperf3 parameters")
    (c,) = client["start"]["connected"]
    (s,) = server["start"]["connected"]
    other = "guest" if role == "host" else "host"
    if (
        c["local_host"] != role
        or c["remote_host"] != other
        or s["local_host"] != other
        or s["remote_host"] != role
        or c["remote_port"] != 39735
        or s["local_port"] != 39735
        or c["local_port"] != s["remote_port"]
    ):
        raise ValueError("unpaired stream")
    tx, rx = client["end"]["sum_sent"], server["end"]["sum_received"]
    if (
        not 0 < rx["bytes"] <= tx["bytes"] <= 5 * 1048576
        or client["end"]["sum_received"]["bytes"] != rx["bytes"]
    ):
        raise ValueError("invalid transfer")
    for row in (tx, rx):
        if (
            not 1.9 <= row["seconds"] < 5
            or abs(row["bits_per_second"] - row["bytes"] * 8 / row["seconds"]) > 1
        ):
            raise ValueError("inconsistent payload rate")
    return dict(send_bps=tx["bits_per_second"], receive_bps=rx["bits_per_second"])


def coremark(text):
    if (
        "Correct operation validated." not in text
        or "ERROR!" in text
        or "2K performance run parameters" not in text
        or "CoreMark 1.0" not in text
    ):
        raise ValueError("unvalidated calculation")

    def value(label):
        (found,) = re.findall(r"^" + re.escape(label) + r"\s*:\s*(\S+)", text, re.M)
        return found

    for label, expected in (
        ("seedcrc", "0xe9f5"),
        ("[0]crclist", "0xe714"),
        ("[0]crcmatrix", "0x1fd7"),
        ("[0]crcstate", "0x8e3a"),
    ):
        if value(label) != expected:
            raise ValueError("incorrect validation checksum")
    elapsed = float(value("Total time (secs)"))
    rate = float(value("Iterations/Sec"))
    if not 10 <= elapsed < 60 or abs(rate * elapsed - int(value("Iterations"))) > 0.1:
        raise ValueError("short or inconsistent trial")
    return dict(iterations_s=rate)


def netperf(client, server, role, peer):
    if (
        f"TEST from {role} () port 0 AF_INET to {peer} () port 0 AF_INET" not in client
        or f"Starting netserver with host '{peer}' port '39737'" not in server
    ):
        raise ValueError("unbound request/response pair")
    elapsed, rate = re.findall(r"^\s*\d+\s+\d+\s+64\s+64\s+([\d.]+)\s+([\d.]+)\s*$", client, re.M)[0]
    row = client.splitlines()[-1].split()
    latency, tps = map(float, row[4:6])
    if (
        len(row) != 8
        or abs(float(rate) - tps) > 0.01
        or abs(latency * tps - 1e6) > 50
        or abs(float(elapsed) - 2048 / tps) > 0.006
    ):
        raise ValueError("invalid netperf transaction count")
    return dict(mean_us=latency, transactions_s=tps)


def glmark(validation, measurement):
    rows = {}
    if (
        "glmark2 2023.01" not in validation
        or "glmark2 2023.01" not in measurement
        or not re.search(r"Surface Size:\s+640x360 ", measurement)
    ):
        raise ValueError("unexpected glmark2 build or dimensions")
    (renderer,) = re.findall(r"^\s*GL_RENDERER:\s*(.+)$", measurement, re.M)
    if not renderer or re.findall(r"^\s*GL_RENDERER:\s*(.+)$", validation, re.M) != [renderer]:
        raise ValueError("renderer changed")
    for name, option in (("build", "use-vbo=true"), ("shading", "shading=gouraud")):
        tag = f"[{name}] duration=1:{option}: "
        if validation.splitlines().count(tag + "Validation: Success") != 1:
            raise ValueError("unverified scene")
        fps, ms = re.findall(
            "^" + re.escape(tag) + r"FPS: (\d+) FrameTime: ([0-9.]+) ms$", measurement, re.M
        )[0]
        if abs(int(fps) * float(ms) - 1000) > max(2.0, float(ms)):
            raise ValueError("frame time mismatch")
        rows[name + "_fps"] = int(fps)
    return rows


def decode(slot, raw):
    _, role, name = slot["case_id"].split(".", 2)
    s = raw["session"]
    peer = "guest" if role == "host" else "host"
    expected = {role, peer} if name in NETWORK else {role}
    if (
        s["after"] != raw["snapshot"]
        or not s["start"] < s["end"] < s["stop_epoch"]
        or s["end"] - s["start"] > slot["timeout_s"]
        or set(s["runs"]) != expected
        or set(s["receivers"]) != expected
        or accounting.delta(s["threads_before"], s["threads_after"]) != s["deltas"]
    ):
        raise ValueError("external identity")
    for side in ("before", "after"):
        runner.check_env(s["environment_" + side])
    for who, r in s["runs"].items():
        cmd = arguments(name, who != role)
        node = s["receivers"][who]
        if (
            node["boot"] != s["after"]["nodes"][who]["boot"]
            or node["pid"] <= 1
            or node["start_ticks"] < 1
            or not node["gone"]
            or r["exit"] != 0
            or r["args"] != cmd
            or r["sha256"] != slot["artifact"]["components"][component(who, name, who != role)]
            or r["cpu"] != slot["parameters"]["cpu" if who == role else "peer_cpu"]
            or len(r["out"]) != len(cmd)
            or any(x["index"] != i or x["end"] <= x["begin"] for i, x in enumerate(r["out"]))
        ):
            raise ValueError("invalid tool receipt")
    runs = s["runs"][role]["out"]
    text = runs[0]["output"]
    if name == "glmark2":
        if not slot["artifact"]["components"].get("gl_assets"):
            raise ValueError("missing glmark data")
        values = glmark(text, runs[1]["output"])
    elif name == "netperf":
        if s["data_link"] != slot["artifact"]["components"]["data_link"]:
            raise ValueError("network binding")
        values = netperf(text, s["runs"][peer]["out"][0]["output"], role, peer)
    elif name == "coremark":
        values = coremark(text)
    elif name.startswith("fio-"):
        values = fio(name, text)
    elif name == "fs-mark":
        if "Version 3.3, 1 thread(s)" not in text or "INBAND FSYNC" not in text:
            raise ValueError("fs_mark version or mode")
        (rate,) = re.findall(r"^\s*\d+\s+32\s+4096\s+([\d.]+)\s+\d+\s*$", text, re.M)
        values = dict(files_s=float(rate))
    elif name == "iperf3":
        if s["data_link"] != slot["artifact"]["components"]["data_link"]:
            raise ValueError("network binding")
        values = iperf(text, s["runs"][peer]["out"][0]["output"], role)
    elif name == "egl":
        node = s["receivers"][role]
        lines = text.splitlines()
        warnings = []
        while lines and lines[0].startswith("libEGL warning: "):
            warnings.append(lines.pop(0))
        info = render(
            dict(
                before=raw["snapshot"],
                after=s["after"],
                mode="offscreen",
                role=role,
                digest=s["runs"][role]["sha256"],
                started=s["start"],
                end=s["end"],
                deadline=s["stop_epoch"],
                pid=node["pid"],
                ticks=node["start_ticks"],
                gone=True,
                exit=0,
                lines=lines,
            )
        )
        values = dict(init_ns=info["init_ns"], median_ns=info["warm_median_ns"])
    else:
        checks = []
        for r in (runs[0], runs[2]):
            (h,) = re.findall(r"^SHA256=([a-f0-9]{64})$", r["output"], re.M)
            sizes = [int(line.split(",")[4]) for line in r["output"].splitlines() if line.startswith("0,")]
            if sum(sizes) != (20736000 if name == "video" else 480000) or (
                name == "video" and len(sizes) != 60
            ):
                raise ValueError("media length")
            checks.append(h)
        if checks[0] != checks[1] or "bench: utime=" not in runs[1]["output"]:
            raise ValueError("content mismatch")
        values = dict(
            encode_ns=runs[1]["end"] - runs[1]["begin"], decode_ns=runs[2]["end"] - runs[2]["begin"]
        )
    if not all(math.isfinite(x) and x > 0 for x in values.values()):
        raise ValueError("invalid tool score")
    details = dict(values=values, threads=s["deltas"])
    if name == "egl":
        details.update(render=info, warnings=warnings)
    return {f"{role}.{name}.{k}": v for k, v in values.items()}, details
