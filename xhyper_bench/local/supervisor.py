"""持有 Linux 工作进程组，区分准备时限和观察时限并发布不可覆盖的最终回执。

监督进程通过 pidfd 观察组长退出，通过管道得知 started.json 已经发布。结束时清理该进程组，按工作进程的产物还原端点或超时事实。
"""

import os
import select
import signal
import subprocess
import time

from ..files import encoded, publish, read_json
from .protocol import child_command, child_environment, receipt


def _wait_for_exit(child, notice, directory, prepare_timeout, observation_timeout):
    # A pidfd signals exit without reaping the group leader. The start notification
    # switches the deadline from preparation to the measured observation.
    """等待 pidfd、启动通知或截止时刻。读到启动字节后，从 started.json 的单调时间起点重新计算观察截止时刻。

    Args:
        child: 由监督进程创建、尚未回收的 Popen 对象。
        notice: 启动通知管道读端；本函数关闭自己打开的 pidfd。
        directory: 含 started.json 的操作目录。
        prepare_timeout: 从本次等待开始计算的准备预算，单位为秒。
        observation_timeout: 正式观察预算，单位为秒。

    Returns:
        (timed_out, deadline)，deadline 是单调时钟上的绝对秒数。

    Raises:
        OSError: pidfd、select 或管道读取失败。
    """
    deadline = time.monotonic() + prepare_timeout
    pidfd = os.pidfd_open(child.pid)
    try:
        readers = [notice, pidfd]
        while True:
            ready, _, _ = select.select(readers, [], [], max(0, deadline - time.monotonic()))
            if not ready:
                return True, deadline
            if notice in ready:
                readers.remove(notice)
                if os.read(notice, 1):
                    start = read_json(directory / "started.json")["start_ns"]
                    deadline = start / 1e9 + observation_timeout
            if pidfd in ready:
                return False, deadline
    finally:
        os.close(pidfd)


def _run_child(directory, request):
    """创建私有工作目录和独占输出文件，在新会话中启动工作进程；结束等待后向进程组发送 SIGKILL 并回收组长。

    Args:
        directory: 该操作的接收目录，work、stdout 和 stderr 在其中创建。
        request: 包含 prepare_timeout_s 及 operation.timeout_s 的已发布请求。

    Returns:
        工作进程退出码、是否超时、最终截止时刻三元组。正常返回前同步标准输出和错误输出。

    Raises:
        OSError: 创建目录、文件、管道或子进程失败，或同步、信号操作失败。
    """
    scratch = directory / "work"
    scratch.mkdir(mode=0o700)
    with (directory / "stdout").open("xb") as stdout, (directory / "stderr").open("xb") as stderr:
        notice, sender = os.pipe()
        try:
            try:
                child = subprocess.Popen([*child_command("execute", directory), str(sender)],
                                         cwd=scratch, env=child_environment(), stdout=stdout, stderr=stderr,
                                         stdin=subprocess.DEVNULL, pass_fds=(sender,), start_new_session=True)
            finally:
                os.close(sender)
            try:
                timed_out, deadline = _wait_for_exit(child, notice, directory, request["prepare_timeout_s"],
                                                     request["operation"]["timeout_s"])
            finally:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                returncode = child.wait()
        finally:
            os.close(notice)
        for stream in (stdout, stderr):
            stream.flush()
            os.fsync(stream.fileno())
    return returncode, timed_out, deadline


def _outcome(directory, returncode, timed_out, deadline):
    """结合退出码、起始标记、终点文件和截止时刻还原本次操作结果。

    Args:
        directory: 工作进程写入 started.json 和 outcome.json 的操作目录。
        returncode: 回收组长得到的退出码。
        timed_out: 监督进程等待期间是否到达截止时间。
        deadline: 单调时钟的绝对截止秒数，用于核对工作进程报告的 finished_ns。

    Returns:
        准时完成时取工作进程结果；否则生成含 timeout 或 worker_error 的回执，已启动时附回起始证据。
    """
    if returncode == 0 and not timed_out:
        result = read_json(directory / "outcome.json")
        if result.get("finished_ns", 0) / 1e9 <= deadline:
            return result
        timed_out = True
    started = directory / "started.json"
    did_start = started.exists()
    result = receipt("deadline" if timed_out else "target_exit", did_start, False,
                     returncode if did_start else None, reason_code="timeout" if timed_out else "worker_error")
    if did_start:
        result.update(read_json(started))
    elif not timed_out:
        result["observation_end"] = "prerequisite"
    return result


def supervise(directory):
    """通过原子创建 claimed 目录认领请求，运行工作进程，写入带 operation_id 的 receipt.json。已有认领者时直接返回。

    Args:
        directory: 已含 request.json 的操作目录。

    Raises:
        OSError: 认领、运行或持久化回执失败。
        ValueError: 持久化数据无效或同名回执内容冲突。
    """
    try:
        (directory / "claimed").mkdir()
    except FileExistsError:
        return
    request = read_json(directory / "request.json")
    returncode, timed_out, deadline = _run_child(directory, request)
    result = _outcome(directory, returncode, timed_out, deadline)
    result["operation_id"] = request["operation"]["operation_id"]
    publish(directory / "receipt.json", encoded(result))
