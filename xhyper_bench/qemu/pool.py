"""通过本地 qp 文件接口派发一次已冻结的操作，逐项核验调度与工作机回执。"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from uuid import UUID

from ..files import digest, encoded, mkdir_durable, publish, read_json, sync_directory

_EVIDENCE = ("events.jsonl", "stdout.txt", "console.log", "environment.json", "launch.json")


def _job_id(operation):
    return "bench-" + str(UUID(operation["operation_id"]))


def _spec(job, worker, sha, stall):
    """显式给出 qp 的所有默认字段，避免重连后接纳身份相同但命令或环境不同的作业。"""
    base = f".xhyper-bench-jobs/{job}"
    request, output = f"{base}/request.json", f"{base}/worker"
    # The remote workspace survives reconstruction of a pool dispatch directory.
    # Only the first owner may create the claim, including after a lost acknowledgement.
    run = (f"umask 077 && mkdir {base}/claim && "
           f"printf '%s\\n' '{sha}  {request}' | sha256sum -c - && "
           f"exec python3 -m xhyper_bench.qemu.dispatch {request} {output}")
    return dict(id=job, submitter="xhyper-bench", hosts=[worker], alone=True, max_attempts=1,
                run=run, inputs=[{"path": request}], outputs=[{"path": output}],
                mem_mib=2048, stall=stall, fatal="ROOTVM_FATAL|XHYPER_HOST_BOOT_ERROR",
                cgroup=True, priority=0, exclusive_ports=[], host_lock="", wait_port="", setup="",
                prep=[], watch=[], env={}, verdict={"type": "rc"}, slot_marker=None, mem_key="", note="")


def _regular(path):
    """只允许调度目录内已经回传的普通文件，拒绝重定向到其他作业的路径。"""
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError("unexpected pool file")
    return path


def _copy(source, target, expected):
    """流式接管只读文件。同操作恢复时允许重复取得相同文件。"""
    with _regular(source).open("rb") as data, tempfile.NamedTemporaryFile(dir=target.parent) as tmp:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: data.read(65536), b""):
            checksum.update(chunk)
            tmp.write(chunk)
        if checksum.hexdigest() != expected:
            raise ValueError("pool evidence digest mismatch")
        tmp.flush()
        os.fsync(tmp.fileno())
        try:
            os.link(tmp.name, target)
        except FileExistsError:
            # Compare by streaming. An earlier receipt is immutable.
            with _regular(target).open("rb") as previous:
                tmp.seek(0)
                while True:
                    part = tmp.read(65536)
                    if previous.read(65536) != part:
                        raise ValueError("conflicting pool output")
                    if not part:
                        break
    sync_directory(target.parent)


class PoolRunner:
    """一个工作机对应一个稳定目标，单个操作仅允许池的第一次派发启动模拟器。"""

    def __init__(self, config):
        root = Path(config.get("workspace", ""))
        if not root.is_absolute():
            raise ValueError("pool requires an absolute workspace")
        self.workspace = root.resolve()
        self.state = Path(config.get("pool_state", self.workspace / ".qemu-pool-wsl"))
        if not self.state.is_absolute():
            raise ValueError("pool_state must be absolute")
        self.state = self.state.resolve()
        self.qp = self.workspace / "tools/qemu-pool/qp"
        self.identity = digest(encoded([str(self.workspace), str(self.state)]))

    def _command(self, *args, timeout=5):
        env = dict(os.environ, QP_WS=str(self.workspace), QP_STATE=str(self.state),
                   QP_CONFIG=str(self.qp.with_name("config.json")), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([str(self.qp), *args], cwd=self.workspace, env=env, text=True,
                              capture_output=True, check=True, timeout=timeout).stdout.strip()

    def available(self, slot):
        """按最新状态确认独占容量。此处只读，不发作业也不启动调度服务。"""
        try:
            target = slot["target_id"]
            config = read_json(self.qp.with_name("config.json"))
            if not any(h["name"] == target and h.get("cgroup") for h in config["hosts"]):
                return False
            screen = json.loads(self._command("status", "--json"))
            sampled = datetime.strptime(screen["at"], "%Y-%m-%dT%H:%M:%S%z")
            age = (datetime.now(timezone.utc) - sampled).total_seconds()
            host = screen["hosts"][target]
            return bool(0 <= age <= 60 and host["ok"] is True and host["health"] == "ok"
                        and host["quarantined"] is False and host["granted"] and not host["used"]
                        and not host["drain"] and host["qemu"] == 0 and 0 <= host["last_ok_age"] <= 60)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            return False

    def _query(self, intent, timeout=5):
        record = json.loads(self._command("result", intent["job_id"], "--json", timeout=timeout))
        spec, state = record["spec"], record["state"]
        if spec is None and state["state"] == "spooled":
            return state
        if not isinstance(spec, dict):
            raise ValueError("missing pool receipt")
        spec.pop("submitted_at", None)
        if digest(encoded(spec)) != intent["spec_sha256"]:
            raise ValueError("pool job mismatch")
        return state

    def _wait(self, intent, slot):
        timings = slot.get("stage_timeouts", {})
        deadline = time.monotonic() + timings.get("queue_s", 300)
        dispatched = False
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("pool deadline")
            state = self._query(intent, min(5, left))
            if state["state"] == "done":
                return state
            if state.get("attempts") and not dispatched:
                dispatched = True
                deadline = (time.monotonic() + timings.get("boot_s", 300) + slot["timeout_s"]
                            + timings.get("stop_s", 5) + timings.get("collect_s", 120))
            time.sleep(max(0, min(1, deadline - time.monotonic())))

    def _receipt(self, intent, operation, state, directory):
        attempts = state["attempts"]
        worker = operation["slot"]["target_id"]
        if (state["state"] != "done" or state["outcome"] not in ("PASS", "FAIL", "CANCELLED")
                or len(attempts) != 1):
            raise ValueError("unconfirmed pool completion")
        attempt = attempts[0]
        job = intent["job_id"]
        local = self.state / "jobs" / job / f"a1-{worker}"
        if (attempt["state"] != "finished" or attempt["outcome"] != state["outcome"]
                or type(attempt["n"]) is not int or attempt["n"] != 1
                or attempt["host"] != worker or Path(attempt["local"]) != local):
            raise ValueError("pool dispatch identity mismatch")
        source = local / ".xhyper-bench-jobs" / job / "worker"
        result = read_json(_regular(source / "result.json"))
        if (result["job_id"] != job or type(result["dispatch_no"]) is not int or result["dispatch_no"] != 1
                or result["actual_target_id"] != worker or result["operation_id"] != operation["operation_id"]
                or result["payload_sha256"] != operation["payload_sha256"]
                or result["actual_artifact_sha256"] != operation["slot"]["artifact"]["sha256"]
                or result["actual_artifact_components"] != operation["slot"]["artifact"]["components"]):
            raise ValueError("pool result identity mismatch")
        if directory is None:
            return result
        for name in _EVIDENCE:
            _copy(source / name, directory / name, result["evidence_sha256"][name])
        publish(directory / "result.json", encoded(result))
        return read_json(directory / "result.json")

    def run(self, request, directory, checkpoint):
        """先同步操作身份和调度意图，再提交作业。恢复期间不再提交。"""
        job, slot = _job_id(request), request["slot"]
        worker = request["worker_id"]
        if (not re.fullmatch(r"worker-[0-9a-f]{24}", worker)
                or worker != slot["target_id"] or request["runner"] != "pool"
                or not Path(request["bundle"]).is_absolute() or not Path(request["executable"]).is_absolute()):
            raise ValueError("invalid pool request")
        root = self.workspace / ".xhyper-bench-jobs" / job
        mkdir_durable(root)
        payload = encoded(request)
        publish(root / "request.json", payload)
        timings = slot.get("stage_timeouts", {})
        spec = _spec(job, worker, digest(payload), timings.get("boot_s", 300) + slot["timeout_s"]
                     + timings.get("stop_s", 5))
        publish(root / "job.json", encoded(spec))
        intent = dict(job_id=job, pool_id=self.identity, worker_id=worker, spec_sha256=digest(encoded(spec)),
                      payload_sha256=request["payload_sha256"])
        checkpoint({"pool": intent.copy()})
        if self._command("submit", str(root / "job.json")) != job:
            raise ValueError("unconfirmed pool submission")
        state = self._wait(intent, slot)
        result = self._receipt(intent, request, state, directory)
        rc = state["attempts"][0]["rc"]
        if result["completed"] and (state["outcome"] != "PASS" or type(rc) is not int or rc != 0):
            raise ValueError("pool did not confirm measurement")
        return result

    def cleanup(self, operation, state, directory):
        """只在核实原操作的归属和停止证明后放锁。取消请求本身不构成停止证明。"""
        if not state or "pool" not in state:
            return "not_needed"
        try:
            intent = state["pool"]
            if (intent["job_id"] != _job_id(operation) or intent["pool_id"] != self.identity
                    or intent["worker_id"] != operation["slot"]["target_id"]
                    or intent["payload_sha256"] != operation["payload_sha256"]):
                return "held_unknown"
            status = self._query(intent)
            if status["state"] == "spooled":
                return "held_unknown"
            if status["state"] != "done":
                if status["state"] in ("queued", "running") and not status["cancel"]:
                    self._command("cancel", intent["job_id"])
                return "held_unknown"
            if status["attempts"] == [] and status["outcome"] == "CANCELLED":
                return "verified"
            dest = None if (directory / "result.json").exists() else directory
            result = self._receipt(intent, operation, status, dest)
            if result["cleanup_state"] == "verified":
                return "verified"
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            pass
        return "held_unknown"
