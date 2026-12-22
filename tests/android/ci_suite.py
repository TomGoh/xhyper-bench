"""Smoke and fault rehearsal using the public CLI, real local workers and a synthetic device."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from uuid import uuid4
from fixture import setup, REPO
from xhyper_bench.files import encoded, digest, read_json


def exercise(root):
    tmp = root / "build"
    shutil.copytree(REPO / "probes/linux", tmp)
    subprocess.run(["make", "-C", tmp, "xhb-node", "xhb-field"], check=True, timeout=60)
    (tmp / "xhb-field").replace(root / "xhb-field")
    ref = setup(root, tmp / "xhb-node")
    inv = read_json(REPO / "examples/android/suite.inventory.example.json")
    cfg = dict(ref["android"]["illustration-only"], product="pd2508", stop_epoch=int(time.time()) + 1800)
    inv["android"] = {"example-tablet": cfg}
    a = inv["artifact_sets"]["installed"]
    parts = a["components"]
    sha = digest((root / "node").read_bytes())
    parts.update(
        host_probe=sha,
        guest_probe=sha,
        system=digest(b"build"),
        field_probe=digest((root / "xhb-field").read_bytes()),
    )
    a["sha256"] = digest(encoded(parts))
    record = dict(
        target_id="example-tablet",
        components=parts,
        host_boot_id=str(uuid4()),
        ram_gib=16,
        evidence_sha256=digest(b"illustration"),
        efi=dict(
            entry="/xhyper.img",
            **{k: parts[k] for k in ("boot", "kernel", "kernel_notes", "xhyper", "manager", "grub", "fat")},
        ),
        guest=dict(
            pid=123,
            start_ticks=5678,
            boot_id=str(uuid4()),
            vcpus=8,
            configuration=dict(
                vcpus=8, ram_mib=6144, page_policy="request_hugepages", cid=2050, release="example-v10"
            ),
        ),
    )
    for name, out in [("launch", record), ("inventory", inv), ("phone", dict(suite=True))]:
        (root / (name + ".json")).write_bytes(encoded(out))
    cmd = [
        sys.executable,
        "-B",
        "-W",
        "error",
        "-m",
        "xhyper_bench",
        "--plugin",
        "builtin:suite",
        "--strict-plugins",
    ]

    def invoke(*args):
        return json.loads(subprocess.check_output([*cmd, *args], cwd=root, timeout=90))

    config = ["--inventory", "inventory.json"]
    cpus = sorted(os.sched_getaffinity(0) & set(range(8)))
    if len(cpus) < 2:
        raise SystemExit("two logical CPUs needed")
    for name, lost in (("pair", False), ("lost", True)):
        target = root / name
        invoke("suite", "compose", "field.host.copy", "--out", str(target))
        author = read_json(target)
        author["cases"][0]["parameters"].update(cpu=cpus[0], peer_cpu=cpus[1])
        target.write_bytes(encoded(author))
        path = name + ".json"
        (root / "phone.json").write_bytes(encoded(dict(suite=True, lost=lost)))
        plan = invoke("plan", name, *config, "--out", path)
        pid = plan["plan_id"]
        result = invoke("run", path, *config)
        count = len((root / "starts").read_text().splitlines())
        assert count == (4 if lost else 2), result
        (root / "phone.json").write_bytes(encoded(dict(suite=True)))
        recovered = invoke("resume", pid, *config)
        assert count == len((root / "starts").read_text().splitlines()), "replayed operation"
        export = name + "-export"
        invoke("export", pid, "--out", export)
        report = invoke("report", export)["plans"][0]
        audit = invoke("suite", "analyze", export)
        print(name, result, recovered, audit["attempts"], flush=True)
        assert not report["cleanup_pending"]
        if lost:
            assert not audit["observations"]
        else:
            assert audit["details"][0]["verified"] and len(audit["observations"]) == 8
            assert all(row["eligibility"] == "eligible" for row in audit["observations"])


if __name__ == "__main__":
    if len(sys.argv) > 1:
        dest = Path(sys.argv[1]).resolve()
        dest.mkdir()
        exercise(dest)
    else:
        with TemporaryDirectory() as temp:
            exercise(Path(temp))
