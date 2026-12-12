"""在独立子进程中执行本地负载回调 exercise(operation) 并发布 outcome.json。

工作进程先等待监督进程落盘 worker.json 后经就绪管道放行，再以严格摘要校验加载扩展、
将 started.json 落盘并通知监督进程开始计入观察超时。
预设准备、能力校验与恢复均在 LocalAdapter 的五阶段生命周期中统一管理。
"""

import os
import time

from ..extensions import load_extension
from ..files import encoded, publish, read_json
from ..measurements import OPERATION_FIELDS, SLOT_FIELDS
from .protocol import receipt


def execute(directory, sender, ready_fd=None):
    """在独立子进程中读取请求并执行正式负载，结果写入 outcome.json。"""
    if ready_fd is not None:
        try:
            go = os.read(ready_fd, 1)
        finally:
            os.close(ready_fd)
        if go != b"1":
            os.close(sender)
            return

    request = read_json(directory / "request.json")
    operation = request["operation"]
    expected = request.get("extension_manifest") or request.get("extension_sha256")
    module, _ = load_extension(
        request["extension"],
        expected,
        strict=bool(expected),
        include_git=False,
    )

    start = {"start_ns": time.monotonic_ns()}
    publish(directory / "started.json", encoded(start))
    try:
        os.write(sender, b"1")
    finally:
        os.close(sender)

    outcome = module.exercise(operation)
    finished_ns = time.monotonic_ns()
    if type(outcome.get("completed")) is not bool:
        raise ValueError("exercise must return a boolean completed")
    result = receipt("endpoint", True, outcome["completed"], 0)
    result.update(finished_ns=finished_ns, metrics=outcome["metrics"])
    if "reason_code" in outcome:
        result["reason_code"] = outcome["reason_code"]
    if "checks" in outcome:
        result["checks"] = outcome["checks"]
    for field in ("host_boot_id", "guest_instance_id", "actual_artifact_components",
                  "actual_target_id", "actual_artifact_sha256", "identity_issues",
                  "artifact_sha256", *OPERATION_FIELDS, *SLOT_FIELDS):
        if field in outcome:
            result[field] = outcome[field]
    publish(directory / "outcome.json", encoded(result))
