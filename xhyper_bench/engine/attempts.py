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


def prepare(db, pid, slot, previous):
    """在调用方写事务中取得整组资源，同时登记尝试和待发送操作。

    先检查所有资源的有效占用，再为每项递增代次并写入 claim。操作携带各资源代次和
    冻结格，payload_sha256 标识随后需要发送或向接收方查询的同一份内容。

    Args:
        db: 已进入写事务的 SQLite 连接。
        pid: 该格所属计划标识。
        slot: 提供资源、超时、变体、用例和区组标识的冻结计划格。
        previous: 同格上一次尝试字典。首试传 None，新尝试通过 retry_of 指向前一条。

    Returns:
        新建的 (attempt, operation) 字典。存在冲突时将格置为 waiting 并返回 None。
        此时不新建尝试，也不取得任何部分资源。
    """
    sid = slot["slot_id"]
    resources = sorted(resources_for(slot))
    for key in resources:
        if db.execute("SELECT 1 FROM claims WHERE name=? AND released=0", (key,)).fetchone():
            store.set_slot_state(db, pid, sid, "waiting", "resource_busy")
            return None
    aid, oid = str(uuid4()), str(uuid4())
    number = previous["attempt_no"] + 1 if previous else 1
    base = {k: slot[k] for k in ("slot_id", "variant_id", "block_id", "case_id", "case_version")}
    attempt = dict(base, plan_id=pid, attempt_id=aid, attempt_no=number,
                   retry_of=previous["attempt_id"] if previous else None,
                   authorized=True, state="preparing", completed=False,
                   actual_target_id=None, actual_artifact_sha256=None,
                   start_state="unknown", target_state="unknown", target_exit=None,
                   observation_end=None, cleanup_state="pending")
    db.execute("INSERT INTO attempts VALUES(?,?,?,?,?)", (aid, pid, sid, number, store.json_text(attempt)))
    generations = {}
    for key in resources:
        db.execute("""INSERT INTO resources VALUES(?,1) ON CONFLICT(name)
                   DO UPDATE SET generation=generation+1""", (key,))
        generations[key] = db.execute("SELECT generation FROM resources WHERE name=?", (key,)).fetchone()[0]
        db.execute("INSERT INTO claims VALUES(?,?,?,0)", (key, generations[key], aid))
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
        _save(db, attempt, operation)
        store.append_event(db, attempt["plan_id"], "issued", slot_id=attempt["slot_id"],
                           attempt_id=attempt["attempt_id"], operation_id=operation["operation_id"])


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


def finish(db, attempt, operation, receipt, budget):
    """应用通过校验的回执，与观测写入同一事务地决定资源释放和本格后续状态。

    清理为 held_unknown 时继续保留占用，即使 completed 已为真。其余情况下释放本尝试
    全部占用，按完成标记和尝试编号将格置为 completed、exhausted 或 pending。

    Args:
        db: 与回执事件和索引写入共用的写事务连接。
        attempt: 当前尝试，接收实际身份、观察结局、退出状态和原因。
        operation: 当前操作，保存规范化回执及证据散列。
        receipt: 已校验的回执，其中 evidence 已转为名称到 SHA-256 的映射。
        budget: 每格最大尝试次数，用于判断未完成的尝试能否再次执行。
    """
    for key in ("completed", "observation_end", "start_state", "target_state", "target_exit",
                "cleanup_state", "actual_target_id", "actual_artifact_sha256", "identity_issues", "reason_code"):
        attempt[key] = receipt.get(key)
    held = receipt["cleanup_state"] == "held_unknown"
    attempt["state"] = operation["state"] = "held_unknown" if held else "recorded"
    operation.pop("reason", None)
    operation["receipt"] = receipt
    _save(db, attempt, operation)
    if not held:
        db.execute("UPDATE claims SET released=1 WHERE owner=? AND released=0", (attempt["attempt_id"],))
    state = ("held_unknown" if held else "completed" if attempt["completed"] else
             "exhausted" if attempt["attempt_no"] >= budget else "pending")
    store.set_slot_state(db, attempt["plan_id"], attempt["slot_id"], state, "cleanup_unknown" if held else None)
