"""Count outcomes for scheduled slots, attempts and expected metrics."""
from collections import Counter, defaultdict


def _indexed(rows, field):
    groups = defaultdict(list)
    for row in rows:
        groups[row[field]].append(row)
    return groups


def _pending(attempt):
    return attempt["completed"] is not True and attempt.get("observation_end") in (None, "observer_lost")


def _rate(successes, total, pending):
    return {"completed": successes, "denominator": total,
            "fraction": successes / total if total else None,
            "pending": pending, "not_completed": total - successes - pending}


def _coverage(slots, attempts, attempts_by_slot):
    first_success = final_success = first_pending = final_pending = 0
    rows = []
    for slot in slots:
        slot_attempts = attempts_by_slot[slot["slot_id"]]
        authorized = [a for a in slot_attempts if a["authorized"]]
        first = next((a for a in authorized if a["attempt_no"] == 1), None)
        first_success += bool(first and first["completed"] is True)
        can_run = slot.get("state") not in ("cancelled", "completed", "exhausted", "skipped")
        first_pending += _pending(first) if first else (not slot_attempts and can_run)
        done = any(a["completed"] is True for a in authorized)
        final_success += done
        final_pending += not done and (can_run or any(_pending(a) for a in authorized))
        rows.append({**{key: slot.get(key) for key in
                        ("slot_id", "block_id", "variant_id", "case_id", "state", "reason")},
                     "attempt_ids": [a["attempt_id"] for a in slot_attempts]})
    return {"first_attempt": _rate(first_success, len(rows), first_pending),
            "all_attempts": _rate(sum(a["completed"] is True for a in attempts), len(attempts),
                                  sum(_pending(a) for a in attempts)),
            "after_retries": _rate(final_success, len(rows), final_pending),
            "unauthorized_attempts": sum(not a["authorized"] for a in attempts),
            "unstarted_slots": sum(not row["attempt_ids"] for row in rows),
            "start_states": dict(Counter(a.get("start_state", "unknown") for a in attempts)),
            "observation_ends": dict(Counter(a.get("observation_end") or "ongoing" for a in attempts)),
            "slots": rows}


def summarize_coverage(snapshot, observations):
    slots = snapshot["slots"]
    attempts = snapshot["attempts"]
    attempts_by_slot = _indexed(attempts, "slot_id")
    all_slots = _coverage(slots, attempts, attempts_by_slot)
    observations_by_slot = _indexed(observations, "slot_id")
    for slot, cell in zip(slots, all_slots["slots"]):
        observed = observations_by_slot[slot["slot_id"]]
        cell["expected_metrics"] = {
            key: {"recorded": sum(r["metric_id"] == key for r in observed),
                  "included_first_attempt": sum(r["metric_id"] == key and not r["exclusions"] for r in observed)}
            for key in slot.get("metrics", {})
        }

    by_variant = {}
    for variant, planned in _indexed(slots, "variant_id").items():
        variant_attempts = [a for slot in planned for a in attempts_by_slot[slot["slot_id"]]]
        summary = _coverage(planned, variant_attempts, attempts_by_slot)
        del summary["slots"]
        by_variant[variant] = summary
    return all_slots, by_variant
