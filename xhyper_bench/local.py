"""Adapter for foreground, process-local extension hooks on a Linux controller.

Each operation runs in a fresh process and scratch directory. A detached
supervisor retains its receipt across controller restarts. Extensions that own
persistent devices or host-wide settings implement apply/inspect themselves.
"""
import os
import select
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path
from uuid import UUID

from .extensions import load_extension
from .files import digest, encoded, publish, read_json


def _command(mode, directory):
    return [sys.executable, "-m", "xhyper_bench.local", mode, str(directory)]


def _environment():
    env = os.environ.copy()
    root = str(Path(__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    return env


class LocalAdapter:
    """Run trusted probe, prepare, calibration and exercise hooks from one extension file."""
    def __init__(self, state_root, extension_path, *, prepare_timeout_s=60):
        if type(prepare_timeout_s) is not int or prepare_timeout_s <= 0:
            raise ValueError("prepare_timeout_s must be a positive integer")
        self.prepare_timeout_s = prepare_timeout_s
        self.root = Path(state_root).resolve() / "receivers"
        self.extension = Path(extension_path).resolve()
        self.sha = digest(self.extension.read_bytes())

    def probe(self, slot):
        module, _ = load_extension(self.extension, self.sha)
        return module.probe(slot)

    def _directory(self, operation):
        key = str(UUID(operation["operation_id"]))
        return self.root / key

    def inspect(self, operation):
        directory = self._directory(operation)
        if not (directory / "receipt.json").is_file():
            return None
        request = read_json(directory / "request.json")
        if request["operation"] != operation or request["extension_sha256"] != self.sha:
            raise ValueError("local receipt belongs to a different operation or extension")
        receipt = read_json(directory / "receipt.json")
        receipt["evidence"] = {name: (directory / name).read_bytes()
                               for name in ("stdout", "stderr", "receipt.json")}
        return receipt

    def apply(self, operation):
        directory = self._directory(operation)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        request = {"operation": operation, "extension": str(self.extension),
                   "extension_sha256": self.sha, "prepare_timeout_s": self.prepare_timeout_s}
        publish(directory / "request.json", encoded(request))
        receipt = self.inspect(operation)
        if receipt is None:
            # Multiple callers may contact this receiver; the supervisor claims
            # execution once before the first extension hook is invoked.
            with subprocess.Popen(_command("supervise", directory), env=_environment(),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True) as supervisor:
                supervisor.wait()
            receipt = self.inspect(operation)
        if receipt is None:
            raise RuntimeError("local operation has no confirmed receipt")
        return receipt


def _receipt(end, started, completed, exit_code, **fields):
    return dict(observation_end=end, start_state="confirmed" if started else "not_started",
                target_state="exited" if started else "not_started", target_exit=exit_code,
                cleanup_state="verified" if started else "not_needed", completed=completed,
                metrics=[], checks=[], **fields)


def _execute(directory):
    request = read_json(directory / "request.json")
    operation = request["operation"]
    slot = operation["slot"]
    module, _ = load_extension(request["extension"], request["extension_sha256"])
    # These hooks may change the child process or its private work directory.
    # Its exit restores process settings even when the deadline terminates it.
    before = module.probe(slot)
    if before["actual_target_id"] != slot["target_id"]:
        result = _receipt("prerequisite", False, False, None,
                          reason_code="target_identity_mismatch", actual_target_id=before["actual_target_id"])
    else:
        if hasattr(module, "prepare"):
            module.prepare(slot)
        after = module.probe(slot)
        facts = after["facts"]
        checks = [{"key": key, "value": value} for key, value in sorted(facts.items())]
        settings = {key: meta["value"] for role in slot["profiles"].values()
                    for key, meta in role["settings"].items()}
        mismatch = [key for key, value in settings.items()
                    if key not in facts or encoded(facts[key]) != encoded(value)]
        required = set(slot.get("capabilities", []))
        missing = sorted((required - set(after.get("capabilities", []))) | set(slot["missing_capabilities"]))
        if (mismatch or missing or after["actual_target_id"] != slot["target_id"]
                or after.get("artifact_sha256") != slot["artifact"]["sha256"]):
            result = _receipt("prerequisite", False, False, None, reason_code="preflight_mismatch")
        else:
            if hasattr(module, "calibrate"):
                # An active smoke probe runs only after the effective preset has
                # been read back. Keep its evidence outside the measured window.
                smoke = module.calibrate(slot)
                if not isinstance(smoke, list):
                    raise ValueError("calibrate must return a list of checks")
                keys = set(facts)
                for check in smoke:
                    if (not isinstance(check, dict) or not isinstance(check.get("key"), str)
                            or not check["key"] or check["key"] in keys or "value" not in check
                            or check.get("status") not in {"verified", "mismatch", "unknown"}):
                        raise ValueError("invalid or duplicate calibration check")
                    keys.add(check["key"])
                checks.extend(smoke)
            # Only a completed preflight establishes that the timed callback started.
            start = {"actual_target_id": after["actual_target_id"], "checks": checks,
                     "actual_artifact_sha256": after["artifact_sha256"],
                     "start_ns": time.monotonic_ns()}
            publish(directory / "started.json", encoded(start))
            os.write(int(sys.argv[3]), b"1")
            outcome = module.exercise(operation)
            finished_ns = time.monotonic_ns()
            if type(outcome.get("completed")) is not bool:
                raise ValueError("exercise must return a boolean completed")
            result = _receipt("endpoint", True, outcome["completed"], 0)
            result["finished_ns"] = finished_ns
            result["metrics"] = outcome["metrics"]
            if "reason_code" in outcome:
                result["reason_code"] = outcome["reason_code"]
        result.update(actual_target_id=after["actual_target_id"], checks=checks,
                      actual_artifact_sha256=after.get("artifact_sha256"))
        result["preflight"] = {"before": before, "after": after, "mismatch": mismatch, "missing": missing}
    publish(directory / "outcome.json", encoded(result))


def _supervise(directory):
    try:
        (directory / "claimed").mkdir()
    except FileExistsError:
        return
    request = read_json(directory / "request.json")
    op = request["operation"]
    scratch = directory / "work"
    scratch.mkdir(mode=0o700)
    with (directory / "stdout").open("xb") as stdout, (directory / "stderr").open("xb") as stderr:
        notice, sender = os.pipe()
        try:
            child = subprocess.Popen([*_command("execute", directory), str(sender)],
                                     cwd=scratch, env=_environment(), stdout=stdout, stderr=stderr,
                                     stdin=subprocess.DEVNULL, pass_fds=(sender,), start_new_session=True)
        finally:
            os.close(sender)
        timed_out = False
        deadline = time.monotonic() + request["prepare_timeout_s"]
        try:
            # A pidfd becomes readable on exit without reaping the group leader.
            # The pipe switches from the preparation to the observation budget.
            pidfd = os.pidfd_open(child.pid)
            try:
                readers = [notice, pidfd]
                while True:
                    ready, _, _ = select.select(readers, [], [], max(0, deadline - time.monotonic()))
                    if not ready:
                        timed_out = True
                        break
                    if notice in ready:
                        readers.remove(notice)
                        if os.read(notice, 1):
                            start = read_json(directory / "started.json")["start_ns"]
                            deadline = start / 1e9 + op["timeout_s"]
                    if pidfd in ready:
                        break
            finally:
                os.close(pidfd)
        finally:
            os.close(notice)
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            returncode = child.wait()
        for stream in (stdout, stderr):
            stream.flush()
            os.fsync(stream.fileno())
    started = directory / "started.json"
    result = None
    if returncode == 0 and not timed_out:
        result = read_json(directory / "outcome.json")
        if result.get("finished_ns", 0) / 1e9 > deadline:
            timed_out = True
    if timed_out or result is None:
        result = _receipt("deadline" if timed_out else "target_exit", started.exists(),
                          False, returncode if started.exists() else None,
                          reason_code="timeout" if timed_out else "worker_error")
        if started.exists():
            result.update(read_json(started))
        elif not timed_out:
            result["observation_end"] = "prerequisite"
    result["operation_id"] = op["operation_id"]
    publish(directory / "receipt.json", encoded(result))


if __name__ == "__main__":
    try:
        {"execute": _execute, "supervise": _supervise}[sys.argv[1]](Path(sys.argv[2]).resolve())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
