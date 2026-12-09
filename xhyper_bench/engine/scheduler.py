"""按照冻结顺序推进当前计划，协调未完成前项、区组顺序与资源冲突。

每轮先查询原来已发出而未确认的操作，再按计划列表遍历。遍历时暂存受阻的区组和
资源，阻止后续计划格越过相互影响的前项。跨计划持久占用由 attempts 在账本中仲裁。
"""
import json

from . import attempts, evidence, store
from .operations import exchange

TERMINAL = {"completed", "exhausted"}


def _run_slot(db, run_dir, pid, slot, adapter, budget, state):
    """取得或创建本格的尝试，同步交换回执，并在剩余预算内继续处理。

    已有 prepared 操作可继续交付。已记录的未完成尝试可产生新操作。资源被占用、
    回执未确认或计划格达到终态时，本轮结束。

    Args:
        db: 控制进程持锁期间使用的账本连接。
        run_dir: 当前计划的原始文件根目录。
        pid: 已登记计划标识。
        slot: 冻结的计划格，包含 slot_id、目标及资源清单。
        adapter: 该格绑定的适配器实例。缺失时记录 waiting。
        budget: 计划规定的每格最大尝试次数，交由回执入账代码判定是否耗尽。
        state: 从账本读取的本格起始状态。

    """
    sid = slot["slot_id"]
    while state not in TERMINAL and state != "held_unknown":
        previous, operation = attempts.latest(db, pid, sid)
        if adapter is None:
            with store.transaction(db):
                store.set_slot_state(db, pid, sid, "waiting", "adapter_unavailable")
            return
        if operation is None or operation["state"] == "recorded":
            with store.transaction(db):
                prepared = attempts.prepare(db, pid, slot, previous)
            if prepared is None:
                return
            previous, operation = prepared
        exchange(db, run_dir, previous, operation, adapter, budget)
        state = store.slot_state(db, pid, sid)


def drive(db, run_dir, pid, adapters):
    """从账本读取计划，先对账，再运行本轮可执行的计划格。

    调度按区组及资源依赖保序。全部格完成或用尽预算时记录 draining 和 closed。
    仅余 held_unknown 时保留 draining，下次恢复可继续核查。

    Args:
        db: 持有 pid 对应控制锁的账本连接。
        run_dir: 保存 plan.json 与该计划所有原始证据的目录。
        pid: 已登记计划标识。
        adapters: 适配器名称到实例的映射，允许某个后端暂时不可用。


    Raises:
        ValueError: 计划未登记、账本内冻结内容的摘要错误，或本地计划文件已有相异内容。
        OSError: 无法发布或读取原始文件。
    """
    row = store.read_plan(db, pid)
    evidence.publish_file(run_dir / "plan.json", row["frozen"])
    if row["state"] == "closed":
        return
    plan = json.loads(row["frozen"])
    budget = plan["max_attempts_per_slot"]
    with store.transaction(db):
        if row["state"] == "frozen":
            store.set_plan_state(db, pid, "running")
    # A recovered send may release resources needed by an earlier waiting slot.
    for attempt, operation in attempts.outstanding(db, pid):
        adapter = adapters.get(operation["payload"]["slot"]["adapter"])
        exchange(db, run_dir, attempt, operation, adapter, budget)

    blocked_blocks, reserved_order = set(), set()
    for slot in plan["slots"]:
        sid, block = slot["slot_id"], slot["block_id"]
        resources = attempts.resources_for(slot)
        state = store.slot_state(db, pid, sid)
        if state in TERMINAL:
            continue
        # An unresolved predecessor guards its block and intersecting resources.
        # This in-memory barrier never makes a partial resource claim.
        if block in blocked_blocks or reserved_order.intersection(resources):
            if state in ("pending", "waiting"):
                with store.transaction(db):
                    store.set_slot_state(db, pid, sid, "waiting", "predecessor_unresolved")
        else:
            _run_slot(db, run_dir, pid, slot, adapters.get(slot["adapter"]), budget, state)
        if store.slot_state(db, pid, sid) not in TERMINAL:
            blocked_blocks.add(block)
            reserved_order.update(resources)

    with store.transaction(db):
        states = store.slot_states(db, pid)
        if states <= TERMINAL:
            store.set_plan_state(db, pid, "draining")
            store.set_plan_state(db, pid, "closed")
        elif states <= TERMINAL | {"held_unknown"}:
            store.set_plan_state(db, pid, "draining")
