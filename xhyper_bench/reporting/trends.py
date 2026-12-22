"""把同一指标的计划格按执行顺序与实际条件对齐。

先按冻结的工作量及指标口径建立计划顺序，再按实测条件、时钟与窗口分组。
缺测格只归入一个组，无法确定所属组时单独列出。相邻差值要求同一变体在
前后两次计划中都有同组有效读数，防止跨越失败、缺测或条件变化。
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
from pathlib import Path

from ..export.reader import latest_snapshots
from ..files import digest, encoded
from .analysis import ANALYSIS_RULES_VERSION, experiment_kind, extract_extension_drifts, resolve_references
from .coverage import first_attempt_coverage, snapshot_status
from .estimators import summarize_group
from .numeric import difference, relative_change
from .observations import UNIT_ALIASES, _first_not_none, classify_observations

_NON_EXECUTION_EVENTS = frozenset({"frozen", "plan_frozen", "registered", "extension_drift"})


def _parse_utc(ts):
    """将 ISO-8601 时间戳解析为 UTC datetime；无法解析时返回 None。"""
    if not isinstance(ts, str) or not ts.strip():
        return None
    text = ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _plan_timestamp(snapshot):
    """提取计划的 UTC 执行时间，优先取最新执行/回执事件时间，其次最新事件或显式计划时间。"""
    events = sorted(snapshot.get("events") or [], key=lambda e: e.get("event_seq", 0))
    latest_exec = None
    latest_any = None
    for event in events:
        raw = event.get("observed_at")
        dt = _parse_utc(raw)
        if dt is None:
            continue
        latest_any = (dt, raw)
        if event.get("kind") not in _NON_EXECUTION_EVENTS:
            latest_exec = (dt, raw)
    if latest_exec is not None:
        return latest_exec
    if latest_any is not None:
        return latest_any
    for container in (snapshot, snapshot.get("plan") or {}):
        raw = container.get("observed_at")
        dt = _parse_utc(raw)
        if dt is not None:
            return dt, raw
    return None, None


def _plan_sort_key(item):
    """按 UTC 时间戳升序排列，缺失时间戳的计划排在末尾。"""
    pid, (snap, _path) = item
    dt, _ = _plan_timestamp(snap)
    if dt is None:
        return (1, datetime.max.replace(tzinfo=timezone.utc), pid)
    return (0, dt, pid)


def _slot_instance_id(slot):
    """解析计划格的有效实例标识，显式 None 或空串时回退 case_id。"""
    return slot.get("instance_id") or slot.get("case_id")


def _execution_scope(plan, slot):
    """冻结可比的执行条件。版本对照锁定参考产物，候选版本留在各趋势点上。"""
    scope = {
        "target_id": slot.get("target_id"),
        "executor_sha256": slot.get("executor_sha256"),
        "adapter_protocol": slot.get("adapter_protocol", plan.get("adapter_protocol")),
        "stage_timeouts": slot.get("stage_timeouts", {}),
        "extensions_sha256": digest(encoded(plan.get("extensions", []))),
        "scenario_sha256": plan.get("scenario_sha256"),
        "experiment_kind": experiment_kind(plan),
        "pairing": plan.get("pairing"),
    }
    if scope["experiment_kind"] != "generic":
        reference = plan["variants"].get("reference", {}).get("artifact", {})
        scope["reference_sha256"] = reference.get("sha256")
        scope["reference_commits"] = reference.get("commits", {})
        if not scope["executor_sha256"] or not scope["reference_sha256"] or scope["experiment_kind"] == "unknown":
            # 历史 QEMU 快照只能在各自的计划中展示，不能把两次身份未知当作身份相同。
            scope["unverified_plan_id"] = plan.get("plan_id")
    return scope


def _planned_key(plan, slot, metric_id, definition):
    """从计划格还原可在测量前确定的分组字段，缺测格与采样格使用同一份定义。"""
    definition = definition if isinstance(definition, dict) else {}
    raw_unit = _first_not_none(
        definition.get("independent_unit"),
        slot.get("independent_unit"),
        plan.get("independent_unit"),
    )
    unit_kind = UNIT_ALIASES.get(raw_unit)
    return {
        "scenario": plan.get("scenario"),
        "execution": _execution_scope(plan, slot),
        "variant_conditions": {name: variant["variant_conditions"]
                               for name, variant in plan["variants"].items() if variant.get("variant_conditions")},
        "analysis_set": plan.get("analysis_set", "primary"),
        "observers": plan.get("observers", []),
        "adapter": slot.get("adapter"),
        "roles": slot.get("roles"),
        "case_id": slot.get("case_id"),
        "case_version": slot.get("case_version"),
        "case_sha256": slot.get("case_sha256"),
        "parameters": slot.get("parameters"),
        "timeout_s": slot.get("timeout_s"),
        "metric_id": metric_id,
        "window": definition.get("window"),
        "start_event": definition.get("start_event"),
        "end_event": definition.get("end_event"),
        "required_conditions": sorted(definition.get("required_conditions", [])),
        "required_components": sorted(definition["required_components"]) if "required_components" in definition else None,
        "allowed_observation_kinds": (sorted(definition["allowed_observation_kinds"])
                                      if "allowed_observation_kinds" in definition else None),
        "role": definition.get("role"),
        "metric_version": definition.get("metric_version", definition.get("version")),
        "unit": definition.get("unit"),
        "independent_unit": unit_kind or raw_unit,
        "direction": definition.get("direction"),
        "ratio_scale": definition.get("ratio_scale") is True,
        "within_run_aggregation": definition.get("within_run_aggregation", "median"),
        "within_unit_aggregation": definition.get("within_unit_aggregation", "median"),
    }


@dataclass
class _Plan:
    """快照的公共信息只计算一次，所有变体和指标共用。"""

    plan_id: str
    order: int
    path: Path
    definition: dict
    attempts: dict
    status: dict
    timestamp: datetime | None
    observed_at: str | None
    drifts: list


@dataclass
class _SlotMetric:
    """冻结的一个计划格及其某项指标的授权首试观测。"""

    plan: _Plan
    slot: dict
    observations: list
    execution: bytes

    @property
    def identity(self):
        return self.plan.plan_id, self.slot["variant_id"]


@dataclass
class _Samples:
    """同一条件、同一计划和同一变体下的读数及其分母。"""

    slots: dict = field(default_factory=dict)
    rows: list = field(default_factory=list)
    missing: list = field(default_factory=list)


def _index_plans(ordered):
    """按计划格左连接首试指标。即使只有重试读数，也要保留首试缺测。"""
    summaries, drifts = {}, {}
    by_key = defaultdict(list)
    for order, (pid, (snap, path)) in enumerate(ordered):
        attempts = defaultdict(list)
        for attempt in snap["attempts"]:
            attempts[attempt["slot_id"]].append(attempt)
        plan = _Plan(pid, order, path, snap["plan"], attempts, snapshot_status(snap),
                     *_plan_timestamp(snap), extract_extension_drifts(snap))
        first, unstarted = first_attempt_coverage(snap["slots"], attempts)
        summaries[pid] = {**plan.status, "first_attempt": first, "unstarted_slots": unstarted}
        if plan.drifts:
            drifts[pid] = plan.drifts

        observed = defaultdict(list)
        for signature, row in classify_observations(snap, path):
            if "outside_authorized_first_attempts" not in row["exclusions"]:
                observed[row["slot_id"], row["metric_id"]].append((signature, row))
        protocols = {op["slot_id"]: op["adapter_protocol"] for op in snap.get("operations", [])
                     if op.get("issued") and op.get("adapter_protocol")}
        for slot in snap["slots"]:
            for metric_id, definition in slot.get("metrics", {}).items():
                key = _planned_key(plan.definition, slot, metric_id, definition)
                rows = observed[slot["slot_id"], metric_id]
                execution = key.pop("execution")
                if slot["slot_id"] in protocols:
                    execution["issued_protocol"] = protocols[slot["slot_id"]]
                if plan.drifts and execution["experiment_kind"] != "generic":
                    execution["unverified_plan_id"] = pid
                by_key[encoded(key)].append(_SlotMetric(plan, slot, rows, encoded(execution)))
    return summaries, drifts, by_key


def _split_instances(records):
    """任一计划内有多个同口径实例时，所有计划都按实例分开。"""
    per_plan = defaultdict(set)
    instances = defaultdict(list)
    for item in records:
        instance = _slot_instance_id(item.slot)
        per_plan[item.plan.plan_id].add(instance)
        instances[instance].append(item)
    if any(len(ids) > 1 for ids in per_plan.values()):
        for instance in sorted(instances):
            yield instances[instance]
    else:
        yield records


def _group_by_conditions(records):
    """只将缺测格分配给可唯一确定的序列，未能归属的格单独列出。"""
    groups = defaultdict(lambda: defaultdict(_Samples))
    by_variant = defaultdict(set)
    missing = []
    for item in records:
        if not item.observations:
            missing.append(item)
            continue
        for signature, row in item.observations:
            key = encoded({name: signature[name] for name in ("actual_conditions", "clock_type", "window", "role")})
            sample = groups[key][item.identity]
            sample.slots[item.slot["slot_id"]] = item.slot
            sample.rows.append(row)
            by_variant[item.slot["variant_id"]].add(key)

    observed_keys = set(groups)
    no_metrics = encoded({"actual_conditions": {}, "clock_type": "", "no_metrics": True})
    for item in missing:
        candidates = by_variant[item.slot["variant_id"]] or observed_keys
        key = next(iter(candidates)) if len(candidates) == 1 else no_metrics
        sample = groups[key][item.identity]
        sample.slots[item.slot["slot_id"]] = item.slot
        sample.missing.append(item.slot)
    return groups


def _point(plan, variant, signature, samples):
    slots = list(samples.slots.values())
    first, unstarted = first_attempt_coverage(slots, plan.attempts)
    missing, _ = first_attempt_coverage(samples.missing, plan.attempts)
    # 尚未执行的取消格仍属未启动。只有确实发生过且已判定未完成的首试才记采集前失败。
    failed = any(
        attempt["authorized"] and attempt["attempt_no"] == 1 and not attempt["completed"]
        and attempt.get("observation_end") not in (None, "observer_lost")
        for slot in samples.missing for attempt in plan.attempts[slot["slot_id"]]
    )
    definition = slots[0]["metrics"][signature["metric_id"]]
    summary = summarize_group({**signature, "metric_definition": definition}, samples.rows,
                              [variant], plan.definition["pairing"], reference=None)
    stats = summary["variants"][variant]
    artifact = plan.definition["variants"].get(variant, {}).get("artifact", {})
    targets = {r["actual_target_id"] for r in samples.rows if not r["exclusions"] and r.get("actual_target_id")}
    if not targets:
        targets = {a["actual_target_id"] for slot in slots for a in plan.attempts[slot["slot_id"]]
                   if a.get("actual_target_id")}
    if not targets:
        targets = {slot["target_id"] for slot in slots if slot.get("target_id")}
    return {
        **plan.status,
        "plan_id": plan.plan_id,
        "observed_at": plan.observed_at,
        "timestamp_missing": plan.timestamp is None,
        "order_seed": plan.definition.get("order_seed"),
        "unverified_execution": "unverified_plan_id" in signature,
        "snapshot": str(plan.path),
        "variant_id": variant,
        "artifact_sha256": artifact.get("sha256"),
        "commits": artifact.get("commits", {}),
        **stats,
        "target_ids": sorted(targets),
        "first_attempt_completed": first["completed"],
        "first_attempt_denominator": first["denominator"],
        "first_attempt_pending": first["pending"],
        "first_attempt_interrupted": first["interrupted"],
        "unstarted_slots": unstarted,
        "missing_metric_slots": len(samples.missing),
        "completed_without_metric": missing["completed"] > 0,
        "failed_before_metrics": failed,
        "pending": first["pending"] > 0,
        "unstarted": unstarted == len(slots),
        "right_censored_count": sum(r["observation_kind"] == "right_censored" for r in samples.rows),
        "competing_event_count": sum(r["observation_kind"] == "competing_event" for r in samples.rows),
        "degraded_conditions": summary["degraded_conditions"],
        "extension_drifts": plan.drifts,
    }


def _value(point):
    """正式差值只能使用最终修订中的点估计。"""
    if (point and point["finalized"] and not point["unverified_execution"]
            and point["median"] and point["median"]["kind"] == "point"):
        return point["median"]["value"]
    return None


def _compare(point, baseline, field, ratio_scale):
    current = _value(point)
    known = current is not None and baseline is not None
    point[f"delta_vs_{field}"] = difference(current, baseline) if known else None
    point[f"relative_vs_{field}_percent"] = relative_change(current, baseline, ratio_scale) if known else None


def _series(signature, samples, schedule, ties, references):
    """沿冻结计划顺序求相邻差值。未归属当前条件组的中间计划也会中断相邻关系。"""
    points, matches, previous = [], [], {}
    for (pid, variant), plan in schedule:
        sample = samples.get((pid, variant))
        if sample is None:
            previous.pop(variant, None)
            continue
        point = _point(plan, variant, signature, sample)
        tied = plan.timestamp is not None and ties[variant, plan.timestamp] > 1
        point["timestamp_tied"] = tied
        ordered = not tied and plan.timestamp is not None
        _compare(point, previous.get(variant) if ordered else None, "previous", signature["ratio_scale"])
        previous[variant] = _value(point) if ordered else None
        if (pid, variant) in references:
            matches.append(point)
        points.append(point)

    ref = next((p for p in matches if _value(p) is not None), matches[0] if matches else None)
    for point in points:
        _compare(point, _value(ref), "reference", signature["ratio_scale"])
    fields = ("plan_id", "variant_id", "artifact_sha256", "revision", "observed_at")
    return {
        "signature": signature,
        "reference_point": {key: ref[key] for key in fields} if ref else None,
        "points": points,
    }


def _aligned_series(definition, records, references):
    """同一冻结口径下先建立计划顺序，再分别估计各条件组。"""
    # records 已按 UTC 执行时间和 plan_id 排序。相同计划中的变体按名称稳定输出。
    plans = {item.identity: item.plan for item in records}
    schedule = sorted(plans.items(), key=lambda entry: (entry[1].order, entry[0][1]))
    ties = Counter((variant, plan.timestamp) for (_, variant), plan in schedule)
    # 先保留完整顺序。机器或执行器从 A 换到 B 再换回 A 时，两个 A 不是相邻测量。
    scopes = defaultdict(list)
    for item in records:
        scopes[item.execution].append(item)
    for execution, subset in sorted(scopes.items()):
        for key, samples in sorted(_group_by_conditions(subset).items()):
            instances = sorted({_slot_instance_id(slot) for s in samples.values() for slot in s.slots.values()})
            instance = next((name for name in instances if name != definition["case_id"]), instances[0])
            signature = {**definition, **json.loads(execution), **json.loads(key),
                         "instance_id": instance, "instance_ids": instances}
            yield _series(signature, samples, schedule, ties, references)


def trend(directories: list[Path], reference: str | None = None) -> dict:
    """按冻结口径与实际条件对齐最新快照，保留所有预期指标的首试覆盖。"""
    if not directories:
        raise ValueError("trend requires at least one snapshot directory")
    snapshots = latest_snapshots(directories)
    ordered = sorted(snapshots.items(), key=_plan_sort_key)
    candidates, ambiguous = resolve_references(snapshots, reference)
    result = {
        "schema_version": 1,
        "analysis_rules_version": ANALYSIS_RULES_VERSION,
        "status": "ambiguous_reference" if ambiguous else "ok",
        "scope": "cross_plan_trend",
        "plans_included": [pid for pid, _ in ordered],
        "reference": reference,
        "reference_candidates": candidates,
        "series": [],
    }
    if ambiguous:
        return result
    references = {(c["plan_id"], c["variant_id"]) for c in candidates}
    plans, drifts, by_key = _index_plans(ordered)
    result.update(plans=plans, extension_drifts=drifts)
    for key, records in sorted(by_key.items()):
        for group in _split_instances(records):
            result["series"].extend(_aligned_series(json.loads(key), group, references))
    return result


def _fmt_num(val, suffix="", signed=False):
    """以自适应定点格式渲染数值，避免 1000.5 与 1004.2 在科学计数法下丢失区分度。"""
    if val is None:
        return "-"
    if type(val) is int:
        prefix = "+" if signed and val > 0 else ""
        return f"{prefix}{val}{suffix}"
    if isinstance(val, float):
        abs_v = abs(val)
        if abs_v == 0:
            text = "0"
        elif abs_v >= 100:
            text = f"{val:.2f}".rstrip("0").rstrip(".")
        elif abs_v >= 1:
            text = f"{val:.3f}".rstrip("0").rstrip(".")
        elif abs_v >= 0.001:
            text = f"{val:.4f}".rstrip("0").rstrip(".")
        else:
            text = f"{val:.3e}"
        if signed and val > 0:
            text = "+" + text
        return f"{text}{suffix}"
    return f"{val}{suffix}"


def _fmt_commits(commits):
    """将提交字典渲染为紧凑的 repo:shortsha 文本。"""
    if not commits:
        return "-"
    return ", ".join(f"{repo}:{str(sha)[:7]}" for repo, sha in sorted(commits.items()))


def _fmt_noise_floor(noise_floor):
    """优先展示相对 IQR 噪声地板，否则回退绝对 IQR。"""
    if not isinstance(noise_floor, dict):
        return "-"
    rel = noise_floor.get("relative_iqr_percent")
    if rel is not None:
        return f"{_fmt_num(rel)}%"
    iqr = noise_floor.get("iqr")
    if iqr is not None:
        return _fmt_num(iqr)
    return "-"


def _fmt_completion(point):
    """渲染首试完成率，并在存在右删失、竞争事件、待定/未启动或采集前失败时附加标记。"""
    done = point.get("first_attempt_completed", 0)
    denom = point.get("first_attempt_denominator", 0)
    base = f"{done}/{denom}"
    tags = []
    if point.get("right_censored_count"):
        tags.append(f"rc={point['right_censored_count']}")
    if point.get("competing_event_count"):
        tags.append(f"ce={point['competing_event_count']}")
    if point.get("pending"):
        tags.append("pending")
    elif point.get("unstarted"):
        tags.append("unstarted")
    if point.get("failed_before_metrics"):
        tags.append("no_metrics")
    if point.get("completed_without_metric"):
        tags.append("missing_metric")
    return f"{base} ({', '.join(tags)})" if tags else base


def format_trend_markdown(report_data: dict) -> str:
    """将跨计划趋势报告渲染为适合 CI / Gerrit 展示的 Markdown 表格。"""
    lines = ["# xhyper-bench 性能趋势汇总", ""]
    lines.append(f"本次分析纳入 {len(report_data.get('plans_included', []))} 份计划。")
    if report_data.get("reference"):
        lines.append(f"本次比较使用参考 `{report_data['reference']}`。")
    if report_data.get("status") == "ambiguous_reference":
        lines.append("参考基线存在歧义，请改用 `plan_id/variant_id` 指定唯一基线。")
        lines.append("")
        return "\n".join(lines).rstrip() + "\n"
    if report_data.get("extension_drifts"):
        drifted = ", ".join(f"`{pid}`" for pid in sorted(report_data["extension_drifts"]))
        lines.append(f"以下计划记录了扩展漂移 {drifted}。")
    if report_data.get("plans"):
        lines.extend(["", "## 计划覆盖率", "",
                      "| 计划 | 修订 | 执行状态 | 结果 | 待清理尝试数 | 首试完成率 |",
                      "| --- | --- | --- | --- | --- | --- |"])
        for pid in report_data["plans_included"]:
            status = report_data["plans"][pid]
            first = status["first_attempt"]
            label = "最终" if status["finalized"] else "暂定"
            lines.append(
                f"| `{pid}` | {status['revision']} | {status['state']} | {label} | "
                f"{status['cleanup_pending_attempts']} | {first['completed']}/{first['denominator']} |"
            )
        if any(status["provisional"] for status in report_data["plans"].values()):
            lines.extend(["", "暂定修订不参与趋势差值计算。统计已经排除待清理的尝试。"])
    series = report_data.get("series", [])
    if not series:
        lines.append("- 无可展示的趋势序列。")
        lines.append("")
        return "\n".join(lines).rstrip() + "\n"
    lines.append("")
    if len({entry["signature"].get("target_id") for entry in series}) > 1:
        lines.extend(["不同目标已拆为独立序列，目标切换会中断相邻比较。", ""])
    for entry in series:
        sig = entry["signature"]
        unit = sig.get("unit") or ""
        direction = sig.get("direction") or "neutral"
        indep = sig.get("independent_unit") or "target"
        lines.append(
            f"## {sig.get('instance_id') or sig.get('case_id')} / {sig.get('metric_id')} "
            f"({unit}, direction={direction}, unit={indep})"
        )
        lines.append("")
        if sig.get("experiment_kind", "generic") != "generic":
            executor = (sig.get("executor_sha256") or "-")[:12]
            anchor = (sig.get("reference_sha256") or "-")[:12]
            lines.extend([f"实验类型为 `{sig['experiment_kind']}`，参考产物为 `{anchor}`，执行器为 `{executor}`。", ""])
        if "unverified_plan_id" in sig:
            lines.extend(["执行身份未核实或存在扩展漂移，仅展示描述统计。", ""])
        if sig.get("no_metrics"):
            lines.extend(["本组缺少可归属的测量条件。", ""])
        elif sig.get("actual_conditions"):
            conditions = json.dumps(sig["actual_conditions"], ensure_ascii=False, sort_keys=True)
            lines.extend([f"本组实测条件为 `{conditions}`。", ""])
        target_sets = {tuple(p.get("target_ids") or []) for p in entry["points"] if p.get("target_ids")}
        if len(target_sets) > 1:
            lines.append("本序列跨计划存在目标切换，请注意板间硬件差异。")
            lines.append("")
        lines.append(
            "| 计划 | 变体 | 目标 | 产物前 8 位 | 提交 | 中位数 | IQR | 噪声地板 | 独立单元(目标) | 组内首试完成率 | 较上一版 | 较参考版 |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for p in entry["points"]:
            sha = (p.get("artifact_sha256") or "-")[:8]
            targets_s = ", ".join(p.get("target_ids") or []) or "-"
            med = p["median"]
            if med is None:
                med_s = "-"
            elif med["kind"] == "point":
                med_s = f"{_fmt_num(med['value'])} {unit}".strip()
            else:
                med_s = f"[{_fmt_num(med['lower'])}, {_fmt_num(med['upper'])}] {unit}".strip()
            prev_s = _fmt_num(p["delta_vs_previous"], signed=True)
            if p["relative_vs_previous_percent"] is not None:
                prev_s += f" ({p['relative_vs_previous_percent']:+.2f}%)"
            ref_s = _fmt_num(p["delta_vs_reference"], signed=True)
            if p["relative_vs_reference_percent"] is not None:
                ref_s += f" ({p['relative_vs_reference_percent']:+.2f}%)"
            units_s = f"{p['independent_units']} {p.get('independent_unit') or indep} ({p['distinct_targets']})"
            lines.append(
                f"| `{p['plan_id']}` | `{p['variant_id']}` | {targets_s} | `{sha}` | {_fmt_commits(p.get('commits'))} | "
                f"{med_s} | {_fmt_num(p['iqr'])} | {_fmt_noise_floor(p.get('noise_floor'))} | "
                f"{units_s} | {_fmt_completion(p)} | {prev_s} | {ref_s} |"
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
