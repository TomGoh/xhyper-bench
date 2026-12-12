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
from .observations import classify_observations


ANALYSIS_RULES_VERSION = 3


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
    for signature, observation in classify_observations(snapshot):
        groups[encoded(signature)].append(observation)
        observations.append(observation)
    coverage, variant_coverage = summarize_coverage(snapshot, observations)
    return {
        "plan_id": snapshot["plan_id"], **snapshot_status(snapshot),
        "snapshot": str(path), "plan_sha256": snapshot["plan_sha256"], "variants": plan["variants"],
        "pairing": plan["pairing"], "analysis_set": plan.get("analysis_set", "primary"),
        "condition_policy": plan["condition_policy"], "reference": reference,
        "extension_drifts": extract_extension_drifts(snapshot),
        "coverage": coverage, "variant_coverage": variant_coverage, "attempts": snapshot["attempts"],
        "observations": observations, "checks": snapshot["checks"],
        "groups": [summarize_group(json.loads(key), rows, plan["variants"], plan["pairing"], reference)
                   for key, rows in sorted(groups.items())],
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
