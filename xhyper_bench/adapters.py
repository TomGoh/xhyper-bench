"""定义调度器与实验后端之间的操作协议，并组装只读探测结果。

调度器先记录发送意图，再将同一个 operation_id 交给后端。观测目标配置的 probe 是可选能力，和查询既有操作回执的 inspect 有不同的输入与调用时机。
"""

from collections.abc import Mapping
from typing import Protocol


class OperationAdapter(Protocol):
    """用结构化类型声明后端必须提供的两个操作。

    两个方法接收同一份带操作标识、计划格、资源代次与载荷摘要的请求。接收端负责按操作标识识别调用，并使控制端在失联后仍能查询既有结果。后端可直接实现这两个方法。
    """

    def apply(self, operation: dict) -> dict | None:
        """执行已经登记的操作，或取回该操作在接收端保存的回执。

        Args:
            operation: 包含 operation_id、slot、timeout_s 和资源代次等字段的请求。

        Returns:
            可确认的回执字典，原始文件通过 evidence 映射返回；结果暂不可确认时可以返回 None。
        """
        ...

    def inspect(self, operation: dict) -> dict | None:
        """查询原操作的执行事实，供控制端恢复尚未确认的尝试。查询具有只读语义。

        Args:
            operation: 初次发出时相同的操作标识和载荷。

        Returns:
            接收端已有的回执，或在仍缺乏证据时返回 None。
        """
        ...


def inspect_targets(plan: dict, adapters: Mapping[str, OperationAdapter]) -> dict:
    """按冻结顺序探测每个计划格，将预期身份和后端的实际观察并列返回。

    Args:
        plan: 包含 plan_id 及有序 slots 的冻结计划。
        adapters: 按适配器名索引的后端，存在 probe 方法时调用 probe(slot)。

    Returns:
        含 plan_id 和 slots 的字典。每项含 slot_id、预期目标和产物摘要；缺少探测方法时 observed 为 None。

    Raises:
        KeyError: 计划缺少必需字段或引用了未注册的后端。
    """
    slots = []
    for slot in plan["slots"]:
        adapter = adapters[slot["adapter"]]
        observed = adapter.probe(slot) if hasattr(adapter, "probe") else None
        slots.append({"slot_id": slot["slot_id"], "expected_target_id": slot["target_id"],
                      "expected_artifact_sha256": slot["artifact"]["sha256"], "observed": observed})
    return {"plan_id": plan["plan_id"], "slots": slots}
