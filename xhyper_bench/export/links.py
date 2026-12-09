"""Validate plan membership, ownership and references between exported tables."""
from ..files import encoded
from .format import TABLES


def _index(rows, key):
    result = {}
    for row in rows:
        value = row[key]
        if value is None or value in result:
            raise ValueError(f"empty or duplicate {key}: {value}")
        result[value] = row
    return result


def validate_links(snap):
    slots = _index(snap["slots"], "slot_id")
    attempts = _index(snap["attempts"], "attempt_id")
    operations = _index(snap["operations"], "operation_id")
    evidence = _index(snap["evidence"], "path")
    events = _index(snap["events"], "event_seq")
    if "slots" in snap["plan"]:
        planned = _index(snap["plan"]["slots"], "slot_id")
        if planned.keys() != slots.keys():
            raise ValueError("exported slots do not cover the frozen plan")
        for sid, original in planned.items():
            if any(encoded(slots[sid].get(k)) != encoded(v) for k, v in original.items()):
                raise ValueError(f"slot differs from frozen plan: {sid}")
    attempt_numbers = set()
    for attempt in attempts.values():
        key = (attempt["slot_id"], attempt["attempt_no"])
        if (key[0] not in slots or type(key[1]) is not int or key[1] < 1
                or key in attempt_numbers):
            raise ValueError(f"invalid slot or attempt number {key}")
        attempt_numbers.add(key)
        if type(attempt.get("authorized")) is not bool or type(attempt.get("completed")) is not bool:
            raise ValueError(f"invalid authorization or completion flag: {key}")
        if key[1] == 1 and attempt.get("retry_of") is not None:
            raise ValueError(f"first attempt has a retry parent: {key}")
        previous = attempts.get(attempt.get("retry_of"))
        if key[1] > 1 and (not previous or previous["slot_id"] != key[0]
                            or previous["attempt_no"] >= key[1]):
            raise ValueError(f"invalid retry parent for {key}")
    measurements = set()
    for row in snap["metrics"]:
        key = (row["attempt_id"], row["metric_id"], row["metric_version"],
               row.get("window"), row.get("observation_index", 0))
        if key in measurements:
            raise ValueError(f"duplicate metric observation {key}")
        measurements.add(key)
    for table in TABLES:
        for row in snap[table]:
            aid = row.get("attempt_id")
            if row.get("plan_id", snap["plan"]["plan_id"]) != snap["plan"]["plan_id"]:
                raise ValueError("row belongs to another plan")
            if aid is not None and aid not in attempts:
                raise ValueError(f"unknown attempt {aid}")
            if table in ("checks", "metrics", "operations", "evidence") and aid is None:
                raise ValueError(f"missing owner for {table} row")
            if aid is not None and row.get("slot_id", attempts[aid]["slot_id"]) != attempts[aid]["slot_id"]:
                raise ValueError(f"slot owner mismatch for {aid}")
            for ref in row.get("event_refs", []):
                if ref not in events or (aid and events[ref].get("attempt_id") != aid):
                    raise ValueError(f"unresolved or misattributed event {ref}")
            for ref in row.get("evidence_refs", []):
                if ref not in evidence or (aid and evidence[ref]["attempt_id"] != aid):
                    raise ValueError(f"unresolved or misattributed evidence {ref}")
            operation_refs = list(row.get("operation_refs", []))
            if row.get("operation_id") is not None:
                operation_refs.append(row["operation_id"])
            for ref in operation_refs:
                op = operations.get(ref)
                if op is None or op["attempt_id"] != aid:
                    raise ValueError(f"unresolved or misattributed operation {ref}")
