"""在工作进程内按顺序探测目标、应用预设、执行校准短测和正式测量。

started.json 发布后通过管道通知监督进程切换时限。回调完成后发布 outcome.json；最终 receipt.json 由监督进程结合退出和超时事实生成。
"""

import os
import time

from ..extensions import load_extension
from ..files import encoded, publish, read_json
from .protocol import receipt


def _prepare(module, slot, before):
    """运行可选的 prepare，然后重读事实、能力和产物身份，与计划格的期望值核对。

    Args:
        module: 已校验的插件模块，至少提供 probe。
        slot: 含各角色设置、目标标识、产物摘要及缺失能力的计划格。
        before: 首次只读探测结果，保留在本次 preflight 证据内。

    Returns:
        (ready, context)。context 给出实际身份、逐项检查和准备前后数据，以及不匹配字段和缺失能力列表。
    """
    if hasattr(module, "prepare"):
        module.prepare(slot)
    after = module.probe(slot)
    facts = after["facts"]
    settings = {key: meta["value"] for role in slot["profiles"].values()
                for key, meta in role["settings"].items()}
    mismatch = [key for key, value in settings.items()
                if key not in facts or encoded(facts[key]) != encoded(value)]
    required = set(slot.get("capabilities", []))
    missing = sorted((required - set(after.get("capabilities", []))) | set(slot["missing_capabilities"]))
    identity_matches = (after["actual_target_id"] == slot["target_id"]
                        and after.get("artifact_sha256") == slot["artifact"]["sha256"])
    context = {
        "actual_target_id": after["actual_target_id"],
        "actual_artifact_sha256": after.get("artifact_sha256"),
        "checks": [{"key": key, "value": value} for key, value in sorted(facts.items())],
        "preflight": {"before": before, "after": after, "mismatch": mismatch, "missing": missing},
    }
    return identity_matches and not (mismatch or missing), context


def _calibrate(module, slot, checks):
    """调用可选的主动短测，检查结果格式和键的唯一性，再将短测证据追加到 checks。

    Args:
        module: 可选择定义 calibrate(slot) 的插件。
        slot: 已完成配置读回的计划格。
        checks: 本次可变的条件证据列表，原有键与校准键必须互异。

    Raises:
        ValueError: 校准结果不是列表，或行缺少合法键、值、状态，或出现重复键。
    """
    if not hasattr(module, "calibrate"):
        return
    smoke = module.calibrate(slot)
    if not isinstance(smoke, list):
        raise ValueError("calibrate must return a list of checks")
    keys = {check["key"] for check in checks}
    for check in smoke:
        if (not isinstance(check, dict) or not isinstance(check.get("key"), str)
                or not check["key"] or check["key"] in keys or "value" not in check
                or check.get("status") not in {"verified", "mismatch", "unknown"}):
            raise ValueError("invalid or duplicate calibration check")
        keys.add(check["key"])
    checks.extend(smoke)


def _measure(module, operation, context, directory, sender):
    """持久化开始时间和身份，通知监督进程后执行 exercise，再记录回调返回的单调时钟终点。

    Args:
        module: 提供 exercise(operation) 的扩展模块。
        operation: 待执行的完整操作请求。
        context: 预检和校准记录，其中的实际身份及 checks 会进入启动标记。
        directory: started.json 的写入目录。
        sender: 通知监督进程切换计时预算的管道写端。

    Returns:
        端点回执，含用例返回的完成标记、指标、可选原因和 finished_ns。

    Raises:
        ValueError: 用例返回的 completed 不是布尔值。
        KeyError: 用例返回值缺少 metrics 等必需字段。
    """
    start = {key: context[key] for key in ("actual_target_id", "actual_artifact_sha256", "checks")}
    start["start_ns"] = time.monotonic_ns()
    publish(directory / "started.json", encoded(start))
    os.write(sender, b"1")
    outcome = module.exercise(operation)
    finished_ns = time.monotonic_ns()
    if type(outcome.get("completed")) is not bool:
        raise ValueError("exercise must return a boolean completed")
    result = receipt("endpoint", True, outcome["completed"], 0)
    result.update(finished_ns=finished_ns, metrics=outcome["metrics"])
    if "reason_code" in outcome:
        result["reason_code"] = outcome["reason_code"]
    return result


def execute(directory, sender):
    """在独立子进程中读取请求并执行各阶段。首次目标身份不匹配会记录先决条件失败；校验与回调抛出的异常交由监督进程从退出状态处理。

    Args:
        directory: 本操作的接收目录，函数从中读取 request.json 并发布 outcome.json。
        sender: 由父进程继承的启动通知写端描述符。

    Raises:
        ValueError: 插件摘要或返回格式无效，或结果文件内容冲突。
        OSError: 本次操作所需的文件或管道无法访问。
    """
    request = read_json(directory / "request.json")
    operation = request["operation"]
    slot = operation["slot"]
    module, _ = load_extension(request["extension"], request["extension_sha256"])

    before = module.probe(slot)
    if before["actual_target_id"] != slot["target_id"]:
        result = receipt("prerequisite", False, False, None, reason_code="target_identity_mismatch",
                         actual_target_id=before["actual_target_id"])
    else:
        ready, context = _prepare(module, slot, before)
        if ready:
            _calibrate(module, slot, context["checks"])
            result = _measure(module, operation, context, directory, sender)
        else:
            result = receipt("prerequisite", False, False, None, reason_code="preflight_mismatch")
        result.update(context)
    publish(directory / "outcome.json", encoded(result))
