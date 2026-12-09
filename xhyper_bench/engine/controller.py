"""Run and resume benchmark plans against a per-plan lock and a shared durable ledger."""
from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from ..adapters import OperationAdapter
from ..files import encoded
from . import scheduler, store


def _plan_id(value):
    try:
        if str(UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise ValueError("plan_id must be a canonical UUID")


def _frozen_slots(frozen):
    # All validation and subsequent decisions refer to the same serialized input.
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
    return slots


class Engine:
    """Coordinate bounded adapter operations and expose consistent execution snapshots."""

    def __init__(self, state_root):
        self.state_root = Path(state_root).absolute()
        store.initialize(self.state_root)

    def evidence_root(self, plan_id: str) -> Path:
        """Return the source directory for the plan's immutable raw files."""
        return self.state_root / "runs" / _plan_id(plan_id)

    def run(self, plan: dict, adapters: Mapping[str, OperationAdapter]) -> dict:
        pid = _plan_id(plan["plan_id"])
        frozen = encoded(plan)
        slots = _frozen_slots(frozen)
        with store.controller_connection(self.state_root, pid) as db:
            store.register(db, pid, frozen, slots)
            scheduler.drive(db, self.evidence_root(pid), pid, adapters)
        return self.snapshot(pid)

    def resume(self, plan_id: str, adapters: Mapping[str, OperationAdapter]) -> dict:
        pid = _plan_id(plan_id)
        with store.controller_connection(self.state_root, pid) as db:
            scheduler.drive(db, self.evidence_root(pid), pid, adapters)
        return self.snapshot(pid)

    def snapshot(self, plan_id: str) -> dict:
        pid = _plan_id(plan_id)
        with store.connection(self.state_root) as db:
            return store.snapshot(db, pid)
