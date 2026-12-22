"""选择各计划内的参考变体并组织版本化报告。

分析入口先从输入目录中取每个计划的最高有效修订。每个计划独立分类观测、
计算覆盖率、提取扩展漂移审计记录，并将拥有同一签名的观测交给估计器。
报告同时保留输入的尝试和核验记录。
"""
import json
from collections import defaultdict
from pathlib import Path

from ..export.reader import latest_snapshots
from ..files import encoded
from .coverage import snapshot_status, summarize_coverage
from .estimators import summarize_group
from .numeric import median, percent
from .observations import classify_observations


ANALYSIS_RULES_VERSION = 5


def experiment_kind(plan):
    """由冻结产物及变体因素识别对照。旧快照缺乏必要信息时，不能推断为版本比较。"""
    variants = plan["variants"]
    if not plan.get("scenario", "").startswith("qemu."):
        return "generic"
    if len(variants) == 1:
        return "single"
    if not variants:
        return "unknown"
    cells = [(v.get("artifact", {}).get("sha256"), v.get("variant_conditions", {}).get("guest.mode", "absent"))
             for v in variants.values()]
    images, modes = map(set, zip(*cells))
    if None not in images:
        if len(cells) == 2 and modes == {"absent"}:
            return "aa" if len(images) == 1 else "ab"
        if (len(modes) == 2 and "absent" in modes and len(images) in (1, 2)
                and len(set(cells)) == len(cells) == 2 * len(images)):
            return "guest" if len(images) == 1 else "cross"
    return "unknown"


def _order_sensitivity(contrast, rows, candidate, reference, issued):
    """只按实际首试派发顺序分层，保留不明顺序和非点值的配对数。"""
    starts, references = {}, defaultdict(list)
    for row in rows:
        if row["exclusions"]:
            continue
        key = row["block_id"], row["actual_target_id"]
        variant = row["variant_id"]
        starts[(*key, variant)] = issued.get(row["attempt_id"])
        if variant == reference and row["observation_kind"] == "point":
            references[key].append(row["value"])
    strata = {"reference_first": [], "candidate_first": [], "unknown": []}
    for pair in contrast["pairs"]:
        key = pair["block_id"], pair["actual_target_id"]
        a, b = (starts.get((*key, variant)) for variant in (reference, candidate))
        order = "unknown" if a is None or b is None or a == b else (
            "reference_first" if a < b else "candidate_first")
        pair["order"] = order
        if contrast["relative_percent"] is not None:
            pair["relative_percent"] = percent(pair["difference"]["value"], median(references[key]))
        strata[order].append(pair)
    result = {}
    for order, pairs in strata.items():
        points = [p["difference"]["value"] for p in pairs if p["difference"]["kind"] == "point"]
        relative = [p["relative_percent"] for p in pairs if "relative_percent" in p]
        result[order] = dict(pairs=len(pairs), point_pairs=len(points),
                             median_difference=median(points) if points else None,
                             median_relative_percent=median(relative) if relative else None)
    return result


def matches_reference_binding(plan_id, variant_id, sha, reference):
    """按 variant_id、plan_id/variant_id 或至少 7 位的 artifact_sha256 前缀匹配计划变体。"""
    if not reference:
        return False
    if reference in (variant_id, f"{plan_id}/{variant_id}"):
        return True
    return bool(sha and len(reference) >= 7 and sha.lower().startswith(reference.lower()))


def resolve_references(snapshots, reference):
    """参考必须在每个计划中唯一。跨计划沿用同一参考时要求产物摘要相同。"""
    references = []
    for pid, (s, _) in sorted(snapshots.items()):
        for name, binding in sorted(s["plan"]["variants"].items()):
            sha = binding.get("artifact", {}).get("sha256")
            if matches_reference_binding(pid, name, sha, reference):
                references.append({"plan_id": pid, "variant_id": name,
                                   "artifact_sha256": sha})
    if reference and not references:
        raise ValueError(f"unknown reference {reference}")
    identities = {r["artifact_sha256"] for r in references}
    same_plan_collision = len({r["plan_id"] for r in references}) != len(references)
    ambiguous = (len(references) > 1 and (None in identities or len(identities) != 1)) or same_plan_collision
    return references, ambiguous


def extract_extension_drifts(snapshot):
    """从快照事件表中提取按事件序号排序的 extension_drift 审计记录。"""
    events = sorted(snapshot.get("events", []), key=lambda e: e.get("event_seq", 0))
    return [
        {
            "event_seq": event.get("event_seq"),
            "observed_at": event.get("observed_at"),
            "drifts": event.get("drifts", []),
        }
        for event in events
        if event.get("kind") == "extension_drift"
    ]


def _plan_report(snapshot, path, reference):
    """把单一修订的观测、覆盖率和各签名组的估计汇成报告。

    Args:
        snapshot: 经过验证和修订选择的内存快照。
        path: 该快照的来源目录，记录在报告中供复核。
        reference: 已解析到本计划的参考变体标识，None 时只汇总各变体。

    Returns:
        单计划报告字典。observations 保持原始测量顺序，groups 按签名的规范字节排序。

    Raises:
        ValueError: 计划的配对模式不受支持，或指标数值形态不合法。
    """
    plan = snapshot["plan"]
    if plan["pairing"] not in ("paired", "independent"):
        raise ValueError(f"unsupported pairing {plan['pairing']}")
    observations = []
    groups = defaultdict(list)
    for signature, observation in classify_observations(snapshot, path):
        groups[encoded(signature)].append(observation)
        observations.append(observation)
    coverage, variant_coverage = summarize_coverage(snapshot, observations)
    issued = {}
    for event in snapshot.get("events", []):
        if event.get("kind") == "issued" and event.get("attempt_id"):
            issued[event["attempt_id"]] = event.get("event_seq")
    summaries = []
    for key, rows in sorted(groups.items()):
        group = summarize_group(json.loads(key), rows, plan["variants"], plan["pairing"], reference)
        if plan["pairing"] == "paired":
            for candidate, contrast in group["comparisons"].items():
                contrast["order_sensitivity"] = _order_sensitivity(contrast, rows, candidate, reference, issued)
        summaries.append(group)
    extra = {}
    if any(s.get("adapter") == "android" and "baseline" in s["parameters"] for s in plan["slots"]):
        from .replication import cold_summary, sample_times
        from ..android.campaign import policy
        extra["provenance"] = policy(plan["slots"][0])["kind"]
        extra["cold_boot_groups"] = cold_summary(snapshot, observations, reference)
        extra["timing_distributions"] = sample_times(path, observations)
    return {
        **extra, "plan_id": snapshot["plan_id"], **snapshot_status(snapshot),
        "snapshot": str(path), "plan_sha256": snapshot["plan_sha256"], "variants": plan["variants"],
        "pairing": plan["pairing"], "analysis_set": plan.get("analysis_set", "primary"),
        "condition_policy": plan["condition_policy"], "reference": reference,
        "extension_drifts": extract_extension_drifts(snapshot),
        "coverage": coverage, "variant_coverage": variant_coverage, "attempts": snapshot["attempts"],
        "observations": observations, "checks": snapshot["checks"],
        "experiment_kind": experiment_kind(plan), "order_seed": plan.get("order_seed"),
        "performance_thresholds": plan.get("performance_thresholds", {}), "groups": summaries,
    }


def report(directories: list[Path], reference: str | None = None) -> dict:
    """从一个或多个独立快照目录构造可追溯的分项报告。

    Args:
        directories: 至少一个快照目录。相同计划只分析其中最高的有效修订。
        reference: 可选的变体名、plan_id/variant_id 或至少 7 位的产物摘要前缀。无参考时仍输出各变体的统计。

    Returns:
        正常结果含规则版本、分析口径、参考候选和逐计划报告。若同名参考命中
        多个计划且缺少统一的预期产物摘要，则返回 ambiguous_reference 和候选列表。

    Raises:
        ValueError: 没有输入、指定参考不存在、修订冲突、快照校验失败或数值形态无效。
        OSError: 无法读取输入快照。
    """
    if not directories:
        raise ValueError("report requires a snapshot directory")
    snapshots = latest_snapshots(directories)
    references, ambiguous = resolve_references(snapshots, reference)
    if ambiguous:
        return {"status": "ambiguous_reference", "reference_candidates": references, "plans": []}
    chosen = {r["plan_id"]: r["variant_id"] for r in references}
    results = [_plan_report(snapshot, path, chosen.get(pid))
               for pid, (snapshot, path) in sorted(snapshots.items())]
    return {"schema_version": 1, "analysis_rules_version": ANALYSIS_RULES_VERSION, "status": "ok",
            "scope": "within_plan",
            "independent_unit": "declared_per_plan_or_metric_default_target_for_legacy",
            "selection": "authorized_first_attempts_with_complete_eligible_metric",
            "paired_estimator": "median_across_independent_units_of_paired_block_difference",
            "independent_estimator": "difference_of_group_medians_across_independent_units",
            "cross_plan_comparison": "supported_via_trend_command_for_semantically_aligned_series",
            "uncertainty_method": (
                "exact_sign_interval_and_hierarchical_bootstrap_95pct_"
                "with_small_sample_exploratory_range_and_explicit_inference_scope"
            ),
            "reference_candidates": references, "plans": results}
