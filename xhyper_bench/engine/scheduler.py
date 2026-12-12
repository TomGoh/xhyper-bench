"""按照冻结顺序推进当前计划，协调未完成前项、区组顺序、会话复用与资源冲突。

每轮先对账未关闭会话与已发出而未确认的操作，再按计划列表遍历。遍历时暂存受阻的区组和
资源，阻止后续计划格越过相互影响的前项。若适配器提供 open_session / close_session，
则先在 SQLite 中取得连续会话区段的固定完整资源并集占用并登记持久会话，再向钩子传递
冻结格深拷贝；跨格全程不缩减资源集合，关闭失败或崩溃未确认时保持 held_unknown 与
draining 状态，确认关闭后才释放占用。
跨计划持久占用由 attempts 在账本中仲裁。
"""
import copy
from dataclasses import dataclass
import json
from uuid import uuid4

from . import attempts, evidence, store
from .operations import exchange

TERMINAL = {"completed", "exhausted"}


@dataclass
class _ActiveSession:
    """进程内活动会话记录，持有固定完整资源并集、不可变上下文副本与当前占用所有者。"""
    session_id: str
    session_key: tuple[str, str, str]
    adapter: object
    context: dict
    handle: object
    owner_attempt_id: str
    resources: frozenset[str]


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


def _supports_sessions(adapter):
    """判断适配器是否声明了可选的 open_session / close_session 会话钩子。"""
    return (
        adapter is not None
        and callable(getattr(adapter, "open_session", None))
        and callable(getattr(adapter, "close_session", None))
    )


def _serialize_session_handle(handle):
    """将外部会话句柄转换为可持久化表示，返回 (serialized_handle, serializable, has_handle)。"""
    if handle is None:
        return None, True, False
    try:
        json.dumps(handle, sort_keys=True, allow_nan=False, ensure_ascii=False)
    except (TypeError, ValueError):
        return None, False, True
    return copy.deepcopy(handle), True, True


def _session_resources(slots, idx, session_key):
    """计算从 idx 起完整连续 (adapter, block_id, variant_id) 会话区段的固定资源并集。"""
    resources = set()
    for slot in slots[idx:]:
        key = (slot["adapter"], slot["block_id"], slot["variant_id"])
        if key != session_key:
            break
        resources.update(attempts.resources_for(slot))
    return frozenset(resources)


def _close_confirmed(result):
    """判断 close_session 返回值是否明确拒绝关闭（如 closed=False 或 cleanup_state=held_unknown）。"""
    if isinstance(result, dict):
        if result.get("closed") is False:
            return False
        if result.get("cleanup_state") == "held_unknown":
            return False
    return True


def _close_session(db, pid, session: _ActiveSession):
    """安全关闭活动会话：先落盘 closing，确认外部关闭后才释放占用；失败标记 held_unknown 且不放锁。"""
    context = session.context
    event_fields = {
        "session_id": session.session_id,
        "block_id": context["block_id"],
        "variant_id": context["variant_id"],
        "adapter": context["adapter"],
        "target_id": context["target_id"],
        "owner_attempt_id": session.owner_attempt_id,
    }
    with store.transaction(db):
        attempts.update_session(db, session.session_id, state="closing")
    ok = True
    try:
        res = session.adapter.close_session(copy.deepcopy(context), session.handle)
        if not _close_confirmed(res):
            ok = False
    except Exception:
        ok = False
    with store.transaction(db):
        if ok:
            attempts.update_session(db, session.session_id, state="closed")
            store.append_event(db, pid, "session_closed", **event_fields)
            attempts.release_claims_if_recorded(db, session.owner_attempt_id)
        else:
            attempts.update_session(db, session.session_id, state="held_unknown")
            store.append_event(db, pid, "session_close_error", **event_fields)
    return ok


def _recover_sessions(db, pid, adapters):
    """在恢复阶段核实所有未关闭的持久会话；确认关闭前绝不静默释放占用。"""
    unresolved = attempts.unresolved_sessions(db, pid)
    for sess in unresolved:
        adapter = adapters.get(sess["adapter"])
        sdata = sess["data"]
        context = copy.deepcopy(sdata["context"])
        event_fields = {
            "session_id": sess["id"],
            "block_id": sess["block_id"],
            "variant_id": sess["variant_id"],
            "adapter": sess["adapter"],
            "target_id": context.get("target_id"),
            "owner_attempt_id": sess["owner"],
        }
        if adapter is not None and callable(getattr(adapter, "close_session", None)):
            with store.transaction(db):
                attempts.update_session(db, sess["id"], state="closing")
            ok = True
            try:
                res = adapter.close_session(copy.deepcopy(context), copy.deepcopy(sdata.get("handle")))
                if not _close_confirmed(res):
                    ok = False
            except Exception:
                ok = False
            with store.transaction(db):
                if ok:
                    attempts.update_session(db, sess["id"], state="closed")
                    store.append_event(db, pid, "session_closed", **event_fields)
                    attempts.release_claims_if_recorded(db, sess["owner"])
                else:
                    attempts.update_session(db, sess["id"], state="held_unknown")
                    store.append_event(db, pid, "session_close_error", **event_fields)
            continue

        # Adapter is unavailable or lacks close_session: external session was opened
        # (or entered opening) and never confirmed closed; keep held_unknown and never unlock.
        with store.transaction(db):
            if sess["state"] != "held_unknown":
                attempts.update_session(db, sess["id"], state="held_unknown")
                store.append_event(db, pid, "session_held_unknown", **event_fields)


def _run_slot(db, run_dir, pid, slot, adapter, budget, state, *, active_session_box, session_key, session_resources):
    """取得或创建本格的尝试，按需在持锁后打开会话，同步交换回执并在剩余预算内继续处理。

    已有 prepared 操作可继续交付。已记录的未完成尝试可产生新操作。资源被占用、
    探测暂不可用、回执未确认或计划格达到终态时，本轮结束。
    """
    sid = slot["slot_id"]
    supports_session = _supports_sessions(adapter)
    while state not in TERMINAL and state != "held_unknown":
        previous, operation = attempts.latest(db, pid, sid)
        if adapter is None:
            with store.transaction(db):
                store.set_slot_state(db, pid, sid, "waiting", "adapter_unavailable")
            return
        if operation is None or operation["state"] == "recorded":
            cur_session = active_session_box[0]
            session_owner = cur_session.owner_attempt_id if cur_session is not None else None
            session_id = cur_session.session_id if cur_session is not None else None
            fixed_resources = (
                cur_session.resources
                if cur_session is not None
                else (session_resources if supports_session else ())
            )
            with store.transaction(db):
                prepared = attempts.prepare(
                    db, pid, slot, previous,
                    session_owner=session_owner,
                    session_id=session_id,
                    extra_resources=fixed_resources,
                )
            if prepared is None:
                return
            previous, operation = prepared
            if cur_session is not None:
                cur_session.owner_attempt_id = previous["attempt_id"]

        if supports_session and active_session_box[0] is None:
            session_id = str(uuid4())
            owner_id = previous["attempt_id"]
            context = {
                "session_id": session_id,
                "plan_id": pid,
                "block_id": slot["block_id"],
                "variant_id": slot["variant_id"],
                "target_id": slot["target_id"],
                "adapter": slot["adapter"],
                "slot": copy.deepcopy(slot),
            }
            initial_data = {
                "context": context,
                "resources": sorted(session_resources),
                "handle": None,
                "handle_serializable": True,
                "has_handle": False,
            }
            with store.transaction(db):
                attempts.create_session(
                    db, pid, session_id, slot["adapter"], slot["block_id"], slot["variant_id"],
                    owner_id, initial_data, state="opening",
                )
            try:
                handle = adapter.open_session(copy.deepcopy(context))
            except Exception:
                with store.transaction(db):
                    attempts.update_session(db, session_id, state="held_unknown")
                    store.set_slot_state(db, pid, sid, "waiting", "session_open_error")
                return
            serialized_handle, serializable, has_handle = _serialize_session_handle(handle)
            active_data = {
                "context": context,
                "resources": sorted(session_resources),
                "handle": serialized_handle,
                "handle_serializable": serializable,
                "has_handle": has_handle,
            }
            with store.transaction(db):
                attempts.update_session(db, session_id, state="active", data=active_data)
                store.append_event(
                    db, pid, "session_opened",
                    session_id=session_id,
                    block_id=slot["block_id"], variant_id=slot["variant_id"],
                    adapter=slot["adapter"], target_id=slot["target_id"],
                    owner_attempt_id=owner_id,
                )
            active_session_box[0] = _ActiveSession(
                session_id=session_id,
                session_key=session_key,
                adapter=adapter,
                context=context,
                handle=handle,
                owner_attempt_id=owner_id,
                resources=session_resources,
            )

        exchange(
            db, run_dir, previous, operation, adapter, budget,
            keep_claims=(active_session_box[0] is not None),
        )
        state = store.slot_state(db, pid, sid)
        if state == "waiting":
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
    _recover_sessions(db, pid, adapters)
    with store.transaction(db):
        attempts.cleanup_abandoned_session_claims(db, pid, adapters=adapters)
        _record_extension_drift(db, pid, extension_drifts)
        if row["state"] == "frozen":
            store.set_plan_state(db, pid, "running")
    # A recovered send may release resources needed by an earlier waiting slot.
    for attempt, operation in attempts.outstanding(db, pid):
        adapter = adapters.get(operation["payload"]["slot"]["adapter"])
        exchange(db, run_dir, attempt, operation, adapter, budget)

    blocked_blocks, reserved_order = set(), set()
    for sess in attempts.unresolved_sessions(db, pid):
        blocked_blocks.add(sess["block_id"])
        reserved_order.update(sess["data"].get("resources", ()))

    active_session_box = [None]
    slots = plan["slots"]

    def _flush_session():
        closing = active_session_box[0]
        if closing is None:
            return
        active_session_box[0] = None
        if not _close_session(db, pid, closing):
            blocked_blocks.add(closing.context["block_id"])
            reserved_order.update(closing.resources)

    try:
        for idx, slot in enumerate(slots):
            sid, block = slot["slot_id"], slot["block_id"]
            resources = attempts.resources_for(slot)
            state = store.slot_state(db, pid, sid)
            if state in TERMINAL:
                continue
            adapter = adapters.get(slot["adapter"])
            session_key = (slot["adapter"], block, slot["variant_id"])
            if active_session_box[0] is not None and active_session_box[0].session_key != session_key:
                _flush_session()
            # An unresolved predecessor guards its block and intersecting resources.
            # This in-memory barrier never makes a partial resource claim.
            if block in blocked_blocks or reserved_order.intersection(resources):
                if state in ("pending", "waiting"):
                    with store.transaction(db):
                        store.set_slot_state(db, pid, sid, "waiting", "predecessor_unresolved")
            else:
                _run_slot(
                    db, run_dir, pid, slot, adapter, budget, state,
                    active_session_box=active_session_box,
                    session_key=session_key,
                    session_resources=_session_resources(slots, idx, session_key),
                )
            if store.slot_state(db, pid, sid) not in TERMINAL:
                blocked_blocks.add(block)
                reserved_order.update(resources)
    finally:
        _flush_session()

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
