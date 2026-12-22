#!/usr/bin/env python3
"""Offline test transport. Replace only device queries and boot IDs, use the real native node."""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import time

root = Path(__file__).resolve().parent
state = json.loads((root/"phone.json").read_text())
guest = sys.argv[1] == "guest"
if guest:
    script = sys.argv[-1]
else:
    assert sys.argv[1:-1] == ["-s", "private-fixture", "shell", "-T"]
    script = shlex.split(sys.argv[-1])[-1]
record = json.loads((root/"launch.json").read_text())
parts = record["components"]
boot = record["guest"]["boot_id"] if guest else record["host_boot_id"]
if "XHB_ARMED=1" in script:
    binary=root/"xhb-field"
    assert hashlib.sha256(binary.read_bytes()).hexdigest() in script
    with (root/"starts").open("a") as log:
        print("field",guest,file=log)
    with subprocess.Popen([binary,"--field","40"],cwd=root,stdout=subprocess.PIPE,bufsize=0,
                          env=dict(os.environ,XHB_ARMED="1")) as proc:
        hello=proc.stdout.readline().decode().split()
        hello[1]=boot
        print(*hello,flush=True)
        while data:=proc.stdout.read(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.flush()
        sys.exit(proc.wait())
elif script.startswith("awk '{print $22}' /proc/"):
    pid=int(script.split("/")[2])
    print(Path(f"/proc/{pid}/stat").read_text().split()[21])
elif "pswpin" in script:
    print("pswpin 0")
elif "printf \"vcpu %s " in script:
    for i in range(8):
        print("vcpu",i,100+i,200,i,0,0)
        print("3:cpuset:/fixture")
        print("2:cpu:/fixture")
        print("Cpus_allowed_list:",i)
elif "exec " in script:
    args = shlex.split(script.split("exec ")[1])
    assert args[0] == "/fixture/node"
    binary = root/"node"
    assert hashlib.sha256(binary.read_bytes()).hexdigest() in script
    with (root/"starts").open("a") as log:
        print(args[1:], file=log)
    with subprocess.Popen([binary, *args[1:]], stdout=subprocess.PIPE, bufsize=0) as proc:
        hello = proc.stdout.readline().decode().split()
        hello[2] = boot
        if state.get("stale"):
            hello[1] = "old"
        print(*hello, flush=True)
        while data := proc.stdout.read(65536):
            sys.stdout.buffer.write(data)
            sys.stdout.flush()
        sys.exit(proc.wait())
elif "echo gone" in script:
    if state.get("lost"):
        sys.exit(1)
    pid = script.split("test ! -d /proc/")[1].split(";")[0]
    assert not Path("/proc", pid).exists()
    print(boot, "gone", sep="\n")
elif "tr '\\000'" in script and "qcow2" in script:
    print(state.get("cid",2050),6144,1,1)
    print(parts["vm_args"],parts["vm_file"],state.get("disk","8:128 "+hashlib.sha256(b"example-path").hexdigest()),sep="\n")
elif "getconf CLK_TCK" in script:
    print("30.1 200.0",100,sep="\n")
    for cpu in range(8):
        print(cpu,100+cpu,200,cpu,cpu,0,time.monotonic_ns(),2,3,4,5,6,7,8,9,10)
    print("30.2 200.1")
elif "proc/pressure" in script:
    print("mem MemTotal: 6000000")
    if state.get("suite"):
        print("mem MemAvailable: 4500000")
        if not guest:
            print("power mWakefulness=Awake","cpuset /fixture",sep="\n")
    if not guest:
        print("vma Size: 6291456","vma Rss: 5000000","vma ShmemPmdMapped: 3500000",sep="\n")
elif "CPU implementer" in script:
    for cpu in range(8):
        if "efi" in record:
            print("core", cpu, "0x70", "0x862")
        else:
            print("core",cpu,"0x41","0xd05" if cpu<6 else "0xd41")
    print("cache 3 0-7")
elif "Cpus_allowed_list" in script:
    for cpu in range(record["guest"]["vcpus"]):
        print(cpu,100+cpu,200,cpu,cpu,0,time.monotonic_ns())
elif "kernel/tainted" in script:
    print("fixture-g"+record["kernel_commit"][:12], boot, state.get("taint",0), state.get("modules",0),
          750,"never","never",315,0,"AC","Awake",sep="\n")
elif "MemAvailable" in script:
    print("Mlocked: 3456")
elif "MemTotal" in script:
    config = record["guest"]["configuration"] if guest else {}
    print(boot, parts["guest_notes" if guest else "kernel_notes"], "0-%d" % (config["vcpus"]-1) if guest else "0-7",
          config["ram_mib"] * 928 if guest else (13261652 if "efi" in record else 7400000), 4096, parts["guest_probe" if guest else "host_probe"], sep="\n")
    if guest and "efi" in record:
        print("aarch64",state.get("release","example-v10"),parts["guest_os"],parts["guest_cmdline"],sep="\n")
    elif "efi" in record:
        assert "BOOT_IMAGE=/xhyper.img" in script
        print("test-unit","pd2508","build",state.get("cmdline",parts["host_cmdline"]),"VM 123 5678",parts["crosvm"],8,sep="\n")
    elif not guest:
        print(state.get("serial","test-unit"), "ums9632_d52", "build", state.get("boot",parts["boot"]),sep="\n")
        if record.get("guest"):
            print("VM 123 5678", parts["crosvm"], state.get("cpus",record["guest"]["vcpus"]),sep="\n")
else:
    raise ValueError("unknown query")
