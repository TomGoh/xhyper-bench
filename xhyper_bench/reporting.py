"""Offline summaries. Each comparison retains its own reference population."""
import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from statistics import median

from .export import export_snapshot, read_snapshot
from .files import encoded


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


def _coverage(snap):
    by_slot = _indexed(snap["attempts"], "slot_id")
    first_success = final_success = first_pending = final_pending = 0
    rows = []
    for slot in snap["slots"]:
        attempts = by_slot[slot["slot_id"]]
        authorized = [a for a in attempts if a["authorized"]]
        first = next((a for a in authorized if a["attempt_no"] == 1), None)
        first_success += bool(first and first["completed"] is True)
        can_run = slot.get("state") not in ("cancelled", "completed", "exhausted", "skipped")
        first_pending += _pending(first) if first else (not attempts and can_run)
        done = any(a["completed"] is True for a in authorized)
        final_success += done
        final_pending += not done and (can_run or any(_pending(a) for a in authorized))
        rows.append({**{key: slot.get(key) for key in
                        ("slot_id", "block_id", "variant_id", "case_id", "state", "reason")},
                     "attempt_ids": [a["attempt_id"] for a in attempts]})
    attempts = snap["attempts"]
    return {"first_attempt": _rate(first_success, len(rows), first_pending),
            "all_attempts": _rate(sum(a["completed"] is True for a in attempts), len(attempts),
                                  sum(_pending(a) for a in attempts)),
            "after_retries": _rate(final_success, len(rows), final_pending),
            "unauthorized_attempts": sum(not a["authorized"] for a in attempts),
            "unstarted_slots": sum(not row["attempt_ids"] for row in rows),
            "start_states": dict(Counter(a.get("start_state", "unknown") for a in attempts)),
            "observation_ends": dict(Counter(a.get("observation_end") or "ongoing" for a in attempts)),
            "slots": rows}


def _conditions(checks, policy, metric, conflicted_paths):
    values, missing, conflicts = {}, [], []
    for key, rule in policy.items():
        if rule != "must_match":
            continue
        applicable = [r for r in checks if r["key"] == key
                      and (not r.get("role") or r["role"] == key.split(".", 1)[0])
                      and r.get("metric_id", metric["metric_id"]) == metric["metric_id"]
                      and r.get("window", metric.get("window")) == metric.get("window")]
        usable = [r for r in applicable if r.get("value") not in (None, "unknown") and r.get("evidence_refs")
                  and not conflicted_paths.intersection(r["evidence_refs"])
                  and r.get("status", "verified") in ("verified", "match", "pass")]
        distinct = {encoded(r["value"]) for r in usable}
        if len(distinct) > 1 or any(r.get("status") in ("mismatch", "fail") for r in applicable):
            conflicts.append(key)
        elif len(distinct) != 1 or len(usable) != len(applicable):
            missing.append(key)
        else:
            values[key] = usable[0]["value"]
    return values, missing, conflicts


def _number(value):
    return type(value) in (float, int) and math.isfinite(value)


def _validate_observation(row):
    value, lower, upper = (row.get(k) for k in ("value", "lower", "upper"))
    kind = row["observation_kind"]
    if kind == "point":
        valid = _number(value) and lower is None and upper is None
    elif kind == "interval":
        valid = value is None and _number(lower) and _number(upper) and lower <= upper
    elif kind == "right_censored":
        valid = value is None and _number(lower) and upper is None
    elif kind in ("competing_event", "unknown"):
        valid = value is None and lower is None and upper is None
    else:
        raise ValueError(f"unsupported observation kind {kind}")
    if not valid:
        raise ValueError(f"invalid {kind} observation for {row['metric_id']}")


def _classify(row, slot, attempt, snap, checks, conflicted_paths):
    plan = snap["plan"]
    definition = slot.get("metrics", {}).get(row["metric_id"])
    conditions, missing, conflicts = _conditions(checks, plan["condition_policy"], row, conflicted_paths)
    if not row.get("evidence_refs"):
        missing.append("metric_evidence")
    if conflicted_paths.intersection(row.get("evidence_refs", [])):
        missing.append("conflicting_metric_evidence")
    if not attempt.get("actual_target_id"):
        missing.append("actual_target_id")
    elif slot.get("target_id") != attempt["actual_target_id"]:
        conflicts.append("actual_target_id")
    expected_artifact = slot.get("artifact", {}).get("sha256")
    if not expected_artifact or not attempt.get("actual_artifact_sha256"):
        missing.append("artifact_identity")
    elif attempt["actual_artifact_sha256"] != expected_artifact:
        conflicts.append("artifact_identity")
    for profile in slot.get("profiles", {}).values():
        for key, setting in profile.get("settings", {}).items():
            if key in conditions and encoded(conditions[key]) != encoded(setting["value"]):
                conflicts.append(key)
    if not isinstance(definition, dict):
        conflicts.append("unregistered_metric")
        definition = {}
    for field, expected in (("metric_version", definition.get("metric_version", definition.get("version"))),
                            ("unit", definition.get("unit"))):
        if expected is None or encoded(row.get(field)) != encoded(expected):
            conflicts.append(field)
    for field in ("role", "window"):
        if field in definition and row.get(field) != definition[field]:
            conflicts.append(field)
    eligibility = "ineligible" if conflicts else "undetermined" if missing else "eligible"
    excluded = missing + conflicts
    if not (attempt["authorized"] and attempt["attempt_no"] == 1):
        excluded.append("outside_authorized_first_attempts")
    independent = definition.get("independent_unit", slot.get("independent_unit", plan.get("independent_unit")))
    if independent not in (None, "actual_target_id", "observed_target"):
        excluded.append("unsupported_independent_unit")
    if any(definition.get(field, "median") != "median" for field in
           ("within_run_aggregation", "within_unit_aggregation")):
        excluded.append("unsupported_aggregation")
    if row["coverage"] != "complete":
        excluded.append("incomplete_coverage")
    if row["observation_kind"] not in ("interval", "point"):
        excluded.append(row["observation_kind"])
    signature = {"scenario": plan["scenario"], "analysis_set": plan.get("analysis_set", "primary"),
                 "observers": plan.get("observers", []), "actual_conditions": conditions,
                 "metric_definition": definition, "declared_independent_unit": independent,
                 **{k: slot.get(k) for k in ("adapter", "case_id", "case_version", "parameters", "roles",
                                              "case_sha256", "timeout_s")},
                 **{k: row.get(k) for k in ("metric_id", "metric_version", "window", "role", "unit")}}
    # Boot identity determines the origin of a clock. Durations within separate boots
    # can share a declared clock type when the metric endpoints otherwise agree.
    signature["clock_type"] = (row.get("clock_domain") or "").split("@", 1)[0]
    return signature, {**row, "slot_id": slot["slot_id"], "block_id": slot["block_id"],
                       "variant_id": slot["variant_id"], "actual_target_id": attempt.get("actual_target_id"),
                       "eligibility": eligibility, "exclusions": excluded}


def _bounds(rows):
    """One summary per slot, preserving measurement bounds through the median."""
    return (median(r["value"] if r["observation_kind"] == "point" else r["lower"] for r in rows),
            median(r["value"] if r["observation_kind"] == "point" else r["upper"] for r in rows))


def _summary(bounds, intervals):
    if not bounds:
        return None
    lower, upper = map(median, zip(*bounds))
    if intervals:
        return {"kind": "measurement_bounds", "lower": lower, "upper": upper}
    return {"kind": "point", "value": lower}


def _interval(values, alpha):
    """Conservative two-sided sign interval for an independent sample median."""
    n = len(values)
    tail, choose, k = 0, 1, 0
    limit_num, limit_den = alpha.as_integer_ratio()
    for j in range((n + 1) // 2):
        tail += choose
        if 2 * tail * limit_den > limit_num * (1 << n):
            break
        k = j + 1
        choose = choose * (n - j) // (j + 1)
    if not k:
        return None
    ordered = sorted(values)
    return [ordered[k - 1], ordered[-k]]


def _ratio(c, r, allowed):
    return (c / r - 1) * 100 if allowed and r > 0 else None


def _paired(candidate, reference, ratio_scale):
    effects, percentages = defaultdict(list), defaultdict(list)
    pairs, unpaired = [], []
    has_interval = False
    for key in sorted(candidate.keys() | reference.keys()):
        block, target = key
        if key not in candidate or key not in reference:
            unpaired.append({"block_id": block, "actual_target_id": target,
                             "missing": "candidate" if key not in candidate else "reference"})
            continue
        (cl, cu), ci = candidate[key]
        (rl, ru), ri = reference[key]
        has_interval |= ci or ri
        diff = (cl - ru, cu - rl)
        effects[target].append(diff)
        pairs.append({"block_id": block, "actual_target_id": target, "difference": _summary([diff], ci or ri)})
        pct = _ratio(cl, rl, ratio_scale and not (ci or ri))
        if pct is not None:
            percentages[target].append(pct)
    units = [tuple(map(median, zip(*diffs))) for diffs in effects.values()]
    relative = [median(values) for values in percentages.values()]
    return {"pairs": pairs, "unpaired": unpaired, "independent_units": len(units),
            "difference": _summary(units, has_interval), "relative_percent": median(relative) if relative else None,
            "relative_units": len(relative), "relative_pairs": sum(map(len, percentages.values())),
            "relative_rule": "positive_point_reference" if ratio_scale else "ratio_scale_not_declared",
            "median_95pct_interval": None if has_interval else _interval([v[0] for v in units], 0.05)}


def _by_target(records):
    units = defaultdict(list)
    for (_, target), (bounds, _) in records.items():
        units[target].append(bounds)
    return {target: tuple(map(median, zip(*items))) for target, items in units.items()}


def _independent(candidate, reference, ratio_scale):
    c, r = _by_target(candidate), _by_target(reference)
    intervals = any(interval for records in (candidate, reference) for _, interval in records.values())
    result = {"candidate_units": len(c), "reference_units": len(r), "difference": None,
              "relative_rule": "positive_point_reference" if ratio_scale else "ratio_scale_not_declared",
              "relative_percent": None, "relative_units": None, "median_95pct_interval": None}
    if not c or not r:
        return {**result, "reason": "missing_eligible_group"}
    if c.keys() & r.keys():
        return {**result, "reason": "shared_target_in_independent_groups"}
    cl, cu = map(median, zip(*c.values()))
    rl, ru = map(median, zip(*r.values()))
    result["difference"] = _summary([(cl - ru, cu - rl)], intervals)
    if not intervals:
        result["relative_percent"] = _ratio(cl, rl, ratio_scale)
        if result["relative_percent"] is not None:
            result["relative_units"] = {"candidate": len(c), "reference": len(r)}
        ci = _interval([v[0] for v in c.values()], 0.025)
        ri = _interval([v[0] for v in r.values()], 0.025)
        if ci and ri:
            result["median_95pct_interval"] = [ci[0] - ri[1], ci[1] - ri[0]]
    return result


def _group(signature, rows, variants, pairing, reference):
    cells = defaultdict(list)
    for row in rows:
        if not row["exclusions"]:
            cells[row["variant_id"], row["block_id"], row["actual_target_id"]].append(row)
    by_variant = defaultdict(dict)
    for (variant, block, target), measurements in cells.items():
        by_variant[variant][block, target] = (_bounds(measurements),
                                              any(r["observation_kind"] == "interval" for r in measurements))
    summaries, contrasts = {}, {}
    for variant in variants:
        cells = by_variant[variant]
        units = _by_target(cells)
        summaries[variant] = {"sample_blocks": len(cells), "independent_units": len(units),
                              "median": _summary(list(units.values()), any(i for _, i in cells.values()))}
        if reference and variant != reference:
            compare = _paired if pairing == "paired" else _independent
            definition = signature["metric_definition"]
            result = compare(cells, by_variant[reference], definition.get("ratio_scale") is True)
            if result["median_95pct_interval"] is None:
                result["uncertainty_reason"] = "insufficient_independent_point_units_or_no_eligible_effect"
            contrasts[variant] = result
    return {"signature": signature, "observation_counts": dict(Counter(r["observation_kind"] for r in rows)),
            "variants": summaries, "comparisons": contrasts}


def _latest(directories):
    latest, revisions, plans = {}, {}, {}
    for directory in directories:
        path = Path(directory)
        snap = read_snapshot(path)
        pid, rev = snap["plan_id"], snap["revision"]
        manifest = (path / "SHA256SUMS").read_bytes()
        if plans.setdefault(pid, snap["plan_sha256"]) != snap["plan_sha256"]:
            raise ValueError(f"conflicting frozen plans for {pid}")
        if revisions.setdefault((pid, rev), manifest) != manifest:
            raise ValueError(f"conflicting snapshots for {pid} revision {rev}")
        if pid not in latest or rev > latest[pid][0]["revision"]:
            latest[pid] = (snap, path)
    return latest


def report(directories: list[Path], reference: str | None = None) -> dict:
    """Read verified exports only. A plan-local block ID never joins two plans."""
    if not directories:
        raise ValueError("report requires a snapshot directory")
    snapshots = _latest(directories)
    references = []
    for pid, (s, _) in snapshots.items():
        for name, binding in s["plan"]["variants"].items():
            if reference in (name, f"{pid}/{name}"):
                references.append({"plan_id": pid, "variant_id": name,
                                   "artifact_sha256": binding.get("artifact", {}).get("sha256")})
    if reference and not references:
        raise ValueError(f"unknown reference {reference}")
    identities = {r["artifact_sha256"] for r in references}
    if len(references) > 1 and (None in identities or len(identities) != 1):
        return {"status": "ambiguous_reference", "reference_candidates": references, "plans": []}
    chosen = {r["plan_id"]: r["variant_id"] for r in references}
    results = []
    for pid, (snap, path) in sorted(snapshots.items()):
        plan = snap["plan"]
        if plan["pairing"] not in ("paired", "independent"):
            raise ValueError(f"unsupported pairing {plan['pairing']}")
        slots = {s["slot_id"]: s for s in snap["slots"]}
        attempts = {a["attempt_id"]: a for a in snap["attempts"]}
        checks = _indexed(snap["checks"], "attempt_id")
        conflicted = {path for r in snap["evidence"] if "conflicts_with_path" in r
                      for path in (r["path"], r["conflicts_with_path"])}
        groups, observations = defaultdict(list), []
        for row in snap["metrics"]:
            _validate_observation(row)
            a = attempts[row["attempt_id"]]
            signature, observation = _classify(row, slots[a["slot_id"]], a, snap, checks[a["attempt_id"]], conflicted)
            groups[encoded(signature)].append(observation)
            observations.append(observation)
        coverage = _coverage(snap)
        by_slot = _indexed(observations, "slot_id")
        for cell in coverage["slots"]:
            observed = by_slot[cell["slot_id"]]
            cell["expected_metrics"] = {
                key: {"recorded": sum(r["metric_id"] == key for r in observed),
                      "included_first_attempt": sum(r["metric_id"] == key and not r["exclusions"] for r in observed)}
                for key in slots[cell["slot_id"]].get("metrics", {})
            }
        variant_coverage = {}
        attempts_by_slot = _indexed(snap["attempts"], "slot_id")
        for variant, planned in _indexed(snap["slots"], "variant_id").items():
            variant_attempts = [a for s in planned for a in attempts_by_slot[s["slot_id"]]]
            summary = _coverage({"slots": planned, "attempts": variant_attempts})
            del summary["slots"]
            variant_coverage[variant] = summary
        results.append({"plan_id": pid, "revision": snap["revision"], "state": snap.get("state"),
                        "snapshot": str(path), "plan_sha256": snap["plan_sha256"], "variants": plan["variants"],
                        "pairing": plan["pairing"], "analysis_set": plan.get("analysis_set", "primary"),
                        "condition_policy": plan["condition_policy"], "reference": chosen.get(pid),
                        "coverage": coverage, "variant_coverage": variant_coverage, "attempts": snap["attempts"], "observations": observations,
                        "checks": snap["checks"],
                        "groups": [_group(json.loads(signature), rows, plan["variants"], plan["pairing"],
                                          chosen.get(pid)) for signature, rows in sorted(groups.items())]})
    return {"schema_version": 1, "analysis_rules_version": 1, "status": "ok",
            "scope": "within_plan", "independent_unit": "observed_target",
            "selection": "authorized_first_attempts_with_complete_eligible_metric",
            "paired_estimator": "median_across_targets_of_within_target_median_block_difference",
            "independent_estimator": "difference_of_group_medians_after_within_target_median",
            "cross_plan_comparison": "requires_verified_common_schedule_or_independent_sampling",
            "uncertainty_method": "pairwise_sign_interval_assuming_independent_identically_distributed_targets",
            "reference_candidates": references, "plans": results}
