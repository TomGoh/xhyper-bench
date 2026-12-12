"""在同一比较签名内按声明的层次化独立单元汇总读数并估算变体间效应。

支持四种顶层独立重复单元：target（跨机器）、block（区组）、host_boot（独立 Host 启动）、
guest_instance（独立 Guest 实例）。采用确定性多层非参数自助法（Hierarchical Bootstrap，
参考 Kalibera & Jones）与精确二项符号区间估计不确定度：
- 配对模式在独立单元数 n >= 6 时报告 bootstrap_95pct_interval 与精确 sign_95pct_interval；
  当 3 <= n <= 5 时仅报告 exploratory_bootstrap_interval 与 nominal_coverage_warning="small_sample_under_coverage"；
- 独立模式在双组均 >= 7（精确双侧 97.5% 符号区间存在的门槛）时报告 bootstrap_95pct_interval、
  sign_95pct_interval 与 median_95pct_interval；当 3 <= min(nc, nr) <= 6 时仅报告
  exploratory_bootstrap_interval 与 nominal_coverage_warning="independent_small_sample_under_coverage"，
  绝不将欠覆盖的小样本独立自助区间标为 95% 主区间；
- 当精确符号区间 sign_95pct_interval 可用且无未反映的内层多观测离散冲突时，优先以保守的
  sign_95pct_interval 作为主区间 median_95pct_interval，并同时暴露两种区间及相对区间缺失原因。
报告同时显式标注推断作用域（within_machine / within_observed_devices / across_machines /
within_device_pair_confounded / within_machine_unpaired_order_confounded / unavailable）
及实测波动噪声地板（变体 noise_floor 与配对差值 paired_diff_noise_floor）。
"""
from collections import Counter, defaultdict
import hashlib
import random

from ..files import encoded
from .numeric import difference, interquartile_range, median, percent, percentile, relative_change

BOOTSTRAP_REPLICATES = 2000
MIN_EXPLORATORY_BOOTSTRAP_UNITS = 3
MIN_BOOTSTRAP_95PCT_UNITS = 6
MIN_INDEPENDENT_95PCT_UNITS = 7


def _row_sort_key(row):
    """为同一单元格内的观测行提供稳定排序键，消除 metrics.jsonl 行序影响。"""
    return (row.get("observation_index", 0), row.get("attempt_id") or "")


def _bounds(rows):
    """在一个最小观测单元内分别汇总读数的上下界。"""
    return (median(r["value"] if r["observation_kind"] == "point" else r["lower"] for r in rows),
            median(r["value"] if r["observation_kind"] == "point" else r["upper"] for r in rows))


def _summary(bounds, intervals):
    """将一组端点对汇总为点估计或测量边界。"""
    if not bounds:
        return None
    lower, upper = map(median, zip(*bounds))
    if intervals:
        return {"kind": "measurement_bounds", "lower": lower, "upper": upper}
    return {"kind": "point", "value": lower}


def _spread_stats(unit_points, ratio_scale=True):
    """计算一组顶层独立单元点值的极差、四分位距与经验噪声地板。"""
    if not unit_points:
        return {"min": None, "max": None, "iqr": None, "noise_floor": None}
    ordered = sorted(unit_points)
    med = median(ordered)
    if len(ordered) < 2:
        return {"min": ordered[0], "max": ordered[-1], "iqr": None, "noise_floor": None}
    iqr = interquartile_range(ordered)
    max_dev = max(abs(difference(x, med)) for x in ordered)
    rel_iqr = percent(iqr, med) if ratio_scale and med > 0 else None
    rel_max_dev = percent(max_dev, med) if ratio_scale and med > 0 else None
    return {
        "min": ordered[0],
        "max": ordered[-1],
        "iqr": iqr,
        "noise_floor": {
            "iqr": iqr,
            "max_deviation_from_median": max_dev,
            "relative_iqr_percent": rel_iqr,
            "relative_max_deviation_percent": rel_max_dev,
        },
    }


def _sign_interval(values, alpha):
    """用独立样本的次序统计量构造中位数的保守双侧二项符号区间。"""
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


def _rng(seed_payload):
    """依据规范化输入生成确定性伪随机数生成器，保证离线重复报告得到一致区间。"""
    seed = int(hashlib.sha256(encoded(seed_payload)).hexdigest()[:16], 16)
    return random.Random(seed)


def _resample_inner(values, rng):
    """对同一单元格内的点读数做有放回重采样并取中位数。"""
    k = len(values)
    if k == 1:
        return values[0]
    return median(values[rng.randrange(k)] for _ in range(k))


def _resample_nested_cells(cells, rng):
    """先在独立单元内对单元格有放回重采样，再在单元格内对原始点读数重采样。"""
    m = len(cells)
    if m == 1:
        return _resample_inner(cells[0], rng)
    return median(_resample_inner(cells[rng.randrange(m)], rng) for _ in range(m))


def _bootstrap_paired(unit_pair_cells, ratio_scale, seed_payload):
    """对配对独立单元执行多层分层非参数自助法，保持同区组配对关系与槽内重采样。"""
    n = len(unit_pair_cells)
    if n < MIN_EXPLORATORY_BOOTSTRAP_UNITS:
        return None, None
    rng = _rng(seed_payload)
    diffs, rels = [], []
    all_positive_ref = ratio_scale and all(
        v > 0 for cells in unit_pair_cells for _, r_pts in cells for v in r_pts
    )
    for _ in range(BOOTSTRAP_REPLICATES):
        unit_diffs = []
        unit_rels = []
        for _ in range(n):
            cells = unit_pair_cells[rng.randrange(n)]
            m = len(cells)
            if m == 1:
                c_pts, r_pts = cells[0]
                c_med = _resample_inner(c_pts, rng)
                r_med = _resample_inner(r_pts, rng)
                unit_diffs.append(difference(c_med, r_med))
                if all_positive_ref:
                    unit_rels.append(relative_change(c_med, r_med, True))
            else:
                cell_diffs = []
                cell_rels = []
                for _ in range(m):
                    c_pts, r_pts = cells[rng.randrange(m)]
                    c_med = _resample_inner(c_pts, rng)
                    r_med = _resample_inner(r_pts, rng)
                    cell_diffs.append(difference(c_med, r_med))
                    if all_positive_ref:
                        cell_rels.append(relative_change(c_med, r_med, True))
                unit_diffs.append(median(cell_diffs))
                if all_positive_ref:
                    unit_rels.append(median(cell_rels))
        diffs.append(median(unit_diffs))
        if all_positive_ref:
            rels.append(median(unit_rels))
    diffs.sort()
    diff_ci = [percentile(diffs, 0.025), percentile(diffs, 0.975)]
    rel_ci = None
    if all_positive_ref:
        rels.sort()
        rel_ci = [percentile(rels, 0.025), percentile(rels, 0.975)]
    return diff_ci, rel_ci


def _bootstrap_independent(cand_units, ref_units, ratio_scale, seed_payload):
    """对两组独立单元执行多层分层非参数自助法，返回组中位数差值与相对变化区间。"""
    nc, nr = len(cand_units), len(ref_units)
    if nc < MIN_EXPLORATORY_BOOTSTRAP_UNITS or nr < MIN_EXPLORATORY_BOOTSTRAP_UNITS:
        return None, None
    rng = _rng(seed_payload)
    diffs, rels = [], []
    all_positive_ref = ratio_scale and all(
        v > 0 for cells in ref_units for pts in cells for v in pts
    )
    for _ in range(BOOTSTRAP_REPLICATES):
        c_med = median(_resample_nested_cells(cand_units[rng.randrange(nc)], rng) for _ in range(nc))
        r_med = median(_resample_nested_cells(ref_units[rng.randrange(nr)], rng) for _ in range(nr))
        diffs.append(difference(c_med, r_med))
        if all_positive_ref and r_med > 0:
            rels.append(relative_change(c_med, r_med, True))
    diffs.sort()
    diff_ci = [percentile(diffs, 0.025), percentile(diffs, 0.975)]
    rel_ci = None
    if all_positive_ref and len(rels) == BOOTSTRAP_REPLICATES:
        rels.sort()
        rel_ci = [percentile(rels, 0.025), percentile(rels, 0.975)]
    return diff_ci, rel_ci


def _has_paired_inner_variance(unit_pair_cells):
    """检查配对顶层单元内部是否存在多层观测或区组差值离散。"""
    for cells in unit_pair_cells:
        if len(cells) > 1:
            cell_diffs = {difference(median(c_pts), median(r_pts)) for c_pts, r_pts in cells}
            if len(cell_diffs) > 1:
                return True
        for c_pts, r_pts in cells:
            if len(set(c_pts)) > 1 or len(set(r_pts)) > 1:
                return True
    return False


def _has_independent_inner_variance(units):
    """检查独立组顶层单元内部是否存在多层观测或单元格中位数离散。"""
    for cells in units:
        if len(cells) > 1:
            cell_meds = {median(pts) for pts in cells}
            if len(cell_meds) > 1:
                return True
        for pts in cells:
            if len(set(pts)) > 1:
                return True
    return False


def _select_primary_ci(sign_ci, boot_ci, has_inner_var):
    """当精确符号区间可用时优先采用之；若内层多观测离散令自助法在任一侧更宽，返回保守并集包络。"""
    if sign_ci is not None:
        if has_inner_var and boot_ci is not None and (boot_ci[0] < sign_ci[0] or boot_ci[1] > sign_ci[1]):
            return [min(sign_ci[0], boot_ci[0]), max(sign_ci[1], boot_ci[1])]
        return sign_ci
    return boot_ci


def _paired_scope(unit_kind, distinct_targets):
    """根据独立单元类型与实际目标数标注配对推断的作用域。"""
    if distinct_targets <= 0:
        return "unavailable", False
    if distinct_targets == 1:
        return "within_machine", False
    if unit_kind == "target":
        return "across_machines", False
    return "within_observed_devices", False


def _independent_scope(unit_kind, cand_targets, ref_targets):
    """根据两组不相交实际目标数标注独立比较的作用域及是否存在板间硬件混淆。"""
    if cand_targets <= 0 or ref_targets <= 0:
        return "unavailable", False
    if cand_targets == 1 and ref_targets == 1:
        return "within_device_pair_confounded", True
    if cand_targets > 1 and ref_targets > 1:
        return ("across_machines" if unit_kind == "target" else "within_observed_devices"), False
    return "mixed_target_count_confounded", True


def _relative_interval_reason(rel_ci, *, ratio_scale, has_interval, has_effect, all_positive_ref):
    """在 relative_bootstrap_95pct_interval 为空时给出可定位的缺失原因。"""
    if rel_ci is not None:
        return None
    if not ratio_scale:
        return "ratio_scale_not_declared"
    if has_interval:
        return "interval_observations_present"
    if not has_effect:
        return "no_eligible_effect"
    if not all_positive_ref:
        return "non_positive_reference_sample"
    return "insufficient_independent_units"


def _resolve_paired_top_units(matched_keys, candidate_cells, reference_cells, unit_kind):
    """为已按 (block_id, actual_target_id) 对齐的配对确定顶层独立单元结构化元组键。

    对 host_boot 与 guest_instance，通过并查集将同目标上共享任一启动/实例标识
    （无论同侧复用或跨侧共享）的配对区组合并到同一独立簇，保证独立单元数永不
    超过任一侧真实独立启动/实例数的最小值。内部使用结构化元组避免分隔符歧义。
    """
    if unit_kind == "target":
        return {key: ("target", key[1]) for key in matched_keys}
    if unit_kind not in ("host_boot", "guest_instance"):
        return {key: ("block", key[1], key[0]) for key in matched_keys}

    parent = {key: key for key in matched_keys}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    owner_by_id = {}
    pair_ids = {}
    for key in matched_keys:
        _, target = key
        c_ids = candidate_cells[key][3]
        r_ids = reference_cells[key][3]
        all_ids = sorted(set(c_ids) | set(r_ids))
        pair_ids[key] = all_ids
        for uid in all_ids:
            node = (target, uid)
            if node in owner_by_id:
                union(owner_by_id[node], key)
            else:
                owner_by_id[node] = key

    components = defaultdict(list)
    for key in matched_keys:
        components[find(key)].append(key)

    mapping = {}
    for root, members in components.items():
        target = root[1]
        comp_ids = tuple(sorted({uid for m in members for uid in pair_ids[m]}))
        top_key = (
            (unit_kind, target, comp_ids)
            if comp_ids else (unit_kind, target, (), root[0])
        )
        for m in members:
            mapping[m] = top_key
    return mapping


def _paired(candidate_cells, reference_cells, ratio_scale, unit_kind):
    """先按共同区组和目标做差，再按声明的顶层独立单元汇总并计算区间与噪声地板。"""
    effects, percentages = defaultdict(list), defaultdict(list)
    pair_cells = defaultdict(list)
    member_blocks = defaultdict(list)
    pairs, unpaired = [], []
    targets = set()
    has_interval = False
    has_nonpositive_ref = False
    all_keys = sorted(candidate_cells.keys() | reference_cells.keys())
    matched_keys = []
    for key in all_keys:
        block, target = key
        if key not in candidate_cells or key not in reference_cells:
            unpaired.append({"block_id": block, "actual_target_id": target,
                             "missing": "candidate" if key not in candidate_cells else "reference"})
            continue
        matched_keys.append(key)

    top_unit_map = _resolve_paired_top_units(matched_keys, candidate_cells, reference_cells, unit_kind)
    for key in matched_keys:
        block, target = key
        targets.add(target)
        (cl, cu), ci, c_points, _ = candidate_cells[key]
        (rl, ru), ri, r_points, _ = reference_cells[key]
        has_interval |= ci or ri
        diff = (difference(cl, ru), difference(cu, rl))
        top_unit = top_unit_map[key]
        effects[top_unit].append(diff)
        member_blocks[top_unit].append(block)
        if not (ci or ri):
            pair_cells[top_unit].append((c_points, r_points))
            if rl <= 0:
                has_nonpositive_ref = True
            elif ratio_scale:
                percentages[top_unit].append(relative_change(cl, rl, True))
        pairs.append({"block_id": block, "actual_target_id": target, "difference": _summary([diff], ci or ri)})

    ordered_units = sorted(effects)
    members = []
    for unit in ordered_units:
        member = {"actual_target_id": unit[1], "block_ids": member_blocks[unit]}
        if unit_kind in ("host_boot", "guest_instance"):
            member[f"{unit_kind}_ids"] = list(unit[2])
        members.append(member)
    units = [tuple(map(median, zip(*effects[u]))) for u in ordered_units]
    unit_point_diffs = [v[0] for v in units]
    allow_relative = ratio_scale and (not has_interval) and (not has_nonpositive_ref) and bool(units)
    relative = [median(percentages[u]) for u in ordered_units] if allow_relative else []
    sign_ci = None if has_interval else _sign_interval(unit_point_diffs, 0.05)

    boot_ci = rel_boot_ci = None
    exploratory_ci = exploratory_rel_ci = None
    coverage_warning = None
    ordered_inners = []
    all_positive_ref = False
    if not has_interval:
        ordered_inners = [pair_cells[u] for u in ordered_units]
        all_positive_ref = bool(ordered_inners) and all(
            v > 0 for cells in ordered_inners for _, r_pts in cells for v in r_pts
        )
        raw_boot_ci, raw_rel_boot_ci = _bootstrap_paired(
            ordered_inners, ratio_scale,
            {"mode": "paired", "unit_kind": unit_kind, "pairs": ordered_inners},
        )
        if len(units) >= MIN_BOOTSTRAP_95PCT_UNITS:
            boot_ci, rel_boot_ci = raw_boot_ci, raw_rel_boot_ci
        elif len(units) >= MIN_EXPLORATORY_BOOTSTRAP_UNITS:
            exploratory_ci, exploratory_rel_ci = raw_boot_ci, raw_rel_boot_ci
            coverage_warning = "small_sample_under_coverage"

    rel_interval_reason = _relative_interval_reason(
        rel_boot_ci,
        ratio_scale=ratio_scale,
        has_interval=has_interval,
        has_effect=bool(units),
        all_positive_ref=all_positive_ref,
    )
    primary_ci = _select_primary_ci(sign_ci, boot_ci, _has_paired_inner_variance(ordered_inners))
    scope, confounded = _paired_scope(unit_kind, len(targets))
    paired_noise_floor = _spread_stats([] if has_interval else unit_point_diffs, ratio_scale=False)["noise_floor"]
    return {
        "pairs": pairs,
        "unpaired": unpaired,
        "independent_unit": unit_kind,
        "independent_units": len(units),
        "unit_members": members,
        "distinct_targets": len(targets),
        "inference_scope": scope,
        "device_confounded": confounded,
        "difference": _summary(units, has_interval),
        "relative_percent": median(relative) if allow_relative else None,
        "relative_units": len(relative) if allow_relative else 0,
        "relative_pairs": sum(len(percentages[u]) for u in ordered_units) if allow_relative else 0,
        "relative_rule": "positive_point_reference" if ratio_scale else "ratio_scale_not_declared",
        "paired_diff_noise_floor": paired_noise_floor,
        "sign_95pct_interval": sign_ci,
        "bootstrap_95pct_interval": boot_ci,
        "relative_bootstrap_95pct_interval": rel_boot_ci,
        "relative_interval_reason": rel_interval_reason,
        "exploratory_bootstrap_interval": exploratory_ci,
        "relative_exploratory_bootstrap_interval": exploratory_rel_ci,
        "nominal_coverage_warning": coverage_warning,
        "median_95pct_interval": primary_ci,
    }


def _fold_units(rows_by_unit):
    """按顶层独立单元确定性折叠上下界，并保留各单元格原始内层点读数列表。"""
    unit_bounds = {}
    unit_inners = {}
    has_interval = False
    targets = set()
    for unit_id in sorted(rows_by_unit):
        rows = rows_by_unit[unit_id]
        targets.update(r["actual_target_id"] for r in rows if r.get("actual_target_id"))
        by_cell = defaultdict(list)
        for r in rows:
            by_cell[(r["block_id"], r["actual_target_id"])].append(r)
        cell_bounds = []
        cell_point_lists = []
        for _, cell_rows in sorted(by_cell.items()):
            ordered_rows = sorted(cell_rows, key=_row_sort_key)
            b = _bounds(ordered_rows)
            cell_bounds.append(b)
            if any(r["observation_kind"] == "interval" for r in ordered_rows):
                has_interval = True
            else:
                cell_point_lists.append([r["value"] for r in ordered_rows])
        unit_bounds[unit_id] = tuple(map(median, zip(*cell_bounds)))
        unit_inners[unit_id] = cell_point_lists
    return unit_bounds, unit_inners, has_interval, targets


def _independent(cand_by_unit, ref_by_unit, ratio_scale, unit_kind):
    """对两组独立样本做组中位数差值估计，并在样本支持时计算分层自助法与符号法区间。"""
    c_bounds, c_inners, c_int, c_targets = _fold_units(cand_by_unit)
    r_bounds, r_inners, r_int, r_targets = _fold_units(ref_by_unit)
    intervals = c_int or r_int
    result = {
        "independent_unit": unit_kind,
        "candidate_units": len(c_bounds),
        "reference_units": len(r_bounds),
        "candidate_targets": len(c_targets),
        "reference_targets": len(r_targets),
        "inference_scope": "unavailable",
        "device_confounded": False,
        "difference": None,
        "relative_rule": "positive_point_reference" if ratio_scale else "ratio_scale_not_declared",
        "relative_percent": None,
        "relative_units": None,
        "sign_95pct_interval": None,
        "bootstrap_95pct_interval": None,
        "relative_bootstrap_95pct_interval": None,
        "relative_interval_reason": _relative_interval_reason(
            None, ratio_scale=ratio_scale, has_interval=intervals, has_effect=False, all_positive_ref=False,
        ),
        "exploratory_bootstrap_interval": None,
        "relative_exploratory_bootstrap_interval": None,
        "nominal_coverage_warning": None,
        "median_95pct_interval": None,
    }
    if not c_bounds or not r_bounds:
        return {**result, "reason": "missing_eligible_group"}
    if c_targets & r_targets:
        if unit_kind != "target" and c_targets == r_targets and len(c_targets) == 1:
            if c_bounds.keys() & r_bounds.keys():
                return {**result, "reason": "shared_unit_in_independent_groups"}
            scope, confounded = "within_machine_unpaired_order_confounded", False
        else:
            return {**result, "reason": "shared_target_in_independent_groups"}
    else:
        scope, confounded = _independent_scope(unit_kind, len(c_targets), len(r_targets))

    result["inference_scope"] = scope
    result["device_confounded"] = confounded
    cl, cu = map(median, zip(*c_bounds.values()))
    rl, ru = map(median, zip(*r_bounds.values()))
    result["difference"] = _summary([(difference(cl, ru), difference(cu, rl))], intervals)
    if not intervals:
        result["relative_percent"] = relative_change(cl, rl, ratio_scale)
        if result["relative_percent"] is not None:
            result["relative_units"] = {"candidate": len(c_bounds), "reference": len(r_bounds)}
        ci = _sign_interval([v[0] for v in c_bounds.values()], 0.025)
        ri = _sign_interval([v[0] for v in r_bounds.values()], 0.025)
        sign_ci = [difference(ci[0], ri[1]), difference(ci[1], ri[0])] if (ci and ri) else None
        result["sign_95pct_interval"] = sign_ci
        c_list = [c_inners[k] for k in sorted(c_inners)]
        r_list = [r_inners[k] for k in sorted(r_inners)]
        all_positive_ref = bool(r_list) and all(v > 0 for cells in r_list for pts in cells for v in pts)
        raw_boot_ci, raw_rel_boot_ci = _bootstrap_independent(
            c_list, r_list, ratio_scale,
            {"mode": "independent", "unit_kind": unit_kind, "c": c_list, "r": r_list},
        )
        nc, nr = len(c_bounds), len(r_bounds)
        if nc >= MIN_INDEPENDENT_95PCT_UNITS and nr >= MIN_INDEPENDENT_95PCT_UNITS:
            result["bootstrap_95pct_interval"] = raw_boot_ci
            result["relative_bootstrap_95pct_interval"] = raw_rel_boot_ci
        elif nc >= MIN_EXPLORATORY_BOOTSTRAP_UNITS and nr >= MIN_EXPLORATORY_BOOTSTRAP_UNITS:
            result["exploratory_bootstrap_interval"] = raw_boot_ci
            result["relative_exploratory_bootstrap_interval"] = raw_rel_boot_ci
            result["nominal_coverage_warning"] = "independent_small_sample_under_coverage"
        result["relative_interval_reason"] = _relative_interval_reason(
            result["relative_bootstrap_95pct_interval"],
            ratio_scale=ratio_scale,
            has_interval=False,
            has_effect=True,
            all_positive_ref=all_positive_ref,
        )
        has_inner_var = _has_independent_inner_variance(c_list) or _has_independent_inner_variance(r_list)
        result["median_95pct_interval"] = (
            _select_primary_ci(sign_ci, result["bootstrap_95pct_interval"], has_inner_var)
            if sign_ci is not None else None
        )
    else:
        result["relative_interval_reason"] = _relative_interval_reason(
            None, ratio_scale=ratio_scale, has_interval=True, has_effect=True, all_positive_ref=False,
        )
    return result


def summarize_group(signature, rows, variants, pairing, reference):
    """为一个测量签名计算各变体汇总，并生成指定参考下的比较。

    Args:
        signature: 区分指标和运行语义的字典，含 metric_definition 与 independent_unit。
        rows: 该签名下的所有分类观测。只有 exclusions 为空的行参与数值汇总。
        variants: 计划中的全部变体标识或可按标识迭代的映射。
        pairing: 调用方已验证的配对模式，取 paired 或 independent。
        reference: 本计划中的参考变体标识；None 时只生成变体汇总。

    Returns:
        包含原签名、降级条件映射、全部观测形态计数、逐变体汇总（含 IQR 与噪声地板）
        及候选对参考比较的字典。
    """
    unit_kind = signature.get("independent_unit") or "target"
    definition = signature.get("metric_definition") or {}
    ratio_scale = definition.get("ratio_scale") is True
    id_field = "host_boot_id" if unit_kind == "host_boot" else (
        "guest_instance_id" if unit_kind == "guest_instance" else None
    )

    cells_by_variant = defaultdict(lambda: defaultdict(list))
    units_by_variant = defaultdict(lambda: defaultdict(list))
    degraded_values = defaultdict(dict)
    degraded_by_variant = defaultdict(lambda: defaultdict(dict))
    for row in rows:
        vid = row["variant_id"]
        for k, v in row.get("degraded_conditions", {}).items():
            enc_v = encoded(v)
            degraded_values[k][enc_v] = v
            prev = degraded_by_variant[vid][k].get(enc_v)
            degraded_by_variant[vid][k][enc_v] = (v, (prev[1] + 1) if prev else 1)
        if not row["exclusions"]:
            cells_by_variant[vid][(row["block_id"], row["actual_target_id"])].append(row)
            # 使用原始字段分组，展示用的 replication_unit_id 可能包含分隔符。
            unit = row[id_field] if id_field else row["block_id"] if unit_kind == "block" else None
            units_by_variant[vid][row["actual_target_id"], unit].append(row)

    degraded_conditions = {
        k: [v for _, v in sorted(val_map.items(), key=lambda item: item[0])]
        for k, val_map in sorted(degraded_values.items())
    }
    degraded_conditions_by_variant = {
        vid: {
            k: [{"value": v, "count": cnt} for _, (v, cnt) in sorted(val_map.items(), key=lambda item: item[0])]
            for k, val_map in sorted(kmap.items())
        }
        for vid, kmap in sorted(degraded_by_variant.items())
    }

    paired_cells = {}
    for variant, cell_map in cells_by_variant.items():
        paired_cells[variant] = {}
        for key, m in cell_map.items():
            ordered = sorted(m, key=_row_sort_key)
            unit_ids = sorted({r[id_field] for r in ordered if id_field and r.get(id_field)})
            paired_cells[variant][key] = (
                _bounds(ordered),
                any(r["observation_kind"] == "interval" for r in ordered),
                [r["value"] for r in ordered if r["observation_kind"] == "point"],
                unit_ids,
            )

    summaries, contrasts = {}, {}
    for variant in variants:
        u_bounds, _, has_int, targets = _fold_units(units_by_variant[variant])
        spread = _spread_stats([] if has_int else [v[0] for v in u_bounds.values()], ratio_scale=ratio_scale)
        summaries[variant] = {
            "sample_blocks": len(cells_by_variant[variant]),
            "distinct_targets": len(targets),
            "independent_unit": unit_kind,
            "independent_units": len(u_bounds),
            "median": _summary(list(u_bounds.values()), has_int),
            **spread,
        }
        if reference and variant != reference:
            if pairing == "paired":
                result = _paired(paired_cells.get(variant, {}), paired_cells.get(reference, {}), ratio_scale, unit_kind)
            else:
                result = _independent(units_by_variant[variant], units_by_variant[reference], ratio_scale, unit_kind)
            if result["median_95pct_interval"] is None:
                result["uncertainty_reason"] = "insufficient_independent_point_units_or_no_eligible_effect"
            contrasts[variant] = result
    return {
        "signature": signature,
        "degraded_conditions": degraded_conditions,
        "degraded_conditions_by_variant": degraded_conditions_by_variant,
        "observation_counts": dict(Counter(r["observation_kind"] for r in rows)),
        "variants": summaries,
        "comparisons": contrasts,
    }
