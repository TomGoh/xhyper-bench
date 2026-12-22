"""核对实测条件、标注观测资格并生成比较签名。

原始行总会保留明确的资格和排除理由。签名描述用例、实例、观测定义、时钟类型、
独立重复单元及已核验的实际条件，供分析层对同一语义的测量分组。
Profile 中声明为 best_effort 的设置默认始终核验读回并将已验证的实际值写入签名
（缺失读回判 undetermined，冲突判 ineligible），降级同时记入 degraded_conditions；
仅当 condition_policy 显式声明 allowed_to_vary 或 record_only 时才免于拆组。
"""
from collections import defaultdict

from .coverage import cleanup_pending
from ..files import encoded
from ..measurements import is_control_evidence_path, is_sha256_hex, validate_clock_domain, validate_values

UNIT_ALIASES = {
    None: "target",
    "target": "target",
    "actual_target_id": "target",
    "observed_target": "target",
    "block": "block",
    "host_boot": "host_boot",
    "guest_instance": "guest_instance",
}


def _first_not_none(*values):
    """返回参数序列中首个非 None 值，全部为 None 时返回 None。"""
    for value in values:
        if value is not None:
            return value
    return None


def _profile_settings(slot):
    """收集计划格所有 Profile 设置，返回 key -> (所属角色, 设置描述符) 映射。"""
    settings = {}
    for role_name, profile in slot.get("profiles", {}).items():
        if not isinstance(profile, dict):
            continue
        for key, setting in profile.get("settings", {}).items():
            if isinstance(setting, dict):
                settings[key] = (role_name, setting)
    return settings


MEASUREMENT_STAGE_WINDOWS = ("preflight", "runtime", "collect")
_NON_MEASUREMENT_STAGES = frozenset({"cleanup", "cleanup_and_restore", "restore", "recovery"})


def _match_checks(checks, key, owner_role, metric):
    """筛选适用于指定条件键、所属角色、当前指标和测量窗口的核验行。

    全局核验行（window 为 None）、匹配当前指标窗口的行及测量阶段窗（preflight/runtime/collect）
    均适用于当前指标；带 stage 与 metric_id 的多阶段检查均会保留，收尾阶段
    （window="restore" 或 stage 属于 cleanup/restore/recovery）不混入测量核验。
    """
    metric_id = metric["metric_id"]
    metric_window = metric.get("window")
    return [
        r for r in checks
        if r["key"] == key
        and r.get("stage") not in _NON_MEASUREMENT_STAGES
        and (not r.get("role") or r["role"] == owner_role)
        and (r.get("metric_id") is None or r["metric_id"] == metric_id)
        and (r.get("window") is None
             or r["window"] == metric_window
             or r["window"] in MEASUREMENT_STAGE_WINDOWS)
    ]


def _conditions(checks, policy, metric, conflicted_paths, profile_settings):
    """为每项必须匹配的条件与 Profile 设置选择适用于当前指标的核验证据。

    Args:
        checks: 当前尝试的核验记录。
        policy: 条件名到比较规则的映射。此处处理 must_match 项。
        metric: 当前指标行，提供 metric_id 与可选的测量窗口。
        conflicted_paths: 已标为原始证据冲突的路径集合，包含冲突双方。
        profile_settings: 由计划格 Profile 解析出的 key -> (role, setting) 映射。

    Returns:
        (已验证条件值, 缺失的条件名, 冲突的条件名, 降级的条件值映射)。
        仅 Profile 中声明为 best_effort 或 record_only 的软性设置允许 degraded 状态并
        以实际值进入分组签名与 degraded_conditions；所有 Profile required 项均独立复核。
    """
    values, missing, conflicts, degraded = {}, [], [], {}
    required_keys = [key for key, rule in policy.items() if rule == "must_match"]
    for key in dict.fromkeys([*required_keys, *profile_settings]):
        role, setting = profile_settings.get(key, (key.split(".", 1)[0], {}))
        enforcement = setting.get("enforcement", "required")
        soft = enforcement in ("best_effort", "record_only")
        rule = policy.get(key)
        optional = soft and rule != "must_match" and (
            enforcement == "record_only" or rule in ("allowed_to_vary", "record_only")
        )
        accepted = ("verified", "match", "pass", "degraded") if soft else ("verified", "match", "pass")
        rejected = ("mismatch", "fail") if soft else ("mismatch", "fail", "degraded")
        applicable = _match_checks(checks, key, role, metric)
        usable = [
            row for row in applicable
            if row.get("value") not in (None, "unknown")
            and row.get("evidence_refs")
            and not conflicted_paths.intersection(row["evidence_refs"])
            and row.get("status", "verified") in accepted
        ]
        distinct = {encoded(row["value"]) for row in usable}
        if len(distinct) > 1 or any(row.get("status") in rejected for row in applicable):
            if not optional:
                conflicts.append(key)
            if soft:
                degraded[key] = "drifted"
            continue
        if not usable or len(usable) != len(applicable):
            if not optional:
                missing.append(key)
            if soft:
                degraded[key] = "unknown"
            continue

        actual = usable[0]["value"]
        differs = "value" in setting and encoded(actual) != encoded(setting["value"])
        if not soft and differs:
            conflicts.append(key)
        if soft and (differs or any(row.get("status") == "degraded" for row in usable)):
            degraded[key] = actual
        if rule == "must_match" or (soft and not optional):
            values[key] = actual

    return values, missing, conflicts, degraded


def _replication_unit_id(unit_kind, slot, attempt):
    """按声明的顶层独立单元类型生成稳定单元标识；缺失真实启动/实例身份时返回 None。"""
    target = attempt.get("actual_target_id")
    if not target:
        return None
    if unit_kind == "target":
        return target
    if unit_kind == "block":
        return f"{target}::block:{slot['block_id']}"
    if unit_kind == "host_boot":
        boot = attempt.get("host_boot_id")
        if not isinstance(boot, str) or not boot.strip():
            return None
        return f"{target}::boot:{boot}"
    if unit_kind == "guest_instance":
        guest = attempt.get("guest_instance_id")
        if not isinstance(guest, str) or not guest.strip():
            return None
        return f"{target}::guest:{guest}"
    return None


def _check_identity(slot, attempt, definition, missing, conflicts):
    """目标和总摘要对所有指标生效。组件默认为全集，可按指标显式选择子集。"""
    if not attempt.get("actual_target_id"):
        missing.append("actual_target_id")
    elif slot.get("target_id") != attempt["actual_target_id"]:
        conflicts.append("actual_target_id")
    expected_artifact = slot.get("artifact", {}).get("sha256")
    if not expected_artifact or not attempt.get("actual_artifact_sha256"):
        missing.append("artifact_identity")
    elif attempt["actual_artifact_sha256"] != expected_artifact:
        conflicts.append("artifact_identity")
    expected = slot.get("artifact", {}).get("components") or {}
    required = definition.get("required_components", expected)
    actual = attempt.get("actual_artifact_components")
    if actual is not None and not isinstance(actual, dict):
        conflicts.append("artifact_components")
    elif required and actual is None:
        missing.append("artifact_components")
    else:
        for name in sorted(required):
            digest = actual.get(name)
            if not isinstance(digest, str) or not digest.strip():
                missing.append(f"artifact_component:{name}")
            elif not is_sha256_hex(digest) or digest != expected.get(name):
                conflicts.append(f"artifact_component:{name}")

    identity_issues = attempt.get("identity_issues")
    if isinstance(identity_issues, list):
        for issue in identity_issues:
            if isinstance(issue, str) and issue and issue not in conflicts:
                conflicts.append(issue)
    elif identity_issues:
        conflicts.append("identity_issues")


def _check_metric(row, definition, missing, conflicts):
    """核对测量协议和端点。未采到端点与实测端点不符分别标记。"""
    for field, expected in (("metric_version", definition.get("metric_version", definition.get("version"))),
                            ("unit", definition.get("unit"))):
        if expected is None or encoded(row.get(field)) != encoded(expected):
            conflicts.append(field)
    for field in ("role", "window"):
        if field in definition and row.get(field) != definition[field]:
            conflicts.append(field)

    for field in ("start_event", "end_event"):
        if field in definition:
            if row.get(field) is None:
                missing.append(field)
            elif row[field] != definition[field]:
                conflicts.append(field)
    allowed = definition.get("allowed_observation_kinds")
    if allowed is not None and row["observation_kind"] not in allowed:
        conflicts.append("observation_kind")


def _classify(row, slot, attempt, plan, checks, conflicted_paths):
    """检查一条观测的可比条件，生成分组签名并列出所有排除理由。

    Args:
        row: 已验证数值形态的指标行，含证据引用和测量定义字段。
        slot: 对应计划格，提供预期目标和产物、Profile、用例及预期指标。
        attempt: 所属尝试，提供实际目标、实际摘要、授权标识与尝试序号。
        plan: 冻结计划，提供条件策略、独立单元、观测器和分析集等信息。
        checks: 当前尝试的核验行。
        conflicted_paths: 存在冲突的原始证据路径集合。

    Returns:
        (签名字典, 带分类字段的观测副本)。eligibility 描述身份、指标及条件证据；
        exclusions 还覆盖非授权首试、受污染中断、部分清理、不支持的汇总、观测不完整及删失等情形。
    """
    definition = slot.get("metrics", {}).get(row["metric_id"])
    registered = isinstance(definition, dict)
    if not registered:
        definition = {}
    policy = plan["condition_policy"].copy()
    policy.update(dict.fromkeys(definition.get("required_conditions", ()), "must_match"))
    settings = _profile_settings(slot)
    # 变体内部必须与自己的预期值一致，比较签名中保留可配对性。
    factors = slot.get("variant_conditions", {})
    if "executor_sha256" in slot:
        settings["worker.executor"] = ("worker", {"value": slot["executor_sha256"], "enforcement": "required"})
    for key, expected in factors.items():
        settings[key] = (key.split(".", 1)[0], {"value": expected, "enforcement": "required"})
    conditions, missing, conflicts, degraded = _conditions(
        checks, policy, row, conflicted_paths, settings,
    )
    if not registered:
        conflicts.append("unregistered_metric")
    raw_evidence_refs = row.get("evidence_refs") or []
    measurement_evidence_refs = [ref for ref in raw_evidence_refs if not is_control_evidence_path(ref)]
    if not measurement_evidence_refs:
        missing.append("metric_evidence")
    if conflicted_paths.intersection(raw_evidence_refs):
        missing.append("conflicting_metric_evidence")
    _check_identity(slot, attempt, definition, missing, conflicts)
    _check_metric(row, definition, missing, conflicts)

    raw_unit = _first_not_none(
        definition.get("independent_unit"),
        slot.get("independent_unit"),
        plan.get("independent_unit"),
    )
    unit_kind = UNIT_ALIASES.get(raw_unit)
    if unit_kind == "host_boot":
        boot = attempt.get("host_boot_id")
        if not isinstance(boot, str) or not boot.strip():
            missing.append("host_boot_id")
    elif unit_kind == "guest_instance":
        guest = attempt.get("guest_instance_id")
        if not isinstance(guest, str) or not guest.strip():
            missing.append("guest_instance_id")

    eligibility = "ineligible" if conflicts else "undetermined" if missing else "eligible"
    excluded = missing + conflicts
    if not (attempt["authorized"] and attempt["attempt_no"] == 1):
        excluded.append("outside_authorized_first_attempts")
    if attempt.get("observation_end") in ("interrupted", "observer_lost"):
        excluded.append("interrupted_attempt")
    pending = cleanup_pending(attempt)
    if pending:
        excluded.append("cleanup_pending")
    if attempt.get("cleanup_state") == "partial":
        excluded.append("partial_cleanup")
    if unit_kind is None:
        excluded.append("unsupported_independent_unit")
    if any(definition.get(field, "median") != "median" for field in
           ("within_run_aggregation", "within_unit_aggregation")):
        excluded.append("unsupported_aggregation")
    if row["coverage"] != "complete":
        excluded.append("incomplete_coverage")
    if row["observation_kind"] not in ("interval", "point"):
        excluded.append(row["observation_kind"])
    instance_id = slot.get("instance_id") if slot.get("instance_id") is not None else slot.get("case_id")
    signature = {"scenario": plan["scenario"], "analysis_set": plan.get("analysis_set", "primary"),
                 "observers": plan.get("observers", []), "actual_conditions": conditions,
                 "metric_definition": definition, "independent_unit": unit_kind or raw_unit,
                 "instance_id": instance_id,
                 **{k: slot.get(k) for k in ("adapter", "case_id", "case_version", "parameters", "roles",
                                              "case_sha256", "timeout_s", "stage_timeouts", "executor_sha256")},
                 **{k: row.get(k) for k in ("metric_id", "metric_version", "window", "role", "unit")}}
    if slot.get("adapter") == "qemu":
        signature["target_id"] = slot.get("target_id")
    # Boot identity determines the origin of a clock. Durations within separate boots
    # can share a declared clock type when the metric endpoints otherwise agree.
    clock_domain = validate_clock_domain(
        row.get("clock_domain"),
        plan_id=plan.get("plan_id"),
        attempt_id=attempt.get("attempt_id"),
        metric_id=row.get("metric_id"),
    )
    signature["clock_type"] = (clock_domain or "").split("@", 1)[0]
    unit_id = _replication_unit_id(unit_kind, slot, attempt) if unit_kind else None
    return signature, {**row, "variant_conditions": factors, "slot_id": slot["slot_id"], "block_id": slot["block_id"],
                       "instance_id": instance_id, "variant_id": slot["variant_id"],
                       "actual_target_id": attempt.get("actual_target_id"),
                       "host_boot_id": attempt.get("host_boot_id"),
                       "guest_instance_id": attempt.get("guest_instance_id"),
                       "independent_unit": unit_kind or raw_unit, "replication_unit_id": unit_id,
                       "degraded_conditions": degraded,
                       "cleanup_pending": pending, "provisional": pending,
                       "eligibility": eligibility, "exclusions": excluded}


def classify_observations(snapshot, directory=None):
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
    invalid = {}
    if any(s.get("adapter") == "android" for s in slots.values()):
        from ..android.replay import audit
        invalid = audit(snapshot, directory)
    if any(s.get("adapter") == "resident-suite" for s in slots.values()):
        from ..suite.adapter import audit as check_suite
        invalid.update(check_suite(snapshot, directory))
    if any(s.get("adapter") == "installed" for s in slots.values()):
        from ..resident_tools import audit as check_installed
        invalid.update(check_installed(snapshot, directory))
    for row in snapshot["metrics"]:
        # Older exports may omit null bounds. New adapter receipts must supply them.
        validate_values(row["observation_kind"], row.get("value"), row.get("lower"), row.get("upper"),
                        row["metric_id"])
        attempt = attempts[row["attempt_id"]]
        signature, obs = _classify(row, slots[attempt["slot_id"]], attempt, plan, checks[row["attempt_id"]], conflicted)
        reasons = invalid.get((row["attempt_id"], row["metric_id"]))
        if reasons:
            obs["eligibility"] = "ineligible"
            obs["exclusions"].extend(reasons)
        yield signature, obs
