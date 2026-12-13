"""Linux 工作机共享的实验占用。跨状态目录串行登记，持有至明确清理。"""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
from uuid import UUID

from .files import digest, encoded, publish, read_json, sync_directory


def cpu_list(text):
    cpus = set()
    for item in text.strip().split(","):
        lo, sep, hi = item.partition("-")
        start, stop = int(lo), int(hi if sep else lo)
        if not 0 <= start <= stop < 1048576:
            raise ValueError("invalid CPU range")
        cpus.update(range(start, stop + 1))
    return cpus


def _cpu_domain(cpu):
    """同时占用整个物理核及共享末级缓存的 CPU 域。"""
    path = Path("/sys/devices/system/cpu") / f"cpu{cpu}"
    siblings = cpu_list((path / "topology/thread_siblings_list").read_text())
    caches = list((path / "cache").glob("index*/shared_cpu_list"))
    if not caches or cpu not in siblings:
        raise ValueError("incomplete processor topology")
    shared = set().union(*(cpu_list(p.read_text()) for p in caches))
    if cpu not in shared:
        raise ValueError("unknown shared cache topology")
    return siblings, shared


def reservation(cpus, mode):
    """并行只接受由管理员分好的隔离分区，禁止在普通亲和性上推断独占。"""
    if (not cpus or any(type(cpu) is not int for cpu in cpus) or len(set(cpus)) != len(cpus)
            or not set(cpus) <= os.sched_getaffinity(0)):
        raise ValueError("requested CPU set unavailable")
    if mode == "exclusive":
        return {"mode": mode, "cpus": sorted(cpus)}
    if mode != "partitioned":
        raise ValueError("invalid isolation mode")
    path = next((line[4:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                 if line.startswith("0::/")), None)
    if not path or ".." in Path(path).parts:
        raise ValueError("expected a dedicated cgroup v2 partition")
    group = Path("/sys/fs/cgroup") / path
    def read(field):
        try:
            return (group / field).read_text().strip()
        except OSError as exc:
            raise ValueError(f"cannot verify partition {field}") from exc

    if (read("cpuset.cpus.partition") != "isolated" or cpu_list(read("cpuset.cpus.effective")) != set(cpus)
            or read("memory.swap.max") != "0" or not read("memory.max").isdigit()):
        raise ValueError("expected isolated CPUs, bounded RAM and zero swap")
    shared = set()
    for cpu in cpus:
        siblings, domain = _cpu_domain(cpu)
        if not siblings <= set(cpus):
            raise ValueError("partial SMT core")
        shared.update(domain)
    return dict(mode=mode, cpus=sorted(cpus), cache=sorted(shared),
                nodes=sorted(cpu_list(read("cpuset.mems.effective"))))


def conflicts(a, b):
    if "exclusive" in (a["mode"], b["mode"]):
        return True
    return any(set(a[key]).intersection(b[key]) for key in ("cpus", "cache", "nodes"))


def _directory():
    # A host reboot ends all local writers. Do not reuse a stale boot's leases.
    boot = UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    return Path("/run/lock") / f"xhyper-bench-{boot}"


@contextmanager
def _locked():
    path = _directory()
    path.mkdir(mode=0o755, exist_ok=True)
    if path.is_symlink() or path.stat().st_uid != os.geteuid():
        raise PermissionError("use the same controller account for host isolation")
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield path
    finally:
        os.close(fd)


def owner(directory):
    """不同账本若偶然出现同一操作名，也不能通过另一目录解除占用。"""
    return digest(encoded(str(directory.resolve())))


def acquire(operation_id, claim, owner):
    """原子检查并登记。控制器硬退出后占用保留，只有原操作的恢复路径可以撤销。"""
    with _locked() as root:
        target = root / f"{UUID(operation_id)}.json"
        for path in root.glob("*.json"):
            if path == target or conflicts(claim, read_json(path)["claim"]):
                return False
        publish(target, encoded({"owner": owner, "claim": claim}))
        return True


def release(operation_id, owner):
    with _locked() as root:
        target = root / f"{UUID(operation_id)}.json"
        if not target.exists():
            return
        if read_json(target)["owner"] != owner:
            raise ValueError("lease belongs to a different execution")
        target.unlink()
        sync_directory(root)


def available(claim):
    """只读检查工作机准入。正式占用仍由 acquire 竞争取得。"""
    root = _directory()
    if not root.exists():
        return True
    with _locked() as path:
        return not any(conflicts(claim, read_json(p)["claim"]) for p in path.glob("*.json"))


def other_emulators(claim, own=None):
    """检测共享 CPU 上的非受管模拟器。进程扫描无法证明整个物理机没有其他负载。"""
    for path in Path("/proc").iterdir():
        if not path.name.isdecimal() or int(path.name) == own:
            continue
        try:
            if not (path / "comm").read_text(errors="replace").startswith("qemu-system-"):
                continue
            if claim["mode"] == "exclusive":
                return True
            if any(set(os.sched_getaffinity(int(t.name))).intersection(claim["cache"])
                   for t in (path / "task").iterdir()):
                return True
        except (ProcessLookupError, FileNotFoundError):
            continue
    return False
