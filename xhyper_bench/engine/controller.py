"""连接计划、调度器和状态目录，提供执行引擎的公开入口。

一次 run 或 resume 在计划独占锁内推进当前可处理的工作，释放锁后再读取一致快照。
控制端通过保存在账本中的计划字节恢复现场，适配器按调用方提供的名称映射查找。
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from ..adapters import OperationAdapter
from ..files import encoded
from . import scheduler, store


def _plan_id(value):
    """检查计划标识的规范写法，确保同一标识映射到同一个锁文件和运行目录。

    Args:
        value: 来自计划或命令行的 UUID 字符串。

    Returns:
        经 UUID 解析再格式化后与原值完全相等的小写连字符字符串。

    Raises:
        ValueError: 输入无法按 UUID 解析，或未采用规范拼写。
    """
    try:
        if str(UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise ValueError("plan_id must be a canonical UUID")


def _frozen_slots(frozen):
    """从即将登记的同一份字节中解码并校验调度必需字段。

    Args:
        frozen: 包含 schema_version、max_attempts_per_slot 和有序 slots 的 JSON 字节。

    Returns:
        解码后的非空计划格列表，各格的标识唯一，版本和超时为正整数，资源名为非空字符串。

    Raises:
        ValueError: JSON 无法解码，计划版本、尝试预算或计划格字段不满足执行条件。
        KeyError: 输入缺少顶层必需字段。
    """
    # All validation and subsequent decisions refer to the same serialized input.
    plan = json.loads(frozen)
    slots = plan["slots"]
    if (type(plan["schema_version"]) is not int or plan["schema_version"] != 1
            or type(plan["max_attempts_per_slot"]) is not int
            or plan["max_attempts_per_slot"] < 1 or not isinstance(slots, list) or not slots):
        raise ValueError("invalid frozen plan version, slot list or attempt budget")
    seen = set()
    for slot in slots:
        if (not all(isinstance(slot.get(k), str) and slot[k]
                    for k in ("slot_id", "adapter", "target_id", "case_id", "variant_id", "block_id"))
                or ("instance_id" in slot and (not isinstance(slot["instance_id"], str) or not slot["instance_id"]))
                or type(slot.get("case_version")) is not int or slot["case_version"] < 1
                or slot["slot_id"] in seen or type(slot.get("timeout_s")) is not int
                or slot["timeout_s"] <= 0 or not isinstance(slot.get("resources"), list)
                or not all(isinstance(r, str) and r for r in slot["resources"])):
            raise ValueError("invalid or duplicate frozen slot")
        seen.add(slot["slot_id"])
    return slots


class Engine:
    """在一个控制端状态目录中执行并恢复实验。

    同目录的各个实例共享 SQLite 账本和跨计划资源占用。每次推进只占用一个计划锁。
    snapshot 使用单独的读事务，可在另一控制进程仍在运行时读取已提交状态。

    Attributes:
        state_root: 状态目录的绝对 Path，包含 state.sqlite3、locks 和 runs。
    """

    def __init__(self, state_root):
        """准备持久状态目录，初始化或重新打开已有的执行账本。

        Args:
            state_root: 可写的本地目录路径。需要互相仲裁资源的计划应使用同一目录。

        Raises:
            OSError: 创建或同步状态目录失败。
            sqlite3.Error: 无法打开数据库、设置 WAL 或初始化表结构。
        """
        self.state_root = Path(state_root).absolute()
        store.initialize(self.state_root)

    def evidence_root(self, plan_id: str) -> Path:
        """计算单个计划的原始证据根路径，供调度器和导出器定位文件。

        Args:
            plan_id: 规范 UUID 格式的计划标识。

        Returns:
            state_root 下 runs/<plan_id> 的绝对 Path。调用本方法时目录可以尚未创建。

        Raises:
            ValueError: plan_id 格式无效。
        """
        return self.state_root / "runs" / _plan_id(plan_id)

    def run(self, plan: dict, adapters: Mapping[str, object], *, extension_drifts=None) -> dict:
        """登记冻结输入，并按原计划格顺序推进一次调度。

        Args:
            plan: 已展开的可序列化计划，包含 plan_id、slots 和每格尝试预算。
            adapters: 计划中适配器名称到后端对象的映射，供交付操作及查回执使用。
            extension_drifts: 可选的扩展漂移记录列表，非空时写入账本事件供审计追溯。

        Returns:
            释放计划锁后读取的账本快照。若有资源占用或未能确认回执，快照可包含待续跑的格。

        Raises:
            ValueError: 标识或冻结字段非法，同标识已登记其他内容，或持久计划内容冲突。
            RuntimeError: 同一计划已有其他控制进程持锁。
            OSError: 锁文件、计划文件或原始证据无法访问。
        """
        pid = _plan_id(plan["plan_id"])
        frozen = encoded(plan)
        slots = _frozen_slots(frozen)
        with store.controller_connection(self.state_root, pid) as db:
            store.register(db, pid, frozen, slots)
            scheduler.drive(db, self.evidence_root(pid), pid, adapters, extension_drifts=extension_drifts)
        return self.snapshot(pid)

    def resume(self, plan_id: str, adapters: Mapping[str, object], *, extension_drifts=None) -> dict:
        """从账本中的冻结计划继续调度，先在 Slot 边界核查或清理未确认的操作。

        Args:
            plan_id: 当前账本中已登记的规范 UUID。
            adapters: 适配器名称到后端对象的映射。五阶段后端在恢复时执行安全清理与预设还原。
            extension_drifts: 可选的扩展漂移记录列表，非空时写入账本事件供审计追溯。

        Returns:
            本轮调度后的快照，仍未确认的操作保留状态和资源占用。

        Raises:
            ValueError: 标识无效、未登记计划或持久计划校验失败。
            RuntimeError: 同一计划已有其他控制进程持锁。
        """
        pid = _plan_id(plan_id)
        with store.controller_connection(self.state_root, pid) as db:
            scheduler.drive(db, self.evidence_root(pid), pid, adapters, extension_drifts=extension_drifts)
        return self.snapshot(pid)

    def snapshot(self, plan_id: str) -> dict:
        """读取某计划的最新已提交状态，供命令行摘要和快照导出使用。

        Args:
            plan_id: 账本中计划的规范 UUID。

        Returns:
            同一读事务中的计划、修订号、状态、各类执行和观测记录及证据索引。

        Raises:
            ValueError: 标识格式无效、计划尚未登记或所存计划的摘要不符。
        """
        pid = _plan_id(plan_id)
        with store.connection(self.state_root) as db:
            return store.snapshot(db, pid)
