"""在实际工作机核验输入、占用和环境。控制端本地调用与池派发使用相同的执行路径。"""
import argparse
import os
from pathlib import Path
import shutil
import threading
from uuid import UUID

from .. import isolation
from ..files import digest, encoded, publish, read_json
from ..local.supervisor import kill_recorded_worker
from . import environment, worker
from .artifacts import bundle_identity, machine_id, sha256
from .launch import PROGRAM, relocate


def code_identity():
    """核对实际执行器与工作负载封装。绝对安装路径不参与比较。"""
    root = Path(__file__).resolve().parents[1]
    files = [*root.rglob("*.py"), root / "plan-v1.schema.json"]
    return digest(encoded({str(p.relative_to(root)): sha256(p) for p in files}))


# 修改工作树不能让已导入旧模块的进程自称在执行一份新计划。
LOADED_SHA256 = code_identity()


def executor_matches(slot):
    return slot.get("executor_sha256") == LOADED_SHA256 == code_identity()


def claim_for(config):
    cpus = config.get("cpus", sorted(os.sched_getaffinity(0)))
    return isolation.reservation(cpus, config.get("isolation", "exclusive"))


def stop(directory, operation_id, timeout):
    """只处理原操作登记的进程组。确认退出之后再解除跨控制器占用。"""
    state = kill_recorded_worker(directory / "qemu-process", timeout_s=timeout)
    if state == "held_unknown":
        return state
    private = directory / "boot-inputs"
    if private.is_symlink():
        return "held_unknown"
    if private.exists():
        for name in ("xhyper.img", "host-initrd.img"):
            (private / name).unlink(missing_ok=True)
        private.rmdir()
    isolation.release(operation_id, isolation.owner(directory))
    return "verified"


def _run_monitored(request, directory, claim):
    cpus = request["cpus"]
    before = environment.snapshot(cpus)
    publish(directory / "before.json", encoded(before))
    done = threading.Event()
    issues, unknown = set(), set()
    samples = []
    controller_group = Path("/proc/self/cgroup").read_bytes()

    def sample():
        while not done.wait(1):
            try:
                pid = read_json(directory / "qemu-process" / "worker.json")["pid"]
                if (Path("/proc") / str(pid) / "cgroup").read_bytes() != controller_group:
                    unknown.add("emulator.cgroup")
                if claim_for(request) != claim:
                    issues.add("changed.partition")
                current = environment.snapshot(cpus)
                observed = environment.assess(before, current)
                issues.update(observed["issues"])
                unknown.update(observed["unknown"])
                if isolation.other_emulators(claim, pid):
                    issues.add("other_emulator")
                for t in (Path("/proc") / str(pid) / "task").iterdir():
                    if os.sched_getaffinity(int(t.name)) != set(cpus):
                        issues.add("affinity_drift")
                samples.append(dict(at=current["start_ns"], fingerprint=observed["fingerprint"],
                                    frequency_khz=current["frequency_khz"], temperature_mc=current["temperature_mc"],
                                    pressure=current["pressure_us"], available=current["memory"]["available_bytes"]))
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (ValueError, KeyError, OSError):
                issues.add("sampling_failed")
                return

    monitor = threading.Thread(target=sample, name="qemu-placement")
    monitor.start()
    try:
        result = worker.run(request, directory)
    finally:
        done.set()
        monitor.join()
    after = environment.snapshot(cpus)
    assessment = environment.assess(before, after)
    times = [before["start_ns"], *(row["at"] for row in samples), after["end_ns"]]
    assessment["max_sample_gap_ns"] = max(end - start for start, end in zip(times, times[1:]))
    # A monitor can miss a process or a whole sampling interval during heavy contention.
    if assessment["max_sample_gap_ns"] > 3_000_000_000:
        unknown.add("sampling_gap")
    try:
        if claim_for(request) != claim:
            issues.add("changed.partition")
    except (OSError, ValueError):
        issues.add("lost.partition")
    assessment["unknown"] = sorted(unknown.union(assessment["unknown"]))
    if isolation.other_emulators(claim):
        issues.add("other_emulator")
    assessment["issues"] = sorted(issues.union(assessment["issues"]))
    publish(directory / "environment.json", encoded(dict(before=before, after=after, samples=samples, assessment=assessment)))
    return result


def execute(request, directory):
    """从计划派生的请求只授予一次启动，工作机独立验证文件和调度身份。"""
    operation = str(UUID(request["operation_id"]))
    machine = machine_id(request)
    if machine != request["worker_id"] or machine != request["slot"]["target_id"]:
        raise ValueError("worker mismatch")
    if request["code_sha256"] != LOADED_SHA256 or not executor_matches(request["slot"]):
        raise ValueError("worker code mismatch")
    root, binary = Path(request["bundle"]), Path(request["executable"])
    if not root.is_absolute() or not binary.is_absolute():
        raise ValueError("expected absolute bundle and emulator paths")
    actual, argv, release = bundle_identity(root, binary)
    expected = request["slot"]["artifact"]
    if actual != {k: expected.get(k) for k in ("sha256", "components", "commits")}:
        raise ValueError("worker artifact mismatch")
    dispatch = {}
    launcher = binary
    if request["runner"] == "pool":
        dispatch = dict(job_id=f"bench-{operation}", dispatch_no=1)
        if (os.environ.get("QP_ID") != dispatch["job_id"] or os.environ.get("QP_HOST") != machine
                or os.environ.get("QP_ATTEMPT") != "1"):
            raise ValueError("pool dispatch mismatch")
        launcher = Path(os.environ["QP_W"]) / "shim" / PROGRAM
        os.environ["QP_QEMU_REAL"] = str(binary)
    claim = claim_for(request)
    owner = isolation.owner(directory)
    if isolation.other_emulators(claim) or not isolation.acquire(operation, claim, owner):
        raise RuntimeError("busy worker")
    try:
        # Preserve parameter order without publishing workstation-specific paths.
        launch = dict(normalized=argv, components=actual["components"], claim=claim,
                      placement=request["placement"], kernel_release=release,
                      code_sha256=request["code_sha256"], worker_id=machine, **dispatch)
        publish(directory / "launch.json", encoded(launch))
        # A replacement of the build path cannot change the bytes booted by this attempt.
        private = directory / "boot-inputs"
        private.mkdir(mode=0o700)
        for name, key in (("xhyper.img", "image"), ("host-initrd.img", "host_initrd")):
            dest = private / name
            shutil.copyfile(root / name, dest)
            dest.chmod(0o400)
            if sha256(dest) != actual["components"][key]:
                raise ValueError("input changed during staging")
        payload = dict(request, kernel_release=release, argv=relocate(argv, private, launcher),
                       actual_artifact_sha256=actual["sha256"], actual_artifact_components=actual["components"])
        result = _run_monitored(payload, directory, claim)
        if not executor_matches(request["slot"]):
            raise ValueError("worker code changed during run")
        if sha256(binary) != actual["components"]["qemu"]:
            raise ValueError("emulator changed during run")
    finally:
        stopped = stop(directory, operation, request["slot"].get("stage_timeouts", {}).get("stop_s", 5))
    result.update(dispatch)
    result["cleanup_state"] = stopped
    result["evidence_sha256"] = {name: sha256(directory / name) for name in
                                 ("events.jsonl", "stdout.txt", "console.log", "environment.json", "launch.json")}
    publish(directory / "result.json", encoded(result), replace=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("directory", type=Path)
    opts = parser.parse_args()
    request = read_json(opts.request)
    if request["runner"] != "pool":
        parser.error("expected pool request")
    opts.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    result = execute(request, opts.directory)
    return 0 if result["completed"] and result["cleanup_state"] == "verified" else 1


if __name__ == "__main__":
    raise SystemExit(main())
