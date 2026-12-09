"""Persist attempt transitions and acquire/release their resource generations.

prepare, hold and finish participate in their caller's transaction. issue commits
the durable intent before the transport can perform any side effect.
"""
import json
from uuid import uuid4

from ..files import digest, encoded
from . import store


def resources_for(slot):
    return set(slot["resources"]) | {"target:" + slot["target_id"]}


def outstanding(db, plan_id):
    rows = db.execute("""SELECT a.data AS a, o.data AS o FROM operations o
        JOIN attempts a ON a.id=o.attempt WHERE a.plan=?
        AND json_extract(o.data,'$.state') IN ('issued','held_unknown') ORDER BY a.rowid""",
                      (plan_id,)).fetchall()
    for row in rows:
        yield json.loads(row["a"]), json.loads(row["o"])


def latest(db, pid, sid):
    row = db.execute("""SELECT a.data AS a, o.data AS o FROM attempts a
        JOIN operations o ON o.attempt=a.id WHERE plan=? AND slot=?
        ORDER BY number DESC LIMIT 1""", (pid, sid)).fetchone()
    if row is None:
        return None, None
    return json.loads(row["a"]), json.loads(row["o"])


def prepare(db, pid, slot, previous):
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
    with store.transaction(db):
        operation["state"], attempt["state"] = "issued", "observing"
        _save(db, attempt, operation)
        store.append_event(db, attempt["plan_id"], "issued", slot_id=attempt["slot_id"],
                           attempt_id=attempt["attempt_id"], operation_id=operation["operation_id"])


def _save(db, attempt, operation):
    db.execute("UPDATE attempts SET data=? WHERE id=?", (store.json_text(attempt), attempt["attempt_id"]))
    db.execute("UPDATE operations SET data=? WHERE id=?", (store.json_text(operation), operation["operation_id"]))


def hold(db, attempt, operation, reason):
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
    """Update the slot and release claims atomically with the observations."""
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
