"""Plan progress, within-block order and scheduling around occupied resources."""
import json

from . import attempts, evidence, store
from .operations import exchange

TERMINAL = {"completed", "exhausted"}


def _run_slot(db, run_dir, pid, slot, adapter, budget, state):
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
