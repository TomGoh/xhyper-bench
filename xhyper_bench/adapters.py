"""Backend contract and read-only inspection of a resolved plan."""

from collections.abc import Mapping
from typing import Protocol


class OperationAdapter(Protocol):
    """Persistent backends implement both methods for the same operation ID."""

    def apply(self, operation: dict) -> dict | None:
        """Execute the issued operation and return its receipt if known."""
        ...

    def inspect(self, operation: dict) -> dict | None:
        """Look up the original receipt without issuing another operation."""
        ...


def inspect_targets(plan: dict, adapters: Mapping[str, OperationAdapter]) -> dict:
    slots = []
    for slot in plan["slots"]:
        adapter = adapters[slot["adapter"]]
        observed = adapter.probe(slot) if hasattr(adapter, "probe") else None
        slots.append({"slot_id": slot["slot_id"], "expected_target_id": slot["target_id"],
                      "expected_artifact_sha256": slot["artifact"]["sha256"], "observed": observed})
    return {"plan_id": plan["plan_id"], "slots": slots}
