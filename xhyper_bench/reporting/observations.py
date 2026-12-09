"""核对实测条件、标注观测资格并生成比较签名。

原始行总会保留明确的资格和排除理由。签名描述用例、观测定义、时钟类型及
已核验的实际条件，供分析层对同一语义的测量分组。数值形态由共享测量模块验证。
"""
from collections import defaultdict

from ..files import encoded
from ..measurements import validate_values


def _conditions(checks, policy, metric, conflicted_paths):
    """为每项必须匹配的条件选择适用于当前指标的核验证据。

    Args:
        checks: 当前尝试的核验记录。
        policy: 条件名到比较规则的映射。此处处理 must_match 项。
        metric: 当前指标行，提供 metric_id 与可选的测量窗口。
        conflicted_paths: 已标为原始证据冲突的路径集合，包含冲突双方。

    Returns:
        (已验证条件值, 缺失的条件名, 冲突的条件名)。按条件名、角色、指标及窗口筛选；
        值按规范 JSON 比较，显式失败或有效值分歧归入冲突。
    """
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
    """检查一条观测的可比条件，生成分组签名并列出所有排除理由。

    Args:
        row: 已验证数值形态的指标行，含证据引用和测量定义字段。
        slot: 对应计划格，提供预期目标和产物、Profile、用例及预期指标。
        attempt: 所属尝试，提供实际目标、实际摘要、授权标识与尝试序号。
        plan: 冻结计划，提供条件策略、观测器和分析集等信息。
        checks: 当前尝试的核验行。
        conflicted_paths: 存在冲突的原始证据路径集合。

    Returns:
        (签名字典, 带分类字段的观测副本)。eligibility 描述身份、指标及条件证据；
        exclusions 还覆盖非授权首试、不支持的汇总、观测不完整及删失等情形。
    """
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
    """按指标表的原始顺序生成比较签名和分类后的观测。

    Args:
        snapshot: 已校验引用关系的快照，含计划、计划格、尝试、核验、证据和指标。

    Yields:
        每条指标对应的 (签名, 观测字典)。历史快照中省略的空数值端点按 None 读取。

    Raises:
        ValueError: 点值、区间、右删失、未知或竞争事件的数字组合无效。
    """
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
