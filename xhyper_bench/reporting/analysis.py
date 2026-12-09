"""选择各计划内的参考变体并组织版本化报告。

分析入口先从输入目录中取每个计划的最高有效修订。每个计划独立分类观测、
计算覆盖率，并将拥有同一签名的观测交给估计器。报告同时保留输入的尝试和核验记录。
"""
import json
from collections import defaultdict
from pathlib import Path

from ..export.reader import latest_snapshots
from ..files import encoded
from .coverage import summarize_coverage
from .estimators import summarize_group
from .observations import classify_observations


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
    """从一个或多个独立快照目录构造可追溯的分项报告。

    Args:
        directories: 至少一个快照目录。相同计划只分析其中最高的有效修订。
        reference: 可选的变体名或 plan_id/variant_id。无参考时仍输出各变体的统计。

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
