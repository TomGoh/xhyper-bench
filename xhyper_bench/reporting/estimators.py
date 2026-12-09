"""在同一比较签名内汇总多次读数、区组和真实目标，计算变体间效果。

内层先取各单元上下界的中位数。配对比较保留同区组同目标的差值；
独立比较合并各目标的重复读数后求组中位数之差。测量边界、点估计、
跨目标的抽样不确定性分别表达。
"""
from collections import Counter, defaultdict
from statistics import median


def _bounds(rows):
    """在一个变体、区组与目标组合内分别汇总读数的上下界。

    Args:
        rows: 至少一条可纳入的点或区间观测，每行对应同一签名及同一组合。

    Returns:
        (下界中位数, 上界中位数)。点值同时充当两个端点，重复读数合并成一个单元。
    """
    return (median(r["value"] if r["observation_kind"] == "point" else r["lower"] for r in rows),
            median(r["value"] if r["observation_kind"] == "point" else r["upper"] for r in rows))


def _summary(bounds, intervals):
    """将一组端点对汇总为点估计或测量边界。

    Args:
        bounds: 各单元的 (下界, 上界) 序列。
        intervals: 至少一个参与值来自区间观测时为 True。

    Returns:
        空输入返回 None；否则分别对端点取中位数，返回 point 或 measurement_bounds 字典。
    """
    if not bounds:
        return None
    lower, upper = map(median, zip(*bounds))
    if intervals:
        return {"kind": "measurement_bounds", "lower": lower, "upper": upper}
    return {"kind": "point", "value": lower}


def _interval(values, alpha):
    """用独立样本的次序统计量构造中位数的保守双侧符号区间。

    Args:
        values: 每个独立目标贡献的一个点值或点差。
        alpha: 允许的双侧尾概率。配对差值取 0.05，独立组的单组区间取 0.025。

    Returns:
        二项分布两侧尾概率之和不超过 alpha 的最内侧一对样本次序统计量；
        样本数不足以给出有限端点时返回 None。
    """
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


def _ratio(c, r, allowed):
    """在允许报告相对量时计算相对参考的百分比变化。

    Args:
        c: 候选点值或候选组汇总值。
        r: 参考点值或参考组汇总值。
        allowed: 指标和观测形态是否允许计算百分比。

    Returns:
        allowed 为真且 r 大于零时返回 (c / r - 1) × 100，否则返回 None。
    """
    return (c / r - 1) * 100 if allowed and r > 0 else None


def _paired(candidate, reference, ratio_scale):
    """先按共同区组和目标做差，再把目标作为独立单元汇总。

    Args:
        candidate: 候选单元映射，键为 (block_id, actual_target_id)，值为 (端点对, 是否含区间)。
        reference: 使用相同键和值结构的参考单元映射。
        ratio_scale: 指标是否显式声明可以比较比例。

    Returns:
        逐对差值、未配对项、参与目标数、按目标汇总的差值和可用的百分比、
        中位差的 95% 符号区间。区间测量参与时省略抽样区间。
    """
    effects, percentages = defaultdict(list), defaultdict(list)
    pairs, unpaired = [], []
    has_interval = False
    for key in sorted(candidate.keys() | reference.keys()):
        block, target = key
        if key not in candidate or key not in reference:
            unpaired.append({"block_id": block, "actual_target_id": target,
                             "missing": "candidate" if key not in candidate else "reference"})
            continue
        (cl, cu), ci = candidate[key]
        (rl, ru), ri = reference[key]
        has_interval |= ci or ri
        diff = (cl - ru, cu - rl)
        effects[target].append(diff)
        pairs.append({"block_id": block, "actual_target_id": target, "difference": _summary([diff], ci or ri)})
        pct = _ratio(cl, rl, ratio_scale and not (ci or ri))
        if pct is not None:
            percentages[target].append(pct)
    units = [tuple(map(median, zip(*diffs))) for diffs in effects.values()]
    relative = [median(values) for values in percentages.values()]
    return {"pairs": pairs, "unpaired": unpaired, "independent_units": len(units),
            "difference": _summary(units, has_interval), "relative_percent": median(relative) if relative else None,
            "relative_units": len(relative), "relative_pairs": sum(map(len, percentages.values())),
            "relative_rule": "positive_point_reference" if ratio_scale else "ratio_scale_not_declared",
            "median_95pct_interval": None if has_interval else _interval([v[0] for v in units], 0.05)}


def _by_target(records):
    """把同一实际目标的多个区组折叠成一个独立单元。

    Args:
        records: (block_id, actual_target_id) 到 (端点对, 是否含区间) 的映射。

    Returns:
        actual_target_id 到端点对的字典；每个端点取该目标各区组对应端点的中位数。
    """
    units = defaultdict(list)
    for (_, target), (bounds, _) in records.items():
        units[target].append(bounds)
    return {target: tuple(map(median, zip(*items))) for target, items in units.items()}


def _independent(candidate, reference, ratio_scale):
    """对两组互异目标的组中位数做差，并在样本支持时计算保守区间。

    Args:
        candidate: 候选的区组、目标到 (端点对, 是否含区间) 的映射。
        reference: 参考的区组、目标到 (端点对, 是否含区间) 的映射。
        ratio_scale: 指标是否显式允许报告相对变化。

    Returns:
        各组独立目标数、组中位数之差、可用的相对变化与中位差置信区间。
        缺少合格组或两组共享实际目标时返回原因，差值字段为 None。
    """
    c, r = _by_target(candidate), _by_target(reference)
    intervals = any(interval for records in (candidate, reference) for _, interval in records.values())
    result = {"candidate_units": len(c), "reference_units": len(r), "difference": None,
              "relative_rule": "positive_point_reference" if ratio_scale else "ratio_scale_not_declared",
              "relative_percent": None, "relative_units": None, "median_95pct_interval": None}
    if not c or not r:
        return {**result, "reason": "missing_eligible_group"}
    if c.keys() & r.keys():
        return {**result, "reason": "shared_target_in_independent_groups"}
    cl, cu = map(median, zip(*c.values()))
    rl, ru = map(median, zip(*r.values()))
    result["difference"] = _summary([(cl - ru, cu - rl)], intervals)
    if not intervals:
        result["relative_percent"] = _ratio(cl, rl, ratio_scale)
        if result["relative_percent"] is not None:
            result["relative_units"] = {"candidate": len(c), "reference": len(r)}
        ci = _interval([v[0] for v in c.values()], 0.025)
        ri = _interval([v[0] for v in r.values()], 0.025)
        if ci and ri:
            result["median_95pct_interval"] = [ci[0] - ri[1], ci[1] - ri[0]]
    return result


def summarize_group(signature, rows, variants, pairing, reference):
    """为一个测量签名计算各变体汇总，并生成指定参考下的比较。

    Args:
        signature: 区分指标和运行语义的字典，含 metric_definition。
        rows: 该签名下的所有分类观测。只有 exclusions 为空的行参与数值汇总。
        variants: 计划中的全部变体标识或可按标识迭代的映射。
        pairing: 调用方已验证的配对模式，取 paired 或 independent。
        reference: 本计划中的参考变体标识；None 时只生成变体汇总。

    Returns:
        包含原签名、全部观测形态计数、逐变体汇总与候选对参考比较的字典。
        缺少支持区间的独立点样本时，给出不确定性字段为空的原因。
    """
    cells = defaultdict(list)
    for row in rows:
        if not row["exclusions"]:
            cells[row["variant_id"], row["block_id"], row["actual_target_id"]].append(row)
    by_variant = defaultdict(dict)
    for (variant, block, target), measurements in cells.items():
        by_variant[variant][block, target] = (_bounds(measurements),
                                              any(r["observation_kind"] == "interval" for r in measurements))
    summaries, contrasts = {}, {}
    for variant in variants:
        cells = by_variant[variant]
        units = _by_target(cells)
        summaries[variant] = {"sample_blocks": len(cells), "independent_units": len(units),
                              "median": _summary(list(units.values()), any(i for _, i in cells.values()))}
        if reference and variant != reference:
            compare = _paired if pairing == "paired" else _independent
            definition = signature["metric_definition"]
            result = compare(cells, by_variant[reference], definition.get("ratio_scale") is True)
            if result["median_95pct_interval"] is None:
                result["uncertainty_reason"] = "insufficient_independent_point_units_or_no_eligible_effect"
            contrasts[variant] = result
    return {"signature": signature, "observation_counts": dict(Counter(r["observation_kind"] for r in rows)),
            "variants": summaries, "comparisons": contrasts}
