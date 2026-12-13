"""按照冻结顺序推进当前计划，协调未完成前项、区组顺序、会话复用与资源冲突。

每轮先对账未关闭会话与已发出而未确认的操作，再按计划列表遍历。遍历时暂存受阻的区组和
资源，阻止后续计划格越过相互影响的前项。若适配器提供 open_session / close_session，
则先在 SQLite 中取得连续会话区段的固定完整资源并集占用并登记持久会话，再向钩子传递
冻结格深拷贝；跨格全程不缩减资源集合，关闭失败或崩溃未确认时保持 held_unknown 与
draining 状态，确认关闭后才释放占用。
跨计划持久占用由 attempts 在账本中仲裁。
"""
from copy import deepcopy
import json
from uuid import uuid4

from ..adapters import call_with_timeout, stage_timeouts
from . import attempts, evidence, sessions, store
from .operations import exchange

TERMINAL = {"completed", "exhausted"}


def _record_extension_drift(db, pid, extension_drifts):
    """仅当计划未关闭且漂移内容相对上一次漂移事件发生变化时追加 extension_drift 事件。"""
    if not extension_drifts:
        return
    last_row = db.execute(
        "SELECT data FROM events WHERE plan=? AND json_extract(data,'$.kind')='extension_drift' ORDER BY seq DESC LIMIT 1",
        (pid,),
    ).fetchone()
    last_drifts = json.loads(last_row[0]).get("drifts") if last_row else None
    if last_drifts != extension_drifts:
        store.append_event(db, pid, "extension_drift", drifts=extension_drifts)


class _Schedule:
    """管理这一轮的保序约束和活动会话。跨轮互斥由账本负责。"""

    def __init__(self, db, run_dir, pid, plan):
        self.db = db
        self.run_dir = run_dir
        self.pid = pid
        self.slots = plan["slots"]
        self.budget = plan["max_attempts_per_slot"]
        self.active = None
        self.blocked_blocks = set()
        self.reserved = set()
        for row in attempts.unresolved_sessions(db, pid):
            self.blocked_blocks.add(row["block_id"])
            self.reserved.update(row["data"]["resources"])

    def flush(self):
        closing, self.active = self.active, None
        if closing and not closing.close(self.db):
            self.blocked_blocks.add(closing.context["block_id"])
            self.reserved.update(closing.resources)

    def visit(self, idx, adapter):
        slot = self.slots[idx]
        if self.active and sessions.key(self.active.context) != sessions.key(slot):
            self.flush()
        sid, block = slot["slot_id"], slot["block_id"]
        state = store.slot_state(self.db, self.pid, sid)
        if state in TERMINAL:
            return
        resources = attempts.resources_for(slot)
        if sessions.supported(adapter):
            resources = self.active.resources if self.active else sessions.resources(self.slots, idx)
        if block in self.blocked_blocks or self.reserved.intersection(resources):
            if state in ("pending", "waiting"):
                self.wait(sid, "predecessor_unresolved")
        elif state != "held_unknown":
            self.run_slot(slot, adapter, resources)
        if store.slot_state(self.db, self.pid, sid) not in TERMINAL:
            self.blocked_blocks.add(block)
            self.reserved.update(resources)

    def wait(self, sid, reason):
        with store.transaction(self.db):
            store.set_slot_state(self.db, self.pid, sid, "waiting", reason)

    def capacity(self, slot, adapter):
        """首次只读排队发生在领取资源前，避免让无容量的计划阻塞其他计划。"""
        if slot.get("executor_sha256") != getattr(adapter, "executor_sha256", None):
            self.wait(slot["slot_id"], "executor_mismatch")
            return False
        if self.active:
            return True
        wait = getattr(adapter, "wait_for_capacity", None)
        if callable(wait):
            try:
                timeout = stage_timeouts(adapter, slot).get("queue_s")
                available = call_with_timeout(timeout, wait, deepcopy(slot))
            except Exception:
                available = False
            if available is not True:
                self.wait(slot["slot_id"], "capacity_unavailable")
                return False
        return True

    def acquire(self, slot, adapter, resources, owner):
        """打开会话前核实已有 prepared 操作的资源覆盖。"""
        if not self.active and sessions.supported(adapter):
            held = {r[0] for r in self.db.execute(
                "SELECT name FROM claims WHERE owner=? AND released=0", (owner,))}
            if not resources <= held:
                self.wait(slot["slot_id"], "session_resources_missing")
                return False
            context = {k: slot[k] for k in ("block_id", "variant_id", "target_id", "adapter")}
            context.update(session_id=str(uuid4()), plan_id=self.pid, slot=deepcopy(slot),
                           resources=sorted(resources))
            session = sessions.Session(context, adapter, owner, resources)
            if not session.open(self.db):
                return False
            self.active = session
        return True

    def run_slot(self, slot, adapter, resources):
        sid = slot["slot_id"]
        if adapter is None:
            self.wait(sid, "adapter_unavailable")
            return
        while self.capacity(slot, adapter):
            previous, operation = attempts.latest(self.db, self.pid, sid)
            if operation is None or operation["state"] == "recorded":
                with store.transaction(self.db):
                    prepared = attempts.prepare(
                        self.db, self.pid, slot, previous,
                        session_owner=self.active.owner if self.active else None,
                        session_id=self.active.id if self.active else None,
                        extra_resources=resources,
                    )
                if prepared is None:
                    return
                previous, operation = prepared
                if self.active:
                    self.active.owner = previous["attempt_id"]
            if not self.acquire(slot, adapter, resources, previous["attempt_id"]):
                return
            exchange(self.db, self.run_dir, previous, operation, adapter, self.budget)
            if store.slot_state(self.db, self.pid, sid) != "pending":
                return


def drive(db, run_dir, pid, adapters, *, extension_drifts=None):
    """从账本读取计划，先对账，再运行本轮可执行的计划格。

    调度按区组及资源依赖保序。全部格完成或用尽预算且无未关闭会话时记录 draining 和 closed。
    仅余 held_unknown 或未关闭会话时保留 draining，若有恢复后的待执行格则切回 running。
    """
    row = store.read_plan(db, pid)
    evidence.publish_file(run_dir / "plan.json", row["frozen"])
    if row["state"] == "closed":
        return
    plan = json.loads(row["frozen"])
    budget = plan["max_attempts_per_slot"]
    sessions.recover(db, pid, adapters)
    with store.transaction(db):
        attempts.cleanup_abandoned_session_claims(db, pid, adapters=adapters)
        _record_extension_drift(db, pid, extension_drifts)
        if row["state"] == "frozen":
            store.set_plan_state(db, pid, "running")
    # A recovered send may release resources needed by an earlier waiting slot.
    for attempt, operation in attempts.outstanding(db, pid):
        adapter = adapters.get(operation["payload"]["slot"]["adapter"])
        exchange(db, run_dir, attempt, operation, adapter, budget)

    schedule = _Schedule(db, run_dir, pid, plan)
    try:
        for idx, slot in enumerate(schedule.slots):
            schedule.visit(idx, adapters.get(slot["adapter"]))
    finally:
        schedule.flush()

    with store.transaction(db):
        states = store.slot_states(db, pid)
        has_held_sessions = attempts.has_unresolved_sessions(db, pid)
        if states <= TERMINAL and not has_held_sessions:
            store.set_plan_state(db, pid, "draining")
            store.set_plan_state(db, pid, "closed")
        elif states <= TERMINAL | {"held_unknown"}:
            store.set_plan_state(db, pid, "draining")
        else:
            store.set_plan_state(db, pid, "running")
