"""Validate individual measurements and classify their eligibility for comparison."""
from collections import defaultdict

from ..files import encoded
from ..measurements import validate_values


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


def _classify(row, slot, attempt, plan, checks, conflicted_paths):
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


def classify_observations(snapshot):
    """Yield each comparison signature and observation in original measurement order."""
    plan = snapshot["plan"]
    slots = {slot["slot_id"]: slot for slot in snapshot["slots"]}
    attempts = {attempt["attempt_id"]: attempt for attempt in snapshot["attempts"]}
    checks = defaultdict(list)
    for check in snapshot["checks"]:
        checks[check["attempt_id"]].append(check)
    conflicted = {path for row in snapshot["evidence"] if "conflicts_with_path" in row
                  for path in (row["path"], row["conflicts_with_path"])}
    for row in snapshot["metrics"]:
        # Older exports may omit null bounds. New adapter receipts must supply them.
        validate_values(row["observation_kind"], row.get("value"), row.get("lower"), row.get("upper"),
                        row["metric_id"])
        attempt = attempts[row["attempt_id"]]
        yield _classify(row, slots[attempt["slot_id"]], attempt, plan, checks[row["attempt_id"]], conflicted)
