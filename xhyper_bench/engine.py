"""Single-controller transactional ledger for bounded adapter operations.

The SQLite write transaction never spans a call to an adapter. Committing issued
before apply is the one-way boundary: after it, recovery may only inspect.
Raw bytes are published without replacement before their index transaction.
"""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import json
import math
import os
import re
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from .files import digest as _digest, encoded as _bytes, publish


def _json(obj):
    return json.dumps(obj, sort_keys=True, allow_nan=False, ensure_ascii=False,
                      separators=(",", ":"))


def _plan_id(value):
    try:
        if str(UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise ValueError("plan_id must be a canonical UUID")


def _sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir(directory):
    if not directory.exists():
        _mkdir(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)
        _sync_dir(directory.parent)


def _publish(path, data):
    """Link only after data is durable. Reconcile a matching orphaned file."""
    _mkdir(path.parent)
    publish(path, data)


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


@contextmanager
def _tx(db, write=True):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


class Engine:
    def __init__(self, state_root):
        self.state_root = Path(state_root).absolute()
        for d in ("locks", "runs"):
            _mkdir(self.state_root / d)
        with closing(self._db()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    def _db(self):
        db = sqlite3.connect(self.state_root / "state.sqlite3", isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextmanager
    def _lock(self, pid):
        with open(self.state_root / "locks" / (_plan_id(pid) + ".lock"), "ab") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as e:
                raise RuntimeError("another controller holds this plan lock") from e
            yield

    @staticmethod
    def _event(db, pid, kind, **fields):
        db.execute("UPDATE plans SET revision=revision+1 WHERE id=?", (pid,))
        seq = db.execute("SELECT revision FROM plans WHERE id=?", (pid,)).fetchone()[0]
        event = dict(plan_id=pid, event_seq=seq, kind=kind,
                     observed_at=datetime.now(timezone.utc).isoformat(), **fields)
        db.execute("INSERT INTO events VALUES(?,?,?)", (pid, seq, _json(event)))
        return seq

    @staticmethod
    def _plan(db, pid):
        row = db.execute("SELECT * FROM plans WHERE id=?", (pid,)).fetchone()
        if not row:
            raise ValueError("plan is not registered")
        if _digest(row["frozen"]) != row["sha"]:
            raise ValueError("stored plan hash mismatch")
        return row

    def run(self, plan, adapters):
        pid = _plan_id(plan["plan_id"])
        frozen = _bytes(plan)
        # From this point all decisions come from the exact frozen input.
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
                    or type(slot.get("case_version")) is not int or slot["case_version"] < 1
                    or slot["slot_id"] in seen or type(slot.get("timeout_s")) is not int
                    or slot["timeout_s"] <= 0 or not isinstance(slot.get("resources"), list)
                    or not all(isinstance(r, str) and r for r in slot["resources"])):
                raise ValueError("invalid or duplicate frozen slot")
            seen.add(slot["slot_id"])
        with self._lock(pid), closing(self._db()) as db:
            with _tx(db):
                row = db.execute("SELECT frozen FROM plans WHERE id=?", (pid,)).fetchone()
                if row is None:
                    db.execute("INSERT INTO plans(id,frozen,sha,state) VALUES(?,?,?,'frozen')",
                               (pid, frozen, _digest(frozen)))
                    db.executemany("INSERT INTO slots VALUES(?,?,?,'pending',NULL)",
                                   [(pid, s["slot_id"], i) for i, s in enumerate(slots)])
                    self._event(db, pid, "frozen")
                elif row[0] != frozen:
                    raise ValueError("plan_id already registered with different content")
            self._drive(db, pid, adapters)
        return self.snapshot(pid)

    def resume(self, plan_id, adapters):
        pid = _plan_id(plan_id)
        with self._lock(pid), closing(self._db()) as db:
            self._drive(db, pid, adapters)
        return self.snapshot(pid)

    def _set_plan(self, db, pid, state):
        if db.execute("UPDATE plans SET state=? WHERE id=? AND state<>?",
                      (state, pid, state)).rowcount:
            self._event(db, pid, "plan_state", state=state)

    def _slot_state(self, db, pid, sid, state, reason=None):
        if db.execute("""UPDATE slots SET state=?,reason=? WHERE plan=? AND id=?
                      AND (state<>? OR reason IS NOT ?)""",
                      (state, reason, pid, sid, state, reason)).rowcount:
            self._event(db, pid, "slot_state", slot_id=sid, state=state, reason=reason)

    def _drive(self, db, pid, adapters):
        row = self._plan(db, pid)
        _publish(self.state_root / "runs" / pid / "plan.json", row["frozen"])
        if row["state"] == "closed":
            return
        plan = json.loads(row["frozen"])
        budget = plan["max_attempts_per_slot"]
        with _tx(db):
            if row["state"] == "frozen":
                self._set_plan(db, pid, "running")
        # Inspect every outstanding send before issuing any new operation.
        # This can release resources needed by an earlier waiting slot.
        outstanding = db.execute("""SELECT a.data AS a,o.data AS o FROM operations o
            JOIN attempts a ON a.id=o.attempt WHERE a.plan=?
            AND json_extract(o.data,'$.state') IN ('issued','held_unknown') ORDER BY a.rowid""",
                                 (pid,)).fetchall()
        for row in outstanding:
            a, op = json.loads(row["a"]), json.loads(row["o"])
            adapter = adapters.get(op["payload"]["slot"]["adapter"])
            self._exchange(db, a, op, adapter, budget)

        blocked_blocks, reserved_order = set(), set()
        for slot in plan["slots"]:
            sid, block = slot["slot_id"], slot["block_id"]
            resources = _resources(slot)
            state = self._current_slot(db, pid, sid)
            if state in ("completed", "exhausted"):
                continue
            # Preserve within-block order even across different targets. A later
            # independent block may proceed only on disjoint resources. These
            # in-memory order barriers never reserve a partial resource claim.
            if block in blocked_blocks or reserved_order.intersection(resources):
                if state in ("pending", "waiting"):
                    with _tx(db):
                        self._slot_state(db, pid, sid, "waiting", "predecessor_unresolved")
            else:
                adapter = adapters.get(slot["adapter"])
                while state not in ("completed", "exhausted", "held_unknown"):
                    prev = db.execute("""SELECT a.data AS a,o.data AS o FROM attempts a JOIN
                        operations o ON o.attempt=a.id WHERE plan=? AND slot=? ORDER BY number DESC LIMIT 1""",
                                      (pid, sid)).fetchone()
                    a, op = (json.loads(prev["a"]), json.loads(prev["o"])) if prev else (None, None)
                    if adapter is None:
                        with _tx(db):
                            self._slot_state(db, pid, sid, "waiting", "adapter_unavailable")
                        break
                    if op is None or op["state"] == "recorded":
                        with _tx(db):
                            prepared = self._prepare(db, pid, slot, a)
                        if prepared is None:
                            break
                        a, op = prepared
                    self._exchange(db, a, op, adapter, budget)
                    state = self._current_slot(db, pid, sid)
            if self._current_slot(db, pid, sid) not in ("completed", "exhausted"):
                blocked_blocks.add(block)
                reserved_order.update(resources)
        with _tx(db):
            states = {r[0] for r in db.execute("SELECT state FROM slots WHERE plan=?", (pid,))}
            terminal = {"completed", "exhausted"}
            if states <= terminal:
                self._set_plan(db, pid, "draining")
                self._set_plan(db, pid, "closed")
            elif states <= terminal | {"held_unknown"}:
                self._set_plan(db, pid, "draining")

    @staticmethod
    def _current_slot(db, pid, sid):
        return db.execute("SELECT state FROM slots WHERE plan=? AND id=?", (pid, sid)).fetchone()[0]

    def _exchange(self, db, a, op, adapter, budget):
        if adapter is None:
            with _tx(db):
                self._hold(db, a, op, "adapter_unavailable")
            return
        issuing = op["state"] == "prepared"
        if issuing:
            self._issue(db, a, op)
        # Pass a copy so the adapter cannot mutate the durable intent.
        request = json.loads(_json(op["payload"]))
        request["payload_sha256"] = op["payload_sha256"]
        try:
            receipt = adapter.apply(request) if issuing else adapter.inspect(request)
        except Exception:
            # Transport exceptions may contain local URLs or credentials.
            with _tx(db):
                self._hold(db, a, op, "apply_error" if issuing else "inspect_error")
            return
        if receipt is None:
            with _tx(db):
                self._hold(db, a, op, "no_receipt")
            return
        try:
            data, raw = _validate_receipt(request, receipt)
            self._record(db, a, op, data, raw, budget)
        except (TypeError, KeyError, ValueError, OverflowError):
            with _tx(db):
                self._hold(db, a, op, "invalid_or_conflicting_receipt")

    def _prepare(self, db, pid, slot, prev):
        sid = slot["slot_id"]
        resources = sorted(_resources(slot))
        for key in resources:
            if db.execute("SELECT 1 FROM claims WHERE name=? AND released=0", (key,)).fetchone():
                self._slot_state(db, pid, sid, "waiting", "resource_busy")
                return None
        aid, oid = str(uuid4()), str(uuid4())
        number = prev["attempt_no"] + 1 if prev else 1
        base = {k: slot[k] for k in ("slot_id", "variant_id", "block_id", "case_id", "case_version")}
        a = dict(base, plan_id=pid, attempt_id=aid, attempt_no=number,
                 retry_of=prev["attempt_id"] if prev else None, authorized=True, state="preparing",
                 completed=False, actual_target_id=None, actual_artifact_sha256=None, start_state="unknown", target_state="unknown",
                 target_exit=None, observation_end=None, cleanup_state="pending")
        db.execute("INSERT INTO attempts VALUES(?,?,?,?,?)", (aid, pid, sid, number, _json(a)))
        generations = {}
        for key in resources:
            db.execute("""INSERT INTO resources VALUES(?,1) ON CONFLICT(name)
                       DO UPDATE SET generation=generation+1""", (key,))
            generations[key] = db.execute("SELECT generation FROM resources WHERE name=?", (key,)).fetchone()[0]
            db.execute("INSERT INTO claims VALUES(?,?,?,0)", (key, generations[key], aid))
        payload = dict(plan_id=pid, attempt_id=aid, operation_id=oid, slot=slot,
                       timeout_s=slot["timeout_s"], resource_generations=generations)
        op = dict(base, operation_id=oid, attempt_id=aid, plan_id=pid, state="prepared",
                  payload=payload, payload_sha256=_digest(_bytes(payload)))
        db.execute("INSERT INTO operations VALUES(?,?,?)", (oid, aid, _json(op)))
        self._slot_state(db, pid, sid, "running")
        self._event(db, pid, "prepared", attempt_id=aid, slot_id=sid, operation_id=oid)
        return a, op

    def _issue(self, db, a, op):
        with _tx(db):
            op["state"], a["state"] = "issued", "observing"
            self._save(db, a, op)
            self._event(db, a["plan_id"], "issued", slot_id=a["slot_id"],
                        attempt_id=a["attempt_id"], operation_id=op["operation_id"])

    @staticmethod
    def _save(db, a, op):
        db.execute("UPDATE attempts SET data=? WHERE id=?", (_json(a), a["attempt_id"]))
        db.execute("UPDATE operations SET data=? WHERE id=?", (_json(op), op["operation_id"]))

    def _hold(self, db, a, op, reason):
        if op.get("reason") == reason and op["state"] == "held_unknown":
            return
        a.update(state="held_unknown", cleanup_state="held_unknown")
        if a["observation_end"] is None:
            a["observation_end"] = "observer_lost"
        op.update(state="held_unknown", reason=reason)
        self._save(db, a, op)
        self._slot_state(db, a["plan_id"], a["slot_id"], "held_unknown", reason)
        self._event(db, a["plan_id"], "held_unknown", attempt_id=a["attempt_id"],
                    operation_id=op["operation_id"], slot_id=a["slot_id"], reason=reason)

    def _record(self, db, a, op, data, raw, budget):
        pid, aid, oid, sid = a["plan_id"], a["attempt_id"], op["operation_id"], a["slot_id"]
        base = {k: a[k] for k in ("plan_id", "slot_id", "block_id", "variant_id", "case_id",
                                   "case_version", "attempt_id")}
        base["operation_id"] = oid
        files = {}
        for key, value in raw.items():
            path = f"attempts/{aid}/raw/{key}"
            sha = _digest(value)
            run_dir = self.state_root / "runs" / pid
            try:
                _publish(run_dir / path, value)
            except ValueError:
                # Keep conflicting source bytes without overwriting the first
                # publication (which may be an unindexed file from a crash).
                conflict_key = f".conflicts/{sha}/{key}"
                conflict_path = f"attempts/{aid}/raw/{conflict_key}"
                _publish(run_dir / conflict_path, value)
                entry = dict(base, path=conflict_path, sha256=sha, size=len(value),
                             conflicts_with_path=path)
                with _tx(db):
                    if db.execute("INSERT OR IGNORE INTO observations VALUES(?,'evidence',?,?)",
                                  (aid, conflict_key, _json(entry))).rowcount:
                        self._event(db, pid, "evidence_conflict", slot_id=sid,
                                    attempt_id=aid, operation_id=oid, evidence_refs=[conflict_path])
                    self._hold(db, a, op, "raw_evidence_conflict")
                return
            files[key] = dict(base, path=path, sha256=sha, size=len(value))
        # An already archived observation cannot acquire a different value on reconnect.
        # Cleanup may advance independently; original values and evidence stay immutable.
        previous = op.get("receipt")
        receipt = {**data, "evidence": {k: v["sha256"] for k, v in files.items()}}
        if previous:
            if receipt == previous:
                return
            fixed = set(previous) - {"evidence", "cleanup_state"}
            if (any(previous[k] != receipt.get(k) for k in fixed)
                    or any(receipt["evidence"].get(k) != v for k, v in previous["evidence"].items())):
                raise ValueError("conflicting receipt")
        with _tx(db):
            seq = self._event(db, pid, "receipt", **{k: base[k] for k in ("slot_id", "attempt_id", "operation_id")},
                              evidence_refs=[v["path"] for v in files.values()])
            for key, entry in files.items():
                db.execute("INSERT OR IGNORE INTO observations VALUES(?,'evidence',?,?)",
                           (aid, key, _json(entry)))
            if not previous:
                for kind in ("checks", "metrics"):
                    for idx, r in enumerate(data[kind]):
                        refs = [files[k]["path"] for k in r.get("evidence_refs", files)]
                        entry = {**r, **base}
                        entry.update(evidence_refs=refs, event_refs=[seq])
                        db.execute("INSERT INTO observations VALUES(?,?,?,?)", (aid, kind, str(idx), _json(entry)))
            for k in ("completed", "observation_end", "start_state", "target_state", "target_exit",
                      "cleanup_state", "actual_target_id", "actual_artifact_sha256", "identity_issues", "reason_code"):
                a[k] = data.get(k)
            held = data["cleanup_state"] == "held_unknown"
            a["state"] = op["state"] = "held_unknown" if held else "recorded"
            op.pop("reason", None)
            op["receipt"] = receipt
            self._save(db, a, op)
            if not held:
                db.execute("UPDATE claims SET released=1 WHERE owner=? AND released=0", (aid,))
            state = ("held_unknown" if held else "completed" if a["completed"] else
                     "exhausted" if a["attempt_no"] >= budget else "pending")
            self._slot_state(db, pid, sid, state, "cleanup_unknown" if held else None)

    def snapshot(self, plan_id):
        pid = _plan_id(plan_id)
        with closing(self._db()) as db, _tx(db, write=False):
            row = self._plan(db, pid)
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


def _resources(slot):
    return set(slot["resources"]) | {"target:" + slot["target_id"]}


def _validate_receipt(request, receipt):
    """Validate the entire batch before publishing any of its bytes."""
    if not isinstance(receipt, dict):
        raise ValueError("receipt must be an object")
    for key in ("plan_id", "attempt_id", "operation_id", "payload_sha256"):
        if key in receipt and receipt[key] != request[key]:
            raise ValueError("receipt does not identify the issued operation")
    raw = receipt["evidence"]
    if not isinstance(raw, dict):
        raise ValueError("invalid evidence mapping")
    for key, value in raw.items():
        if (not isinstance(key, str) or not key or "\\" in key or any(ord(ch) < 32 for ch in key)
                or key.split("/", 1)[0] == ".conflicts"
                or any(p in (".", "..", "") for p in key.split("/"))
                or not isinstance(value, bytes)):
            raise ValueError("invalid raw evidence name or bytes")
        if any("/".join(key.split("/")[:i]) in raw for i in range(1, len(key.split("/")))):
            raise ValueError("evidence file/directory collision")
    # Copy only public protocol fields. Exceptions and connection configs stay local.
    keys = ("completed", "observation_end", "start_state", "target_state", "target_exit",
            "cleanup_state", "metrics", "checks")
    data = {k: receipt[k] for k in keys}
    if "reason_code" in receipt:
        if not isinstance(receipt["reason_code"], str):
            raise ValueError("invalid reason_code")
        data["reason_code"] = receipt["reason_code"]
    if "actual_target_id" in receipt:
        target = receipt["actual_target_id"]
        if target is not None and not (isinstance(target, str) and target):
            data.setdefault("identity_issues", []).append("invalid_actual_target_id")
            target = None
        data["actual_target_id"] = target
    if "actual_artifact_sha256" in receipt:
        sha = receipt["actual_artifact_sha256"]
        if sha is not None and not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
            data.setdefault("identity_issues", []).append("invalid_actual_artifact_sha256")
            sha = None
        data["actual_artifact_sha256"] = sha
    if (type(data["completed"]) is not bool
            or data["observation_end"] not in ("endpoint", "target_exit", "deadline", "prerequisite")
            or data["start_state"] not in ("confirmed", "not_started")
            or data["cleanup_state"] not in ("verified", "held_unknown", "not_needed")
            or data["target_state"] not in ("running", "exited", "absent", "unknown", "not_started")
            or data["target_exit"] is not None and type(data["target_exit"]) is not int):
        raise ValueError("invalid outcome")
    if (data["completed"] and (data["start_state"] != "confirmed" or
                               data["observation_end"] not in ("endpoint", "target_exit"))
            or data["target_exit"] is not None and data["target_state"] != "exited"
            or data["observation_end"] == "prerequisite" and data["start_state"] != "not_started"):
        raise ValueError("inconsistent outcome")
    for collection in ("metrics", "checks"):
        items = data[collection]
        if not isinstance(items, list):
            raise ValueError("expected observation list")
        seen = set()
        for row in items:
            if not isinstance(row, dict):
                raise ValueError("expected observation object")
            refs = row.get("evidence_refs", list(raw))
            if (not isinstance(refs, list) or len(set(refs)) != len(refs)
                    or any(r not in raw for r in refs)):
                raise ValueError("observation refers to missing evidence")
            if collection == "checks":
                if not isinstance(row["key"], str) or not row["key"] or "value" not in row:
                    raise ValueError("invalid check")
                key = (row["key"], row.get("role"), row.get("window"))
            else:
                key = _metric_key(row)
            if key in seen:
                raise ValueError("duplicate observation")
            seen.add(key)
    _json(data)  # Reject non-finite values and non-portable metadata.
    return data, raw


def _metric_key(row):
    if (not isinstance(row["metric_id"], str) or not row["metric_id"]
            or type(row["metric_version"]) is not int or row["metric_version"] < 1
            or not isinstance(row["unit"], str) or not row["unit"]
            or row["coverage"] not in ("none", "partial", "complete")
            or not isinstance(row["reason_code"], str)):
        raise ValueError("invalid metric descriptor")
    kind = row["observation_kind"]
    val, low, high = (row[k] for k in ("value", "lower", "upper"))
    for n in (val, low, high):
        if n is not None and (type(n) not in (float, int) or not math.isfinite(n)):
            raise ValueError("expected a finite number or null")
    if not (
        kind == "point" and val is not None and low is None and high is None
        or kind == "interval" and val is None and low is not None and high is not None and low <= high
        or kind == "right_censored" and val is None and low is not None and high is None
        or kind in ("unknown", "competing_event") and val is low is high is None
    ):
        raise ValueError("inconsistent metric observation")
    index = row.get("observation_index", 0)
    if type(index) is not int or index < 0:
        raise ValueError("invalid observation_index")
    return row["metric_id"], row["metric_version"], row.get("window"), index
