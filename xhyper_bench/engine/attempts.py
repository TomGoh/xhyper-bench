"""维护尝试、操作和资源代次，使恢复后的请求仍然指向同一次执行。

prepare、hold 和 finish 复用调用方写事务。issue 单独提交发出意图，之后才能调用后端。
每次授权重试均保留新旧尝试的标识、顺序与资源记录。
"""
import json
from uuid import uuid4

from ..files import digest, encoded
from . import store


def resources_for(slot):
    """计算本格必须同时独占的资源名称。

    Args:
        slot: 含资源列表 resources 和目标标识 target_id 的冻结计划格。

    Returns:
        去重后的名称集合，包含隐式资源 target:<target_id>，因此同一目标的不同格也会互斥。
    """
    return set(slot["resources"]) | {"target:" + slot["target_id"]}


def outstanding(db, plan_id):
    """按尝试登记次序枚举需要从接收方核对的操作。

    Args:
        db: 当前控制端的 SQLite 连接。
        plan_id: 限定查询范围的计划标识。

    Yields:
        一对解码后的尝试和操作字典。查询选取 issued、held_unknown，先取完整行集再逐项交付，
        调用方在循环中提交的状态变更不会改变本轮查询范围。
    """
    rows = db.execute("""SELECT a.data AS a, o.data AS o FROM operations o
        JOIN attempts a ON a.id=o.attempt WHERE a.plan=?
        AND json_extract(o.data,'$.state') IN ('issued','held_unknown') ORDER BY a.rowid""",
                      (plan_id,)).fetchall()
    for row in rows:
        yield json.loads(row["a"]), json.loads(row["o"])


def latest(db, pid, sid):
    """读取某格尝试编号最大的尝试及对应操作，以便继续或建立重试链。

    Args:
        db: 当前计划所在账本的连接。
        pid: 计划标识。
        sid: 计划内的格标识。

    Returns:
        (attempt, operation) 两个解码字典。该格尚无尝试时为 (None, None)。
    """
    row = db.execute("""SELECT a.data AS a, o.data AS o FROM attempts a
        JOIN operations o ON o.attempt=a.id WHERE plan=? AND slot=?
        ORDER BY number DESC LIMIT 1""", (pid, sid)).fetchone()
    if row is None:
        return None, None
    return json.loads(row["a"]), json.loads(row["o"])


def prepare(db, pid, slot, previous, *, session_owner=None, session_id=None, extra_resources=()):
    """在调用方写事务中取得整组资源，同时登记尝试和待发送操作。

    先检查所有资源的有效占用，再为每项递增代次并写入 claim。若传入 session_owner，
    允许在同一次原子写事务中无缝接管同一会话持有的独占占用并同步更新会话所有者，
    避免跨格释放窗口。操作携带各资源代次和冻结格，payload_sha256 标识随后需要发送或向接收方查询的同一份内容。

    Args:
        db: 已进入写事务的 SQLite 连接。
        pid: 该格所属计划标识。
        slot: 提供资源、超时、变体、用例和区组标识的冻结计划格。
        previous: 同格上一次尝试字典。首试传 None，新尝试通过 retry_of 指向前一条。
        session_owner: 可选的同会话前序尝试 ID，允许在事务内无缝移交其未释放占用。
        session_id: 可选的持久会话 ID，移交占用时同步更新 sessions.owner。
        extra_resources: 可选的同会话额外资源集合，用于在会话期间一并独占。

    Returns:
        新建的 (attempt, operation) 字典。存在冲突时将格置为 waiting 并返回 None。
        此时不新建尝试，也不取得任何部分资源。
    """
    sid = slot["slot_id"]
    slot_resources = resources_for(slot)
    resources = sorted(slot_resources | set(extra_resources))
    for key in resources:
        row = db.execute("SELECT owner FROM claims WHERE name=? AND released=0", (key,)).fetchone()
        if row and row["owner"] != session_owner:
            store.set_slot_state(db, pid, sid, "waiting", "resource_busy")
            return None
    aid, oid = str(uuid4()), str(uuid4())
    number = previous["attempt_no"] + 1 if previous else 1
    base = {k: slot[k] for k in ("slot_id", "variant_id", "block_id", "case_id", "case_version")}
    base["instance_id"] = slot.get("instance_id", slot["case_id"])
    attempt = dict(base, plan_id=pid, attempt_id=aid, attempt_no=number,
                   retry_of=previous["attempt_id"] if previous else None,
                   authorized=True, state="preparing", completed=False,
                   actual_target_id=None, actual_artifact_sha256=None,
                   start_state="unknown", target_state="unknown", target_exit=None,
                   observation_end=None, cleanup_state="pending")
    db.execute("INSERT INTO attempts VALUES(?,?,?,?,?)", (aid, pid, sid, number, store.json_text(attempt)))
    if session_owner is not None:
        db.execute("UPDATE claims SET released=1 WHERE owner=? AND released=0", (session_owner,))
    if session_id is not None:
        db.execute("UPDATE sessions SET owner=? WHERE id=?", (aid, session_id))
    generations = {}
    for key in resources:
        db.execute("""INSERT INTO resources VALUES(?,1) ON CONFLICT(name)
                   DO UPDATE SET generation=generation+1""", (key,))
        gen = db.execute("SELECT generation FROM resources WHERE name=?", (key,)).fetchone()[0]
        db.execute("INSERT INTO claims VALUES(?,?,?,0)", (key, gen, aid))
        if key in slot_resources:
            generations[key] = gen
    payload = dict(plan_id=pid, attempt_id=aid, operation_id=oid, slot=slot,
                   timeout_s=slot["timeout_s"], resource_generations=generations)
    operation = dict(base, operation_id=oid, attempt_id=aid, plan_id=pid, state="prepared",
                     payload=payload, payload_sha256=digest(encoded(payload)))
    db.execute("INSERT INTO operations VALUES(?,?,?)", (oid, aid, store.json_text(operation)))
    store.set_slot_state(db, pid, sid, "running")
    store.append_event(db, pid, "prepared", attempt_id=aid, slot_id=sid, operation_id=oid)
    return attempt, operation


def issue(db, attempt, operation):
    """独立提交 issued 操作、observing 尝试和 issued 事件，然后才允许调用 apply。

    Args:
        db: 当前未嵌套其他事务的账本连接。
        attempt: 操作所对应的尝试字典，同时就地更新其状态。
        operation: 已登记的 prepared 操作字典，同时就地更新其状态。

    Raises:
        sqlite3.Error: 意图写入或提交失败，调用方无法据此继续交付操作。
    """
    with store.transaction(db):
        operation["state"], attempt["state"] = "issued", "observing"
        operation["issued"] = True
        operation.pop("reason", None)
        _save(db, attempt, operation)
        store.set_slot_state(db, attempt["plan_id"], attempt["slot_id"], "running")
        store.append_event(db, attempt["plan_id"], "issued", slot_id=attempt["slot_id"],
                           attempt_id=attempt["attempt_id"], operation_id=operation["operation_id"])


def save_preset_state(db, attempt, operation, preset_state):
    """在正式负载启动前持久化已应用预设的前值快照，供异常中断后的清理还原阶段读取。"""
    with store.transaction(db):
        operation["preset_state"] = preset_state
        _save(db, attempt, operation)
        store.append_event(
            db, attempt["plan_id"], "preset_applied",
            slot_id=attempt["slot_id"], attempt_id=attempt["attempt_id"],
            operation_id=operation["operation_id"],
            applied_keys=sorted((preset_state or {}).get("applied", {}).keys()),
        )


def _save(db, attempt, operation):
    """在当前事务内按主键更新已存在的尝试和操作 JSON。

    Args:
        db: 已进入写事务的账本连接。
        attempt: 含既有 attempt_id 的最新尝试字典。
        operation: 含既有 operation_id 的最新操作字典。
    """
    db.execute("UPDATE attempts SET data=? WHERE id=?", (store.json_text(attempt), attempt["attempt_id"]))
    db.execute("UPDATE operations SET data=? WHERE id=?", (store.json_text(operation), operation["operation_id"]))


def hold(db, attempt, operation, reason):
    """标记本操作的执行或清理结果待确认，并保留本尝试持有的全部资源。

    若观察端此前未报告结局，尝试记录 observer_lost。重复收到相同原因且操作已处于
    held_unknown 时直接返回，保持修订号稳定。

    Args:
        db: 调用方写事务内的连接。
        attempt: 可能已经保存部分观察事实的尝试字典。
        operation: 需要后续通过 inspect 查询的原操作字典。
        reason: 写入操作、计划格和事件的稳定原因码。
    """
    if operation.get("reason") == reason and operation["state"] == "held_unknown":
        return
    attempt.update(state="held_unknown", cleanup_state="held_unknown")
    if attempt["observation_end"] is None:
        attempt["observation_end"] = "observer_lost"
    operation.update(state="held_unknown", reason=reason)
    _save(db, attempt, operation)
    store.set_slot_state(db, attempt["plan_id"], attempt["slot_id"], "held_unknown", reason)
    store.append_event(db, attempt["plan_id"], "held_unknown", attempt_id=attempt["attempt_id"],
                       operation_id=operation["operation_id"], slot_id=attempt["slot_id"], reason=reason)


def finish(db, attempt, operation, receipt, budget, *, keep_claims=False):
    """应用通过校验的回执，与观测写入同一事务地决定资源释放和本格后续状态。

    清理为 held_unknown 或仍处于会话跨格持有期（keep_claims=True）时继续保留占用，
    其余情况下释放本尝试全部占用，按完成标记和尝试编号将格置为 completed、exhausted 或 pending。

    Args:
        db: 与回执事件和索引写入共用的写事务连接。
        attempt: 当前尝试，接收实际身份、观察结局、退出状态和原因。
        operation: 当前操作，保存规范化回执及证据散列。
        receipt: 已校验的回执，其中 evidence 已转为名称到 SHA-256 的映射。
        budget: 每格最大尝试次数，用于判断未完成的尝试能否再次执行。
        keep_claims: 为真时由调用方在会话结束时统一释放已记录尝试的资源占用。
    """
    optional_keys = ("host_boot_id", "guest_instance_id", "actual_artifact_components")
    for key in ("completed", "observation_end", "start_state", "target_state", "target_exit",
                "cleanup_state", "actual_target_id", "actual_artifact_sha256", "identity_issues",
                "reason_code", *optional_keys):
        if key in receipt or key not in optional_keys:
            attempt[key] = receipt.get(key)
    held = receipt["cleanup_state"] == "held_unknown"
    attempt["state"] = operation["state"] = "held_unknown" if held else "recorded"
    operation.pop("reason", None)
    operation["receipt"] = receipt
    _save(db, attempt, operation)
    if not held and not keep_claims:
        db.execute("UPDATE claims SET released=1 WHERE owner=? AND released=0", (attempt["attempt_id"],))
    state = ("held_unknown" if held else "completed" if attempt["completed"] else
             "exhausted" if attempt["attempt_no"] >= budget else "pending")
    store.set_slot_state(db, attempt["plan_id"], attempt["slot_id"], state, "cleanup_unknown" if held else None)


def create_session(db, pid, session_id, adapter_name, block_id, variant_id, owner_id, data, *, state="opening"):
    """在调用方写事务中登记跨格会话意图，记录完整资源并集与恢复上下文。"""
    db.execute(
        "INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?)",
        (session_id, pid, adapter_name, block_id, variant_id, owner_id, state, store.json_text(data)),
    )


def update_session(db, session_id, *, state=None, owner_id=None, data=None):
    """在调用方写事务中推进持久会话状态、所有者或序列化恢复句柄。"""
    clauses, params = [], []
    if state is not None:
        clauses.append("state=?")
        params.append(state)
    if owner_id is not None:
        clauses.append("owner=?")
        params.append(owner_id)
    if data is not None:
        clauses.append("data=?")
        params.append(store.json_text(data))
    if clauses:
        params.append(session_id)
        db.execute(f"UPDATE sessions SET {','.join(clauses)} WHERE id=?", params)


def unresolved_sessions(db, pid):
    """按登记次序读取尚未确认关闭的持久会话记录。"""
    rows = db.execute(
        """SELECT id, plan, adapter, block_id, variant_id, owner, state, data
           FROM sessions WHERE plan=? AND state<>'closed' ORDER BY rowid""",
        (pid,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "plan": r["plan"],
            "adapter": r["adapter"],
            "block_id": r["block_id"],
            "variant_id": r["variant_id"],
            "owner": r["owner"],
            "state": r["state"],
            "data": json.loads(r["data"]),
        }
        for r in rows
    ]


def has_unresolved_sessions(db, pid):
    """判断计划是否仍有未确认关闭的会话或未释放的已记录尝试会话占用。"""
    if db.execute(
        "SELECT 1 FROM sessions WHERE plan=? AND state<>'closed' LIMIT 1",
        (pid,),
    ).fetchone() is not None:
        return True
    return db.execute(
        """SELECT 1 FROM claims c JOIN attempts a ON a.id=c.owner
           WHERE c.released=0 AND a.plan=? AND json_extract(a.data,'$.state')='recorded'
           LIMIT 1""",
        (pid,),
    ).fetchone() is not None


def release_claims_if_recorded(db, owner_attempt_id):
    """仅当指定尝试已进入 recorded 终态时释放其会话保留的资源占用（绝不释放 held_unknown/未完成占用）。"""
    row = db.execute(
        "SELECT json_extract(data,'$.state') AS state FROM attempts WHERE id=?",
        (owner_attempt_id,),
    ).fetchone()
    if row is not None and row["state"] == "recorded":
        db.execute("UPDATE claims SET released=1 WHERE owner=? AND released=0", (owner_attempt_id,))


def _has_unclosed_session_events(db, pid):
    """判断事件流中是否存在尚未配对关闭的 session_opened 事件。"""
    opened = 0
    closed = 0
    for row in db.execute(
        """SELECT json_extract(data,'$.kind') AS kind FROM events
           WHERE plan=? AND json_extract(data,'$.kind') IN ('session_opened','session_closed')""",
        (pid,),
    ):
        if row["kind"] == "session_opened":
            opened += 1
        elif row["kind"] == "session_closed":
            closed += 1
    return opened > closed


def cleanup_abandoned_session_claims(db, pid, adapters=None):
    """安全检查已 recorded 尝试上的遗留占用；凡涉及未关闭会话或声明会话钩子者一律保持锁定。

    只要存在未关闭的 sessions 记录、未配对的 session_opened 事件、适配器缺失或适配器声明了
    open_session / close_session，就绝不静默释放占用，直至外部会话关闭得到明确确认。
    """
    rows = db.execute(
        """SELECT DISTINCT c.owner, json_extract(o.data,'$.payload.slot.adapter') AS adapter
           FROM claims c
           JOIN attempts a ON a.id=c.owner
           JOIN operations o ON o.attempt=a.id
           WHERE c.released=0 AND a.plan=? AND json_extract(a.data,'$.state')='recorded'""",
        (pid,),
    ).fetchall()
    if not rows:
        return
    if _has_unclosed_session_events(db, pid):
        return
    held_session_owners = {
        r["owner"]
        for r in db.execute(
            "SELECT owner FROM sessions WHERE plan=? AND state<>'closed'",
            (pid,),
        ).fetchall()
    }
    released_owners = []
    for r in rows:
        owner = r["owner"]
        if owner in held_session_owners:
            continue
        adapter = (adapters or {}).get(r["adapter"])
        if adapter is None:
            continue
        has_hooks = (
            callable(getattr(adapter, "open_session", None))
            or callable(getattr(adapter, "close_session", None))
        )
        if has_hooks:
            continue
        db.execute("UPDATE claims SET released=1 WHERE owner=? AND released=0", (owner,))
        released_owners.append(owner)
    if released_owners:
        store.append_event(db, pid, "session_abandoned", owners=released_owners)
