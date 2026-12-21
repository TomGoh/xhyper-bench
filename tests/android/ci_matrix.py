"""Exercise the installed Android CLI against two local processes, without ADB."""
import json
import os
from pathlib import Path
import subprocess
import sys
import shutil
from tempfile import TemporaryDirectory

from fixture import REPO, select, setup
from xhyper_bench.android import design
from xhyper_bench.files import read_json


def run(root, scene, builds, cpus):
    work = root / scene
    work.mkdir()
    setup(work, root / "xhb-node")
    inventory = work / "inventory.json"
    frozen = work / "plan.json"
    cli = ["xhyper-bench", "--state-root", work / "state", "--plugin", "builtin:android", "--strict-plugins"]
    python = [sys.executable, "-B", "-W", "error", "-m"]

    def invoke(*args):
        return json.loads(subprocess.check_output(args, cwd=work, text=True, timeout=60))

    params = dict(cpu=cpus[0], peer_cpu=cpus[1], size_kib=32768, repetitions=2)
    author = invoke(*python, "xhyper_bench.android.experiment", inventory, "phone", scene, *builds,
                    "--parameters", json.dumps(params), "--seed", "41")
    if scene == design.SECONDARY:
        author["analysis_set"] = "diagnostic"
    (work / "author.json").write_text(json.dumps(author))
    pid = invoke(*cli, "plan", "author.json", "--inventory", inventory, "--out", frozen)["plan_id"]
    slots = read_json(frozen)["slots"]
    expected = 9 if scene == design.CROSS else 2
    assert len(slots) == expected
    # A wrong device must not consume an attempt. Only the test endpoint is configured.
    select(work, slots[0], serial="other")
    inspection = invoke(*cli, "inspect", frozen, "--inventory", inventory)
    assert not inspection["slots"][0]["observed"]["ready"]
    status = invoke(*cli, "run", frozen, "--inventory", inventory)
    assert status["attempts"] == 0
    while status["attempts"] < expected:
        previous = status["attempts"]
        select(work, slots[previous])
        status = invoke(*cli, "resume", pid, "--inventory", inventory)
        assert status["attempts"] > previous, status
    assert status["state"] == "closed", status
    invoke(*cli, "export", pid, "--out", "snapshot")
    report = invoke(*cli, "report", "snapshot", "--reference", next(iter(author["variants"])))["plans"][0]
    assert report["finalized"] and report["coverage"]["first_attempt"]["completed"] == expected, report["coverage"]
    assert len(report["observations"]) == 2 * expected
    assert all(o["eligibility"] == "eligible" and not o["exclusions"] for o in report["observations"])
    audit = invoke(*python, "xhyper_bench.android.calibration", "snapshot")
    assert audit["eligible_for_freeze"] == (scene == design.SECONDARY)
    assert not audit["uncovered_slots"]
    assert len(audit["measurements"]) == (6 if scene == design.CROSS else 2)
    assert all(len(m["windows"]) == 2 and all(w["reason"] == "verified" for w in m["windows"])
               for m in audit["measurements"])
    if scene == design.CROSS:
        contrasts = invoke(*python, "xhyper_bench.android.contrasts", "snapshot", "--reference", "base")
        rows = contrasts["complete_contrasts"]
        assert len(rows) == 2 and all(set(row["cells"]) == set(builds) for row in rows)
    print(f"{scene}: {expected} first attempts and {2 * expected} observations verified")


if __name__ == "__main__":
    cpus = sorted(os.sched_getaffinity(0) & set(range(4)))
    if len(cpus) < 2:
        raise SystemExit("This fixture needs two online CPUs in the emulated four-vCPU guest")
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copytree(REPO / "probes/linux", root / "linux")
        subprocess.run(["make", "-C", root / "linux", "xhb-node", "CPPFLAGS=-DXHB_NATIVE_SHA256"],
                       check=True, timeout=45)
        (root / "linux/xhb-node").replace(root / "xhb-node")
        run(root, design.CROSS, ["base", "previous", "next"], cpus)
        run(root, design.SECONDARY, ["base"], cpus)
