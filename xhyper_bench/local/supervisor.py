"""监督本地前台工作进程，使用启动管道、进程身份和同一会话内的成员核验隔离尝试。"""

import errno
import os
from pathlib import Path
import select
import signal
import subprocess
import time
from uuid import UUID

from ..files import encoded, publish, read_json
from .protocol import child_command, child_environment, receipt

_DEAD_STATES = ("Z", "X", "x")
_NS_PER_SEC = 1_000_000_000
DEFAULT_STOP_S = 2
_BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
# 仅在直接子进程未能按时退出时保留 Popen，避免丢失随后的 waitpid。
_unreaped = {}


class ProcUnobservableError(OSError):
    """无法可靠读取 /proc 进程状态（如权限不足或非 ENOENT/ESRCH 错误），不能据此判定进程已退出。"""


def _parse_proc_stat(pid: int) -> tuple[str, int, int, int] | None:
    """读取 /proc/<pid>/stat，返回 (state, pgrp, session, starttime)。

    仅当内核明确报告进程不存在（FileNotFoundError / ProcessLookupError）时返回 None；
    权限受限、其他非 ENOENT/ESRCH 的 OSError 或格式异常时抛出 ProcUnobservableError。
    """
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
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


def _pgid_live_members(pgid: int, min_start_ticks: int) -> list[tuple[int, int]]:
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
            members.append((member_pid, starttime))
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


def _authorize_worker(child, directory):
    """只有启动身份可查且已同步落盘时，调用方才能发送启动字节。"""
    try:
        identity = proc_identity(child.pid)
        boot_id = _BOOT_ID.read_text().strip()
    except OSError:
        return False
    if not boot_id or identity is None or identity[0] in _DEAD_STATES:
        return False
    publish(directory / "worker.json", encoded({
        "pid": child.pid, "pgid": child.pid, "start_ticks": identity[1], "boot_id": boot_id,
    }))
    return True


def _stop_child(child, directory, timeout):
    """停止尚未被回收的直接子进程，同会话成员使用剩余预算。"""
    deadline = time.monotonic() + timeout
    child.kill()
    try:
        code = child.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _unreaped[directory] = child
        return None, "held_unknown"
    return code, kill_recorded_worker(directory, timeout_s=max(0, deadline - time.monotonic()))


def run_isolated_case(directory: Path, request: dict, env_overrides: dict[str, str | None] | None = None):
    """启动和正式观察分别计时，退出或异常时先确认写入者停止再向引擎交付文件。"""
    scratch = directory / "work"
    scratch.mkdir(exist_ok=True, mode=0o700)
    env = child_environment(request.get("worker_env_keys", ()))
    for key, val in (env_overrides or {}).items():
        if val is None:
            env.pop(key, None)
        else:
            env[key] = val

    operation = request["operation"]
    limits = operation["slot"].get("stage_timeouts", {})
    boot_s = limits.get("boot_s", request.get("prepare_timeout_s", 60))
    stop_s = limits.get("stop_s", DEFAULT_STOP_S)
    with (directory / "stdout").open("wb") as stdout, (directory / "stderr").open("wb") as stderr:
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
                authorized = _authorize_worker(child, directory)
                if authorized:
                    try:
                        os.write(ready_w, b"1")
                    except BrokenPipeError:
                        pass
                    timed_out, deadline_ns = _wait_for_exit(
                        child, notice_r, directory, boot_s, operation["timeout_s"],
                    )
            finally:
                returncode, stopped = _stop_child(child, directory, stop_s)
        finally:
            os.close(ready_w)
            os.close(notice_r)
        if stopped != "held_unknown":
            for stream in (stdout, stderr):
                stream.flush()
                os.fsync(stream.fileno())

    if stopped == "held_unknown":
        result = receipt("interrupted", False, False, None, reason_code="worker_stop_unconfirmed")
        result.update(worker_cleanup=stopped, start_state="unknown", target_state="unknown")
        return result
    if not authorized:
        return receipt("prerequisite", False, False, None, reason_code="worker_identity_unavailable",
                       worker_cleanup=stopped)
    result = _outcome(directory, returncode, timed_out, deadline_ns)
    result["worker_cleanup"] = stopped
    return result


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


def _stop_member(pid, ticks, session_id):
    """先取得 pidfd，再重新核对成员归属和刻度，避免对复用后的数字 PID 发信号。"""
    try:
        fd = os.pidfd_open(pid)
        try:
            current = _parse_proc_stat(pid)
            if current is None:
                return
            state, group, session, start = current
            if state not in _DEAD_STATES and ticks == start and session_id in (group, session):
                signal.pidfd_send_signal(fd, signal.SIGKILL)
        finally:
            os.close(fd)
    except ProcessLookupError:
        pass


def kill_recorded_worker(directory: Path, *, timeout_s=DEFAULT_STOP_S) -> str:
    """确认工作会话内没有存活成员。启动记录失效、进程不可查或超期时保留占用。"""
    child = _unreaped.get(directory)
    if child is not None:
        if child.poll() is None:
            return "held_unknown"
        del _unreaped[directory]
    try:
        meta = read_json(directory / "worker.json")
    except FileNotFoundError:
        return "held_unknown" if (directory / "started.json").exists() else "not_needed"
    except (OSError, ValueError):
        return "held_unknown"
    if not isinstance(meta, dict):
        return "held_unknown"
    pid = meta.get("pid")
    pgid = meta.get("pgid", pid)
    expected_ticks = meta.get("start_ticks")
    if (type(pid) is not int or pid <= 0 or type(pgid) is not int or pgid != pid
            or type(expected_ticks) is not int or expected_ticks < 0):
        return "held_unknown"

    deadline = time.monotonic() + timeout_s
    try:
        if "boot_id" in meta:
            boot_id = _BOOT_ID.read_text().strip()
            if not isinstance(meta["boot_id"], str):
                return "held_unknown"
            if UUID(meta["boot_id"]) != UUID(boot_id):
                return "verified"
        while True:
            leader = proc_identity(pid)
            # 在同一个 PID 命名空间中，存活的进程组或会话会阻止其标识被另一个进程复用。
            if leader is not None and leader[1] != expected_ticks:
                return "verified"
            members = _pgid_live_members(pgid, expected_ticks)
            if not members and (leader is None or leader[0] in _DEAD_STATES):
                return "verified"
            for member, ticks in members:
                if time.monotonic() >= deadline:
                    return "held_unknown"
                _stop_member(member, ticks, pgid)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "held_unknown"
            time.sleep(min(0.01, remaining))
    except (OSError, ValueError, OverflowError):
        return "held_unknown"
