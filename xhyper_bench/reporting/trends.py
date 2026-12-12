"""跨计划、跨提交的性能趋势汇总与 CI Markdown 报告生成。

从多个已校验的导出快照目录中预扫全部冻结计划格并按语义签名对齐同一场景、同一适配器、
同一用例参数和同一指标的各版中位数、波动区间与完成率：任一计划内同核心语义出现多个
instance_id 时，所有计划一致按 instance_id 拆轨（确保每条序列内 (plan_id, variant_id)
至多一点且永不跨实例求差）；按真实 UTC 时间顺序在各自变体轨道内计算相邻变化（任一相邻点
缺失时间戳或时间戳打平时不计算 delta_vs_previous）及相对参考版本的差值；区分待定/未启动格
与采集前崩溃（failed_before_metrics），不向无关条件组注入幽灵失败点，并输出可直接贴入
Gerrit 或 CI 摘要的 Markdown 表格。
"""
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path

from ..export.reader import latest_snapshots
from ..files import encoded
from .analysis import extract_extension_drifts
from .coverage import _pending, summarize_coverage
from .estimators import summarize_group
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
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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


def _trend_key(signature, *, include_instance=False):
    """构造跨计划趋势的语义对齐键（保留语义核心字段，同计划撞键时按 instance_id 拆分）。"""
    metric_def = signature.get("metric_definition") or {}
    key = {
        "scenario": signature.get("scenario"),
        "analysis_set": signature.get("analysis_set"),
        "observers": signature.get("observers"),
        "actual_conditions": signature.get("actual_conditions"),
        "adapter": signature.get("adapter"),
        "roles": signature.get("roles"),
        "case_id": signature.get("case_id"),
        "case_version": signature.get("case_version"),
        "case_sha256": signature.get("case_sha256"),
        "parameters": signature.get("parameters"),
        "timeout_s": signature.get("timeout_s"),
        "metric_id": signature.get("metric_id"),
        "metric_version": signature.get("metric_version"),
        "window": signature.get("window"),
        "role": signature.get("role"),
        "unit": signature.get("unit"),
        "clock_type": signature.get("clock_type"),
        "independent_unit": signature.get("independent_unit"),
        "direction": metric_def.get("direction"),
        "ratio_scale": metric_def.get("ratio_scale") is True,
        "within_run_aggregation": metric_def.get("within_run_aggregation", "median"),
        "within_unit_aggregation": metric_def.get("within_unit_aggregation", "median"),
    }
    if include_instance:
        key["instance_id"] = signature.get("instance_id") or signature.get("case_id")
    return key


def _core_semantic_key(tkey):
    """提取剥离 actual_conditions/clock_type/window/role 后的核心语义键，用于对齐采集前失败计划。"""
    return {
        k: tkey.get(k) for k in (
            "scenario", "analysis_set", "observers", "adapter", "roles",
            "case_id", "case_version", "case_sha256", "parameters", "timeout_s",
            "metric_id", "metric_version", "unit", "independent_unit",
            "direction", "ratio_scale",
            "within_run_aggregation", "within_unit_aggregation",
        )
    }


def _slot_instance_id(slot):
    """解析计划格的有效实例标识，显式 None 或空串时回退 case_id。"""
    return slot.get("instance_id") or slot.get("case_id")


def _core_semantic_key_from_slot(plan, slot, metric_id, definition):
    """直接从冻结计划格与预期指标定义构造与 _core_semantic_key 一致的核心语义键。"""
    definition = definition if isinstance(definition, dict) else {}
    raw_unit = _first_not_none(
        definition.get("independent_unit"),
        slot.get("independent_unit"),
        plan.get("independent_unit"),
    )
    unit_kind = UNIT_ALIASES.get(raw_unit)
    return {
        "scenario": plan.get("scenario"),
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
        "metric_version": definition.get("metric_version", definition.get("version")),
        "unit": definition.get("unit"),
        "independent_unit": unit_kind or raw_unit,
        "direction": definition.get("direction"),
        "ratio_scale": definition.get("ratio_scale") is True,
        "within_run_aggregation": definition.get("within_run_aggregation", "median"),
        "within_unit_aggregation": definition.get("within_unit_aggregation", "median"),
    }


def _matches_reference_binding(plan_id, variant_id, sha, reference):
    """按 variant_id、plan_id/variant_id 或 artifact_sha256 前缀匹配计划变体。"""
    if not reference:
        return False
    if reference in (variant_id, f"{plan_id}/{variant_id}"):
        return True
    return bool(sha and len(reference) >= 7 and sha.lower().startswith(reference.lower()))


def _matches_reference(point, reference):
    """按 variant_id、plan_id/variant_id 或 artifact_sha256 前缀匹配参考点。"""
    return _matches_reference_binding(
        point["plan_id"], point["variant_id"], point.get("artifact_sha256"), reference,
    )


def _slot_attempt_stats(slots, attempts_by_slot):
    """统计指定计划格集合的首试完成数、分母、待定数、未启动数与采集前失败格数。"""
    completed = pending = unstarted = failed = 0
    for slot in slots:
        slot_attempts = attempts_by_slot[slot["slot_id"]]
        authorized = [a for a in slot_attempts if a["authorized"]]
        first = next((a for a in authorized if a["attempt_no"] == 1), None)
        can_run = slot.get("state") not in ("cancelled", "completed", "exhausted", "skipped")
        is_done = bool(first and first["completed"] is True)
        is_pending = _pending(first) if first is not None else (not slot_attempts and can_run)
        is_unstarted = not slot_attempts
        if is_done:
            completed += 1
        if is_pending:
            pending += 1
        if is_unstarted:
            unstarted += 1
        if not is_pending and (bool(slot_attempts) or slot.get("state") in ("completed", "exhausted")):
            failed += 1
    return completed, len(slots), pending, unstarted, failed


def _slot_completion_for_series(
    snap, attempts_by_slot, variant_coverage, variant_id, sig, *, match_instance=False,
):
    """计算指定变体在当前指标语义对应计划格上的首试完成数、分母、待定数与未启动数。"""
    sig_params = encoded(sig.get("parameters"))
    sig_inst = sig.get("instance_id") or sig.get("case_id")
    matching = [
        slot for slot in snap["slots"]
        if slot.get("variant_id") == variant_id
        and slot.get("case_id") == sig.get("case_id")
        and slot.get("case_version") == sig.get("case_version")
        and slot.get("case_sha256") == sig.get("case_sha256")
        and slot.get("adapter") == sig.get("adapter")
        and slot.get("timeout_s") == sig.get("timeout_s")
        and encoded(slot.get("parameters")) == sig_params
        and sig.get("metric_id") in slot.get("metrics", {})
        and (not match_instance or _slot_instance_id(slot) == sig_inst)
    ]
    if not matching:
        vc_root = variant_coverage.get(variant_id, {})
        vc = vc_root.get("first_attempt", {})
        return vc.get("completed", 0), vc.get("denominator", 0), vc.get("pending", 0), vc_root.get("unstarted_slots", 0)
    completed, denom, pending, unstarted, _ = _slot_attempt_stats(matching, attempts_by_slot)
    return completed, denom, pending, unstarted


def trend(directories: list[Path], reference: str | None = None) -> dict:
    """将多个导出快照按语义分组并按 UTC 时间排列成跨提交趋势报告。

    Args:
        directories: 一个或多个导出快照目录，同计划自动选取最新有效修订。
        reference: 可选参考标识，支持 variant_id、plan_id/variant_id 或产物 SHA-256 前缀。

    Returns:
        包含 schema_version、plans_included、reference、reference_candidates 及按语义分组的
        series 列表字典；若参考名跨多产物产生歧义，返回 status="ambiguous_reference"。

    Raises:
        ValueError: 没有输入快照，指定参考未命中，或快照校验失败。
    """
    if not directories:
        raise ValueError("trend requires at least one snapshot directory")
    snapshots = latest_snapshots(directories)
    ordered = sorted(snapshots.items(), key=_plan_sort_key)

    reference_candidates = []
    if reference:
        for pid, (snap, _) in ordered:
            for name, binding in sorted(snap["plan"]["variants"].items()):
                sha = binding.get("artifact", {}).get("sha256")
                if _matches_reference_binding(pid, name, sha, reference):
                    reference_candidates.append({
                        "plan_id": pid,
                        "variant_id": name,
                        "artifact_sha256": sha,
                    })
        if not reference_candidates:
            raise ValueError(f"unknown reference {reference}")
        identities = {c["artifact_sha256"] for c in reference_candidates}
        if len(reference_candidates) > 1 and (None in identities or len(identities) != 1):
            return {
                "schema_version": 1,
                "analysis_rules_version": 2,
                "status": "ambiguous_reference",
                "scope": "cross_plan_trend",
                "plans_included": [pid for pid, _ in ordered],
                "reference": reference,
                "reference_candidates": reference_candidates,
                "series": [],
            }

    series_map = defaultdict(list)
    meta_map = {}
    instance_ids_map = defaultdict(list)
    plan_drifts_map = {}
    series_by_core = defaultdict(list)
    variants_by_series = defaultdict(set)
    emitted_tracks = set()
    emitted_series_points = set()
    plan_context = {}

    # Pre-scan all plans' frozen slots so multi-instance plans split consistently by instance_id
    # across ALL plans even when partial failures omit metric rows for some instances.
    multi_instance_cores = set()
    for _pid, (snap, _path) in ordered:
        plan = snap["plan"]
        insts_by_core = defaultdict(set)
        for slot in snap["slots"]:
            inst_id = _slot_instance_id(slot)
            for metric_id, definition in slot.get("metrics", {}).items():
                core_bytes = encoded(_core_semantic_key_from_slot(plan, slot, metric_id, definition))
                insts_by_core[core_bytes].add(inst_id)
        for core_bytes, insts in insts_by_core.items():
            if len(insts) > 1:
                multi_instance_cores.add(core_bytes)

    # Pass 1: collect all observed signature groups across plans without injecting ghost points.
    for plan_idx, (pid, (snap, path)) in enumerate(ordered):
        plan = snap["plan"]
        dt, raw_ts = _plan_timestamp(snap)
        drifts = extract_extension_drifts(snap)
        if drifts:
            plan_drifts_map[pid] = drifts
        attempts_by_slot = defaultdict(list)
        for attempt in snap["attempts"]:
            attempts_by_slot[attempt["slot_id"]].append(attempt)
        plan_context[pid] = (plan_idx, dt, raw_ts, drifts, attempts_by_slot, path)

        observations = []
        groups = defaultdict(list)
        for sig, obs in classify_observations(snap):
            groups[encoded(sig)].append(obs)
            observations.append(obs)
        _, variant_coverage = summarize_coverage(snap, observations)

        parsed_groups = [(json.loads(raw_sig), rows) for raw_sig, rows in sorted(groups.items())]
        by_tkey = {}
        for sig, rows in parsed_groups:
            core_bytes = encoded(_core_semantic_key(_trend_key(sig)))
            split_inst = core_bytes in multi_instance_cores
            tkey = _trend_key(sig, include_instance=split_inst)
            tkey_bytes = encoded(tkey)
            if tkey_bytes not in by_tkey:
                by_tkey[tkey_bytes] = (tkey, sig, list(rows), split_inst, core_bytes)
            else:
                by_tkey[tkey_bytes][2].extend(rows)

        for tkey_bytes, (tkey, sig, rows, split_inst, core_bytes) in sorted(by_tkey.items()):
            summary = summarize_group(sig, rows, plan["variants"], plan["pairing"], reference=None)
            inst_id = sig.get("instance_id") or sig.get("case_id")

            if tkey_bytes not in series_by_core[core_bytes]:
                series_by_core[core_bytes].append(tkey_bytes)
            if inst_id and inst_id not in instance_ids_map[tkey_bytes]:
                instance_ids_map[tkey_bytes].append(inst_id)
            if tkey_bytes not in meta_map:
                meta_map[tkey_bytes] = {**tkey, "instance_id": inst_id}
            elif (inst_id and inst_id != sig.get("case_id")
                  and meta_map[tkey_bytes]["instance_id"] == sig.get("case_id")):
                meta_map[tkey_bytes]["instance_id"] = inst_id

            rows_by_variant = defaultdict(list)
            for row in rows:
                rows_by_variant[row["variant_id"]].append(row)

            for variant_id, var_summary in sorted(summary["variants"].items()):
                var_rows = rows_by_variant[variant_id]
                # Only emit points for variants that actually produced rows in this signature group.
                if not var_rows:
                    continue
                emitted_tracks.add((pid, variant_id, core_bytes, inst_id if split_inst else None))
                emitted_tracks.add((pid, variant_id, core_bytes, inst_id))
                emitted_series_points.add((tkey_bytes, pid, variant_id))
                variants_by_series[tkey_bytes].add(variant_id)

                binding = plan["variants"].get(variant_id, {})
                artifact = binding.get("artifact", {})
                first_rows = [
                    r for r in var_rows
                    if "outside_authorized_first_attempts" not in r["exclusions"]
                ]
                rc_count = sum(r["observation_kind"] == "right_censored" for r in first_rows)
                ce_count = sum(r["observation_kind"] == "competing_event" for r in first_rows)
                fa_completed, fa_denom, fa_pending, unstarted_cnt = _slot_completion_for_series(
                    snap, attempts_by_slot, variant_coverage, variant_id, sig, match_instance=split_inst,
                )
                eligible_targets = sorted({
                    r["actual_target_id"] for r in var_rows
                    if not r["exclusions"] and r.get("actual_target_id")
                })
                if not eligible_targets:
                    eligible_targets = sorted({
                        r["actual_target_id"] for r in var_rows if r.get("actual_target_id")
                    })
                if not eligible_targets:
                    eligible_targets = sorted({
                        slot["target_id"] for slot in snap["slots"]
                        if slot.get("variant_id") == variant_id and slot.get("target_id")
                    })
                series_map[tkey_bytes].append({
                    "_plan_order": plan_idx,
                    "_observed_dt": dt,
                    "plan_id": pid,
                    "revision": snap["revision"],
                    "observed_at": raw_ts,
                    "timestamp_missing": dt is None,
                    "snapshot": str(path),
                    "variant_id": variant_id,
                    "artifact_sha256": artifact.get("sha256"),
                    "commits": artifact.get("commits", {}),
                    "median": var_summary["median"],
                    "failed_before_metrics": False,
                    "pending": False,
                    "unstarted": False,
                    "iqr": var_summary["iqr"],
                    "min": var_summary["min"],
                    "max": var_summary["max"],
                    "independent_unit": var_summary["independent_unit"],
                    "independent_units": var_summary["independent_units"],
                    "distinct_targets": var_summary["distinct_targets"],
                    "target_ids": eligible_targets,
                    "noise_floor": var_summary["noise_floor"],
                    "first_attempt_completed": fa_completed,
                    "first_attempt_denominator": fa_denom,
                    "first_attempt_pending": fa_pending,
                    "unstarted_slots": unstarted_cnt,
                    "right_censored_count": rc_count,
                    "competing_event_count": ce_count,
                    "degraded_conditions": summary.get("degraded_conditions", {}),
                    "extension_drifts": drifts,
                })

    # Pass 2: retain expected (variant, metric) slots that produced no metric rows, distinguishing
    # pending / unstarted slots from true failed_before_metrics crashes.
    for pid, (snap, _) in ordered:
        plan = snap["plan"]
        plan_idx, dt, raw_ts, drifts, attempts_by_slot, path = plan_context[pid]
        grouped_expected = defaultdict(list)
        core_objs = {}
        def_objs = {}
        for slot in snap["slots"]:
            variant_id = slot.get("variant_id")
            inst_id = _slot_instance_id(slot)
            for metric_id, definition in sorted(slot.get("metrics", {}).items()):
                core_key = _core_semantic_key_from_slot(plan, slot, metric_id, definition)
                core_bytes = encoded(core_key)
                core_objs[core_bytes] = core_key
                def_objs[(core_bytes, inst_id)] = definition if isinstance(definition, dict) else {}
                eff_inst = inst_id if core_bytes in multi_instance_cores else None
                grouped_expected[(variant_id, core_bytes, eff_inst)].append(slot)

        for (variant_id, core_bytes, eff_inst), group_slots in sorted(grouped_expected.items()):
            if (pid, variant_id, core_bytes, eff_inst) in emitted_tracks:
                continue
            if eff_inst is None and any(
                (pid, variant_id, core_bytes, _slot_instance_id(s)) in emitted_tracks for s in group_slots
            ):
                continue

            core_key = core_objs[core_bytes]
            inst_id = eff_inst or _slot_instance_id(group_slots[0])
            definition = def_objs.get((core_bytes, inst_id), {})
            candidates = list(series_by_core.get(core_bytes, []))
            if eff_inst is not None:
                candidates = [tb for tb in candidates if meta_map[tb].get("instance_id") == eff_inst]

            target_tkey_bytes = None
            if len(candidates) == 1:
                target_tkey_bytes = candidates[0]
            elif len(candidates) > 1:
                var_matches = [tb for tb in candidates if variant_id in variants_by_series[tb]]
                if len(var_matches) == 1:
                    target_tkey_bytes = var_matches[0]

            if target_tkey_bytes is None:
                no_metrics_tkey = {
                    **core_key,
                    "actual_conditions": {},
                    "window": definition.get("window"),
                    "role": definition.get("role"),
                    "clock_type": "",
                    "no_metrics": True,
                }
                if eff_inst is not None:
                    no_metrics_tkey["instance_id"] = eff_inst
                target_tkey_bytes = encoded(no_metrics_tkey)
                if target_tkey_bytes not in meta_map:
                    meta_map[target_tkey_bytes] = {**no_metrics_tkey, "instance_id": inst_id}
                if target_tkey_bytes not in series_by_core[core_bytes]:
                    series_by_core[core_bytes].append(target_tkey_bytes)

            if (target_tkey_bytes, pid, variant_id) in emitted_series_points:
                continue
            emitted_series_points.add((target_tkey_bytes, pid, variant_id))

            if inst_id and inst_id not in instance_ids_map[target_tkey_bytes]:
                instance_ids_map[target_tkey_bytes].append(inst_id)
            variants_by_series[target_tkey_bytes].add(variant_id)

            binding = plan["variants"].get(variant_id, {})
            artifact = binding.get("artifact", {})
            fa_completed, fa_denom, fa_pending, unstarted_cnt, failed_cnt = _slot_attempt_stats(
                group_slots, attempts_by_slot,
            )
            is_failed_before_metrics = failed_cnt > 0
            is_pending = (not is_failed_before_metrics) and (fa_pending > 0)
            is_unstarted = (not is_failed_before_metrics) and (unstarted_cnt == fa_denom)
            targets = sorted({
                a["actual_target_id"]
                for s in group_slots
                for a in attempts_by_slot[s["slot_id"]]
                if a.get("actual_target_id")
            })
            if not targets:
                targets = sorted({s["target_id"] for s in group_slots if s.get("target_id")})
            series_map[target_tkey_bytes].append({
                "_plan_order": plan_idx,
                "_observed_dt": dt,
                "plan_id": pid,
                "revision": snap["revision"],
                "observed_at": raw_ts,
                "timestamp_missing": dt is None,
                "snapshot": str(path),
                "variant_id": variant_id,
                "artifact_sha256": artifact.get("sha256"),
                "commits": artifact.get("commits", {}),
                "median": None,
                "failed_before_metrics": is_failed_before_metrics,
                "pending": is_pending,
                "unstarted": is_unstarted,
                "iqr": None,
                "min": None,
                "max": None,
                "independent_unit": core_key["independent_unit"],
                "independent_units": 0,
                "distinct_targets": 0,
                "target_ids": targets,
                "noise_floor": None,
                "first_attempt_completed": fa_completed,
                "first_attempt_denominator": fa_denom,
                "first_attempt_pending": fa_pending,
                "unstarted_slots": unstarted_cnt,
                "right_censored_count": 0,
                "competing_event_count": 0,
                "degraded_conditions": {},
                "extension_drifts": drifts,
            })

    groups_out = []
    for tkey_bytes in sorted(series_map):
        meta = {**meta_map[tkey_bytes], "instance_ids": instance_ids_map[tkey_bytes]}
        points = sorted(series_map[tkey_bytes], key=lambda p: (p["_plan_order"], p["variant_id"]))
        ratio_scale = meta["ratio_scale"]
        ref_point = None
        if reference:
            matching_refs = [p for p in points if _matches_reference(p, reference)]
            ref_point = next(
                (p for p in matching_refs if p["median"] is not None and p["median"]["kind"] == "point"),
                matching_refs[0] if matching_refs else None,
            )
        ref_val = (
            ref_point["median"]["value"]
            if ref_point and ref_point["median"] is not None and ref_point["median"]["kind"] == "point"
            else None
        )
        dt_counts = defaultdict(int)
        for p in points:
            if p["_observed_dt"] is not None:
                dt_counts[(p["variant_id"], p["_observed_dt"])] += 1
        prev_by_variant = {}
        enriched = []
        for point in points:
            item = {k: v for k, v in point.items() if not k.startswith("_")}
            vid = point["variant_id"]
            cur_dt = point["_observed_dt"]
            cur_ts_missing = point["timestamp_missing"]
            cur_ts_tied = cur_dt is not None and dt_counts[(vid, cur_dt)] > 1
            item["timestamp_tied"] = cur_ts_tied
            prev = prev_by_variant.get(vid)
            med = point["median"]
            cur = med["value"] if med is not None and med["kind"] == "point" else None
            can_delta_prev = (
                cur is not None
                and prev is not None
                and prev[0] is not None
                and not cur_ts_missing
                and not prev[2]
                and not cur_ts_tied
                and not prev[3]
                and cur_dt > prev[1]
            )
            if can_delta_prev:
                prev_val = prev[0]
                item["delta_vs_previous"] = cur - prev_val
                item["relative_vs_previous_percent"] = (
                    (cur / prev_val - 1) * 100 if ratio_scale and prev_val > 0 else None
                )
            else:
                item["delta_vs_previous"] = None
                item["relative_vs_previous_percent"] = None
            if cur is not None and ref_val is not None:
                item["delta_vs_reference"] = cur - ref_val
                item["relative_vs_reference_percent"] = (
                    (cur / ref_val - 1) * 100 if ratio_scale and ref_val > 0 else None
                )
            else:
                item["delta_vs_reference"] = None
                item["relative_vs_reference_percent"] = None
            # Reset previous value across interval or failed (None) points so deltas never jump across gaps.
            prev_by_variant[vid] = (cur, cur_dt, cur_ts_missing, cur_ts_tied)
            enriched.append(item)
        groups_out.append({
            "signature": meta,
            "reference_point": (
                {"plan_id": ref_point["plan_id"], "variant_id": ref_point["variant_id"],
                 "artifact_sha256": ref_point["artifact_sha256"]}
                if ref_point else None
            ),
            "points": enriched,
        })

    return {
        "schema_version": 1,
        "analysis_rules_version": 2,
        "status": "ok",
        "scope": "cross_plan_trend",
        "plans_included": [pid for pid, _ in ordered],
        "reference": reference,
        "reference_candidates": reference_candidates,
        "extension_drifts": plan_drifts_map,
        "series": groups_out,
    }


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
    if point.get("pending") and not tags:
        tags.append("pending")
    elif point.get("unstarted") and not tags:
        tags.append("unstarted")
    elif point.get("failed_before_metrics") and not tags:
        tags.append("no_metrics")
    return f"{base} ({', '.join(tags)})" if tags else base


def format_trend_markdown(report_data: dict) -> str:
    """将跨计划趋势报告渲染为适合 CI / Gerrit 展示的 Markdown 表格。"""
    lines = ["# xhyper-bench 性能趋势汇总", ""]
    lines.append(f"- 纳入计划数：{len(report_data.get('plans_included', []))}")
    if report_data.get("reference"):
        lines.append(f"- 参考基线：`{report_data['reference']}`")
    if report_data.get("status") == "ambiguous_reference":
        lines.append("- 状态：参考基线存在歧义，请改用 `plan_id/variant_id` 指定唯一基线。")
        lines.append("")
        return "\n".join(lines).rstrip() + "\n"
    if report_data.get("extension_drifts"):
        drifted = ", ".join(f"`{pid}`" for pid in sorted(report_data["extension_drifts"]))
        lines.append(f"- 扩展漂移提醒：{drifted}")
    series = report_data.get("series", [])
    if not series:
        lines.append("- 无可展示的趋势序列。")
        lines.append("")
        return "\n".join(lines).rstrip() + "\n"
    lines.append("")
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
        target_sets = {tuple(p.get("target_ids") or []) for p in entry["points"] if p.get("target_ids")}
        if len(target_sets) > 1:
            lines.append("- 注意：本序列跨计划存在目标切换，请注意板间硬件差异。")
            lines.append("")
        lines.append(
            "| 计划 | 变体 | 目标 | 产物前 8 位 | 提交 | 中位数 | IQR | 噪声地板 | 独立单元(目标) | 完成率 | 较上一版 | 较参考版 |"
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
