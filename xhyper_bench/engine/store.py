"""维护 SQLite 账本、每计划独占锁及一致性快照。

同一状态目录内的计划、尝试、操作、资源代次与占用、事件和观测共享数据库。连接启用
外键和 FULL 同步，数据库使用 WAL。更新函数在调用方事务中同步修改状态与事件修订号。
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import sqlite3

from ..files import digest, mkdir_durable

_SCHEMA = """
CREATE TABLE IF NOT EXISTS plans(
 id TEXT PRIMARY KEY, frozen BLOB NOT NULL, sha TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS slots(
 plan TEXT REFERENCES plans, id TEXT, ordinal INTEGER NOT NULL,
 state TEXT NOT NULL, reason TEXT, PRIMARY KEY(plan,id), UNIQUE(plan,ordinal));
CREATE TABLE IF NOT EXISTS attempts(
 id TEXT PRIMARY KEY, plan TEXT, slot TEXT, number INTEGER NOT NULL, data TEXT NOT NULL,
 FOREIGN KEY(plan,slot) REFERENCES slots(plan,id), UNIQUE(plan,slot,number));
CREATE TABLE IF NOT EXISTS operations(
 id TEXT PRIMARY KEY, attempt TEXT UNIQUE NOT NULL REFERENCES attempts, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS resources(name TEXT PRIMARY KEY, generation INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS claims(
 name TEXT REFERENCES resources, generation INTEGER, owner TEXT REFERENCES attempts,
 released INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(name,generation));
CREATE UNIQUE INDEX IF NOT EXISTS exclusive_claim ON claims(name) WHERE released=0;
CREATE TABLE IF NOT EXISTS events(
 plan TEXT REFERENCES plans, seq INTEGER, data TEXT NOT NULL, PRIMARY KEY(plan,seq));
CREATE TABLE IF NOT EXISTS observations(
 attempt TEXT REFERENCES attempts, kind TEXT, id TEXT, data TEXT NOT NULL,
 PRIMARY KEY(attempt,kind,id));
CREATE TABLE IF NOT EXISTS pending_evidence(
 attempt TEXT REFERENCES attempts, name TEXT, sha TEXT NOT NULL,
 PRIMARY KEY(attempt,name));
CREATE TABLE IF NOT EXISTS sessions(
 id TEXT PRIMARY KEY, plan TEXT REFERENCES plans,
 adapter TEXT NOT NULL, block_id TEXT NOT NULL, variant_id TEXT NOT NULL,
 owner TEXT REFERENCES attempts, state TEXT NOT NULL,
 data TEXT NOT NULL);
"""


def json_text(obj):
    """生成账本 JSON 列使用的紧凑文本，保留 Unicode 并固定对象键顺序。

    Args:
        obj: 可编码为 JSON 的载荷、事件、尝试或观测。

    Returns:
        无末尾换行、键排序的 JSON 字符串。

    Raises:
        TypeError: 对象无法编码为 JSON。
        ValueError: 输入包含非有限浮点数或循环引用。
    """
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=False,
                      separators=(",", ":"))


@contextmanager
def transaction(db, write=True):
    """为一次读操作或一组原子写入建立显式事务。

    Args:
        db: 当前没有活动事务的 SQLite 连接。
        write: 为真时以 BEGIN IMMEDIATE 取得写权限。为假时以 BEGIN 开始读事务。

    Yields:
        None。调用方在上下文内使用原连接，正常离开后提交。上下文或提交抛出异常时回滚并继续抛出。
    """
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(root):
    """持久化创建目录，启用 WAL 并建立缺少的表和索引。

    Args:
        root: 本地状态目录 Path。多个计划可复用已有账本。

    Raises:
        OSError: 无法创建或同步 locks、runs 或上级目录。
        sqlite3.Error: 无法访问 state.sqlite3 或执行数据库初始化语句。
    """
    for dirname in ("locks", "runs"):
        mkdir_durable(root / dirname)
    with connection(root) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_SCHEMA)


@contextmanager
def connection(root):
    """以显式事务模式打开账本，并在离开上下文时关闭连接。

    Args:
        root: 包含或可创建 state.sqlite3 的状态目录 Path。

    Yields:
        sqlite3.Connection，查询以 sqlite3.Row 返回，外键检查和 synchronous=FULL 已启用。

    Raises:
        sqlite3.Error: 连接或会话参数设置失败。
    """
    with closing(sqlite3.connect(root / "state.sqlite3", isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        yield db


@contextmanager
def controller_connection(root, plan_id):
    """独占一个计划的调度权，随后在锁的生命周期内提供数据库连接。

    Args:
        root: 已初始化状态目录，包含 locks 子目录。
        plan_id: 已由控制器校验过的规范 UUID，作为锁文件名。

    Yields:
        持有该计划非阻塞 flock 期间可用的 SQLite 连接。退出时关闭连接及锁文件。

    Raises:
        RuntimeError: 另一个控制进程正持有同一计划的锁。
        OSError: 无法打开锁文件或执行系统锁操作。
        sqlite3.Error: 获锁后打开账本失败。
    """
    with open(root / "locks" / (plan_id + ".lock"), "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another controller holds this plan lock") from error
        with connection(root) as db:
            yield db


def append_event(db, pid, kind, **fields):
    """在调用方事务中递增计划修订号，并以所得序号写入事件。

    Args:
        db: 调用方写事务内的连接。
        pid: 已登记的计划标识。
        kind: 事件种类，如 prepared、issued 或 receipt。
        **fields: 附加上下文，如 slot_id、attempt_id 或 evidence_refs，需可序列化为 JSON。

    Returns:
        本计划内的事件序号，也是本次事件产生的修订号。observed_at 使用控制端当前 UTC 时间。
    """
    db.execute("UPDATE plans SET revision=revision+1 WHERE id=?", (pid,))
    seq = db.execute("SELECT revision FROM plans WHERE id=?", (pid,)).fetchone()[0]
    event = dict(plan_id=pid, event_seq=seq, kind=kind,
                 observed_at=datetime.now(timezone.utc).isoformat(), **fields)
    db.execute("INSERT INTO events VALUES(?,?,?)", (pid, seq, json_text(event)))
    return seq


def read_plan(db, pid):
    """读取计划记录并用 SHA-256 复核冻结字节。

    Args:
        db: 当前账本连接。
        pid: 所需计划标识。

    Returns:
        含 frozen、sha、revision 和 state 等列的 sqlite3.Row。

    Raises:
        ValueError: 计划尚未登记，或所存冻结字节的摘要与账本记录不符。
    """
    row = db.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
    if not row:
        raise ValueError("plan is not registered")
    if digest(row["frozen"]) != row["sha"]:
        raise ValueError("stored plan hash mismatch")
    return row


def register(db, pid, frozen, slots):
    """在独立写事务中按冻结顺序创建计划及初始计划格，并写入 frozen 事件。

    Args:
        db: 尚无活动事务的账本连接。
        pid: 新计划或已存在计划的标识。
        frozen: 此计划完整、确定性序列化后的 JSON 字节。
        slots: 与 frozen 对应的有序计划格，按索引保存 ordinal 并置为 pending。

    Raises:
        ValueError: 同一 pid 之前已登记其他字节。相同内容的再次登记保留现有状态和修订。
    """
    with transaction(db):
        row = db.execute("SELECT frozen FROM plans WHERE id=?", (pid,)).fetchone()
        if row is None:
            db.execute("INSERT INTO plans(id,frozen,sha,state) VALUES(?,?,?,'frozen')",
                       (pid, frozen, digest(frozen)))
            db.executemany("INSERT INTO slots VALUES(?,?,?,'pending',NULL)",
                           [(pid, slot["slot_id"], index) for index, slot in enumerate(slots)])
            append_event(db, pid, "frozen")
        elif row[0] != frozen:
            raise ValueError("plan_id already registered with different content")


def set_plan_state(db, pid, state):
    """更新已登记计划的状态。状态实际变化时才追加 plan_state 事件。

    Args:
        db: 调用方写事务内的连接。
        pid: 需要更新的计划标识。
        state: 调度器选定的目标状态，如 running、draining 或 closed。
    """
    if db.execute("UPDATE plans SET state=? WHERE id=? AND state<>?",
                  (state, pid, state)).rowcount:
        append_event(db, pid, "plan_state", state=state)


def set_slot_state(db, pid, sid, state, reason=None):
    """同时设置计划格状态和原因，在任一值变化时追加 slot_state 事件。

    Args:
        db: 调用方写事务内的连接。
        pid: 该格所属计划标识。
        sid: 计划内唯一格标识。
        state: 目标格状态，如 waiting、running 或 exhausted。
        reason: 可选稳定原因码。为 None 时清除已有原因。
    """
    if db.execute("""UPDATE slots SET state=?,reason=? WHERE plan=? AND id=?
                  AND (state<>? OR reason IS NOT ?)""",
                  (state, reason, pid, sid, state, reason)).rowcount:
        append_event(db, pid, "slot_state", slot_id=sid, state=state, reason=reason)


def slot_state(db, pid, sid):
    """读取一个已登记计划格的当前状态。

    Args:
        db: 当前账本连接。
        pid: 计划标识。
        sid: 已存在于该计划的格标识。

    Returns:
        state 列的字符串值，供调度器判断是否重试或阻挡后继格。
    """
    return db.execute("SELECT state FROM slots WHERE plan=? AND id=?", (pid, sid)).fetchone()[0]


def slot_states(db, plan_id):
    """汇总计划内所有格的当前状态以判断是否可以关闭计划。

    Args:
        db: 当前账本连接。调度收尾时在写事务内读取。
        plan_id: 要汇总的计划标识。

    Returns:
        去重后的状态字符串集合。
    """
    return {r[0] for r in db.execute("SELECT state FROM slots WHERE plan=?", (plan_id,))}


def snapshot(db, pid):
    """在同一读事务中组装可导出的计划及执行记录。

    Args:
        db: 尚无活动事务的账本连接。
        pid: 已登记的计划标识。

    Returns:
        含 schema_version、plan_id、revision、state、plan_sha256、plan 及七类行列表的字典。
        计划格按冻结顺序，事件按序号，其余明细按各表插入顺序。原始文件由证据索引引用。

    Raises:
        ValueError: 计划未登记，或账本中的冻结字节未通过摘要校验。
    """
    with transaction(db, write=False):
        row = read_plan(db, pid)
        plan = json.loads(row["frozen"])
        out = dict(schema_version=1, plan_id=pid, revision=row["revision"], state=row["state"],
                   plan_sha256=row["sha"], plan=plan)
        out["slots"] = [
            {**s, "plan_id": pid, "state": r["state"], "reason": r["reason"]}
            for s, r in zip(plan["slots"], db.execute("SELECT * FROM slots WHERE plan=? ORDER BY ordinal", (pid,)))
        ]
        out["attempts"] = [json.loads(r[0]) for r in db.execute(
            "SELECT data FROM attempts WHERE plan=? ORDER BY rowid", (pid,))]
        out["operations"] = [json.loads(r[0]) for r in db.execute(
            "SELECT o.data FROM operations o JOIN attempts a ON o.attempt=a.id WHERE a.plan=? ORDER BY o.rowid", (pid,))]
        out["events"] = [json.loads(r[0]) for r in db.execute(
            "SELECT data FROM events WHERE plan=? ORDER BY seq", (pid,))]
        for kind in ("metrics", "checks", "evidence"):
            out[kind] = [json.loads(r[0]) for r in db.execute(
                """SELECT o.data FROM observations o JOIN attempts a ON o.attempt=a.id
                   WHERE a.plan=? AND o.kind=? ORDER BY o.rowid""", (pid, kind))]
        return out
