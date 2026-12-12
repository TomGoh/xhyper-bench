"""持有 Linux 工作进程组，按观察超时监督负载执行并记录进程身份以支持崩溃后清理。

监督进程创建新会话隔离工作进程树，通过启动同步管道确保含 PID 与 /proc/<pid>/stat
启动刻度的 worker.json 落盘后再放行子进程，通过 pidfd 与全整数纳秒截止时刻监听退出；
结束、超时或崩溃恢复时核对启动刻度并扫描进程组全部存活成员，杜绝 PID 复用误杀与孤儿后代漏杀。
"""

import errno
import os
from pathlib import Path
import select
import signal
import subprocess
import time

from ..files import encoded, publish, read_json
from .protocol import child_command, child_environment, receipt

_DEAD_STATES = ("Z", "X", "x")
_NS_PER_SEC = 1_000_000_000


class ProcUnobservableError(OSError):
    """无法可靠读取 /proc 进程状态（如权限不足或非 ENOENT/ESRCH 错误），不能据此判定进程已退出。"""


def _parse_proc_stat(pid: int) -> tuple[str, int, int, int] | None:
    """读取 /proc/<pid>/stat，返回 (state, pgrp, session, starttime)。

    仅当内核明确报告进程不存在（FileNotFoundError / ProcessLookupError）时返回 None；
    权限受限、其他非 ENOENT/ESRCH 的 OSError 或格式异常时抛出 ProcUnobservableError。
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ESRCH):
            return None
        raise ProcUnobservableError(exc.errno, f"cannot inspect /proc/{pid}/stat: {exc.strerror}") from exc
    try:
        rest = raw.rsplit(")", 1)[1].split()
        return rest[0], int(rest[2]), int(rest[3]), int(rest[19])
    except (IndexError, ValueError) as exc:
        raise ProcUnobservableError(errno.EIO, f"malformed /proc/{pid}/stat") from exc


def proc_identity(pid: int) -> tuple[str, int] | None:
    """读取 Linux /proc/<pid>/stat 的进程状态字符与启动刻度（starttime），含僵尸态以防 PID 复用误杀。

    仅在进程确认不存在时返回 None；/proc 不可读时向上抛出 ProcUnobservableError。
    """
    parsed = _parse_proc_stat(pid)
    if parsed is None:
        return None
    return parsed[0], parsed[3]


def proc_start_ticks(pid: int) -> int | None:
    """读取存活进程的启动刻度，已退出或僵尸进程返回 None；/proc 不可读时抛出 ProcUnobservableError。"""
    info = proc_identity(pid)
    if info is None or info[0] in _DEAD_STATES:
        return None
    return info[1]


def _pgid_live_members(pgid: int, min_start_ticks: int) -> list[int]:
    """扫描 /proc 查找属于目标进程组或会话且尚未退出的合法成员（含组长已退出的孤儿后代）。

    枚举 /proc 或读取成员 stat 遇到权限不足或其他非 ENOENT/ESRCH 错误时抛出 ProcUnobservableError。
    """
    members = []
    try:
        entries = os.listdir("/proc")
    except OSError as exc:
        raise ProcUnobservableError(exc.errno, f"cannot list /proc: {exc.strerror}") from exc
    for entry in entries:
        if not entry.isdigit():
            continue
        member_pid = int(entry)
        parsed = _parse_proc_stat(member_pid)
        if parsed is None:
            continue
        state, pgrp, session, starttime = parsed
        if state in _DEAD_STATES:
            continue
        if (pgrp == pgid or session == pgid) and starttime >= min_start_ticks:
            members.append(member_pid)
    return members


def _wait_for_exit(child, notice, directory, prepare_timeout, observation_timeout):
    """等待启动通知、pidfd 退出或全整数纳秒截止时刻。"""
    deadline_ns = time.monotonic_ns() + int(prepare_timeout * _NS_PER_SEC)
    pidfd = os.pidfd_open(child.pid)
    try:
        readers = [notice, pidfd]
        while True:
            remaining_s = max(0.0, (deadline_ns - time.monotonic_ns()) / _NS_PER_SEC)
            ready, _, _ = select.select(readers, [], [], remaining_s)
            if not ready:
                return True, deadline_ns
            if notice in ready:
                readers.remove(notice)
                if os.read(notice, 1):
                    start_ns = int(read_json(directory / "started.json")["start_ns"])
                    deadline_ns = start_ns + int(observation_timeout * _NS_PER_SEC)
            if pidfd in ready:
                return False, deadline_ns
    finally:
        os.close(pidfd)


def run_isolated_case(directory: Path, request: dict, env_overrides: dict[str, str | None] | None = None):
    """在独立进程组与私有工作目录内运行负载，超时强制清理进程组并返回执行结果字典。"""
    scratch = directory / "work"
    scratch.mkdir(exist_ok=True, mode=0o700)
    env = child_environment()
    for key, val in (env_overrides or {}).items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val

    stdout_path = directory / "stdout"
    stderr_path = directory / "stderr"
    with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
        notice_r, notice_w = os.pipe()
        ready_r, ready_w = os.pipe()
        try:
            try:
                child = subprocess.Popen(
                    [*child_command("execute", directory), str(notice_w), str(ready_r)],
                    cwd=scratch, env=env, stdout=stdout, stderr=stderr,
                    stdin=subprocess.DEVNULL, pass_fds=(notice_w, ready_r), start_new_session=True,
                )
            finally:
                os.close(notice_w)
                os.close(ready_r)
            try:
                try:
                    identity = proc_identity(child.pid)
                except ProcUnobservableError:
                    identity = None
                worker_meta = {
                    "pid": child.pid,
                    "pgid": child.pid,
                    "start_ticks": identity[1] if identity is not None else None,
                }
                publish(directory / "worker.json", encoded(worker_meta))
                try:
                    os.write(ready_w, b"1")
                except BrokenPipeError:
                    pass
                finally:
                    os.close(ready_w)
                    ready_w = -1
                timed_out, deadline_ns = _wait_for_exit(
                    child, notice_r, directory,
                    request.get("prepare_timeout_s", 60),
                    request["operation"]["timeout_s"],
                )
            finally:
                if ready_w >= 0:
                    os.close(ready_w)
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                returncode = child.wait()
                kill_recorded_worker(directory)
        finally:
            os.close(notice_r)
        for stream in (stdout, stderr):
            stream.flush()
            os.fsync(stream.fileno())
    return _outcome(directory, returncode, timed_out, deadline_ns)


def _outcome(directory: Path, returncode: int, timed_out: bool, deadline_ns: int):
    """结合退出码、起始标记、终点文件和纳秒截止时刻还原本次负载执行结果。"""
    if returncode == 0 and not timed_out and (directory / "outcome.json").is_file():
        result = read_json(directory / "outcome.json")
        if int(result.get("finished_ns", 0)) <= deadline_ns:
            return result
        timed_out = True
    started = directory / "started.json"
    did_start = started.exists()
    result = receipt(
        "deadline" if timed_out else "target_exit",
        did_start, False,
        returncode if did_start else None,
        reason_code="timeout" if timed_out else "worker_error",
    )
    if not did_start and not timed_out:
        result["observation_end"] = "prerequisite"
    return result


def kill_recorded_worker(directory: Path) -> str:
    """在崩溃恢复或收尾时核对 worker.json 的 PID、启动刻度与进程组全部成员，安全终止残留进程树。"""
    meta_path = directory / "worker.json"
    if not meta_path.is_file():
        return "not_needed"
    meta = read_json(meta_path)
    pid = meta.get("pid")
    pgid = meta.get("pgid", pid)
    expected_ticks = meta.get("start_ticks")
    if type(pid) is not int or type(pgid) is not int or pid <= 0 or pgid <= 0:
        return "not_needed"
    if type(expected_ticks) is not int:
        # Never signal a raw PID without a verified start_ticks anchor.
        return "verified" if (directory / "receipt.json").is_file() else "held_unknown"

    try:
        leader = proc_identity(pid)
    except ProcUnobservableError:
        return "held_unknown"
    if leader is not None and leader[1] != expected_ticks:
        # PID has been reused by an unrelated process; Linux keeps struct pid pinned while
        # any task shares this pgid/sid, so reuse guarantees our group is completely gone.
        return "verified"

    leader_alive = leader is not None and leader[0] not in _DEAD_STATES
    try:
        members = _pgid_live_members(pgid, expected_ticks)
    except ProcUnobservableError:
        return "held_unknown"
    if not leader_alive and not members:
        return "verified"

    def _signal_group(live_members):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            return False
        for mpid in live_members:
            try:
                os.kill(mpid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                return False
        return True

    if not _signal_group(members):
        return "held_unknown"

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        try:
            leader = proc_identity(pid)
        except ProcUnobservableError:
            return "held_unknown"
        if leader is not None and leader[1] != expected_ticks:
            return "verified"
        leader_alive = leader is not None and leader[0] not in _DEAD_STATES
        try:
            members = _pgid_live_members(pgid, expected_ticks)
        except ProcUnobservableError:
            return "held_unknown"
        if not leader_alive and not members:
            return "verified"
        if not _signal_group(members):
            return "held_unknown"
        time.sleep(0.01)
    return "held_unknown"
