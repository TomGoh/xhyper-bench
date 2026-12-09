"""Select references across revisions and assemble one result per plan."""
import json
from collections import defaultdict
from pathlib import Path

from ..export.reader import latest_snapshots
from ..files import encoded
from .coverage import summarize_coverage
from .estimators import summarize_group
from .observations import classify_observations


def _plan_report(snapshot, path, reference):
    plan = snapshot["plan"]
    if plan["pairing"] not in ("paired", "independent"):
        raise ValueError(f"unsupported pairing {plan['pairing']}")
    observations = []
    groups = defaultdict(list)
    for signature, observation in classify_observations(snapshot):
        groups[encoded(signature)].append(observation)
        observations.append(observation)
    coverage, variant_coverage = summarize_coverage(snapshot, observations)
    return {
        "plan_id": snapshot["plan_id"], "revision": snapshot["revision"], "state": snapshot.get("state"),
        "snapshot": str(path), "plan_sha256": snapshot["plan_sha256"], "variants": plan["variants"],
        "pairing": plan["pairing"], "analysis_set": plan.get("analysis_set", "primary"),
        "condition_policy": plan["condition_policy"], "reference": reference,
        "coverage": coverage, "variant_coverage": variant_coverage, "attempts": snapshot["attempts"],
        "observations": observations, "checks": snapshot["checks"],
        "groups": [summarize_group(json.loads(key), rows, plan["variants"], plan["pairing"], reference)
                   for key, rows in sorted(groups.items())],
    }


def report(directories: list[Path], reference: str | None = None) -> dict:
    """Read verified exports only. A plan-local block ID never joins two plans."""
    if not directories:
        raise ValueError("report requires a snapshot directory")
    snapshots = latest_snapshots(directories)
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
    results = [_plan_report(snapshot, path, chosen.get(pid))
               for pid, (snapshot, path) in sorted(snapshots.items())]
    return {"schema_version": 1, "analysis_rules_version": 1, "status": "ok",
            "scope": "within_plan", "independent_unit": "observed_target",
            "selection": "authorized_first_attempts_with_complete_eligible_metric",
            "paired_estimator": "median_across_targets_of_within_target_median_block_difference",
            "independent_estimator": "difference_of_group_medians_after_within_target_median",
            "cross_plan_comparison": "requires_verified_common_schedule_or_independent_sampling",
            "uncertainty_method": "pairwise_sign_interval_assuming_independent_identically_distributed_targets",
            "reference_candidates": references, "plans": results}
