"""Aggregate samples by target and estimate paired or independent contrasts."""
from collections import Counter, defaultdict
from statistics import median


def _bounds(rows):
    """One summary per slot, preserving measurement bounds through the median."""
    return (median(r["value"] if r["observation_kind"] == "point" else r["lower"] for r in rows),
            median(r["value"] if r["observation_kind"] == "point" else r["upper"] for r in rows))


def _summary(bounds, intervals):
    if not bounds:
        return None
    lower, upper = map(median, zip(*bounds))
    if intervals:
        return {"kind": "measurement_bounds", "lower": lower, "upper": upper}
    return {"kind": "point", "value": lower}


def _interval(values, alpha):
    """Conservative two-sided sign interval for an independent sample median."""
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
    return (c / r - 1) * 100 if allowed and r > 0 else None


def _paired(candidate, reference, ratio_scale):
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
    units = defaultdict(list)
    for (_, target), (bounds, _) in records.items():
        units[target].append(bounds)
    return {target: tuple(map(median, zip(*items))) for target, items in units.items()}


def _independent(candidate, reference, ratio_scale):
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
