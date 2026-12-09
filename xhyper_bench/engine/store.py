"""SQLite ledger, per-plan controller locks and consistent snapshot reads."""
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
"""


def json_text(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=False,
                      separators=(",", ":"))


@contextmanager
def transaction(db, write=True):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(root):
    for dirname in ("locks", "runs"):
        mkdir_durable(root / dirname)
    with connection(root) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_SCHEMA)


@contextmanager
def connection(root):
    with closing(sqlite3.connect(root / "state.sqlite3", isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        yield db


@contextmanager
def controller_connection(root, plan_id):
    with open(root / "locks" / (plan_id + ".lock"), "ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another controller holds this plan lock") from error
        with connection(root) as db:
            yield db


def append_event(db, pid, kind, **fields):
    db.execute("UPDATE plans SET revision=revision+1 WHERE id=?", (pid,))
    seq = db.execute("SELECT revision FROM plans WHERE id=?", (pid,)).fetchone()[0]
    event = dict(plan_id=pid, event_seq=seq, kind=kind,
                 observed_at=datetime.now(timezone.utc).isoformat(), **fields)
    db.execute("INSERT INTO events VALUES(?,?,?)", (pid, seq, json_text(event)))
    return seq


def read_plan(db, pid):
    row = db.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
    if not row:
        raise ValueError("plan is not registered")
    if digest(row["frozen"]) != row["sha"]:
        raise ValueError("stored plan hash mismatch")
    return row


def register(db, pid, frozen, slots):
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
    if db.execute("UPDATE plans SET state=? WHERE id=? AND state<>?",
                  (state, pid, state)).rowcount:
        append_event(db, pid, "plan_state", state=state)


def set_slot_state(db, pid, sid, state, reason=None):
    if db.execute("""UPDATE slots SET state=?,reason=? WHERE plan=? AND id=?
                  AND (state<>? OR reason IS NOT ?)""",
                  (state, reason, pid, sid, state, reason)).rowcount:
        append_event(db, pid, "slot_state", slot_id=sid, state=state, reason=reason)


def slot_state(db, pid, sid):
    return db.execute("SELECT state FROM slots WHERE plan=? AND id=?", (pid, sid)).fetchone()[0]


def slot_states(db, plan_id):
    return {r[0] for r in db.execute("SELECT state FROM slots WHERE plan=?", (plan_id,))}


def snapshot(db, pid):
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
