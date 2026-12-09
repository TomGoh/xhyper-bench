"""Own the process group, enforce deadlines and publish the receiver's final receipt."""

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
    try:
        (directory / "claimed").mkdir()
    except FileExistsError:
        return
    request = read_json(directory / "request.json")
    returncode, timed_out, deadline = _run_child(directory, request)
    result = _outcome(directory, returncode, timed_out, deadline)
    result["operation_id"] = request["operation"]["operation_id"]
    publish(directory / "receipt.json", encoded(result))
