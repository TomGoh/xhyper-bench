"""Work inside a boot is subsampling. The unit for the cold series is a distinct host boot."""
from collections import Counter, defaultdict
from math import ceil, comb, isfinite, log1p
from statistics import median, stdev

from ..files import digest, encoded, read_json


def distribution(values):
    """Nearest rank. Withhold a tail unless at least five samples occupy its nominal upper tail."""
    ordered = sorted(values)
    if any(type(x) not in (float, int) or not isfinite(x) or x < 0 for x in ordered):
        raise ValueError("invalid sample")
    n = len(ordered)
    out = dict(n=n, median=median(ordered) if n else None, maximum=ordered[-1] if n else None,
               quantile="nearest_rank", limitations=[])
    for p in (95, 99):
        enough = n * (100-p) >= 500
        out[f"p{p}"] = ordered[(n*p-1)//100] if enough else None
        if not enough:
            out["limitations"].append(f"insufficient_p{p}")
    return out


def sample_times(directory, rows):
    """Expose duration tails per eligible attempt, without pooling boots or borrowing sibling windows."""
    from ..workloads import coexistence, probes
    files = {}
    output = []
    for obs in rows:
        if obs["exclusions"] or obs["eligibility"] != "eligible" or obs["unit"] == "B":
            continue
        aid = obs["attempt_id"]
        if aid not in files:
            raw = read_json(directory / "attempts" / aid / "raw/measurement.json")
            files[aid] = coexistence.object_json(raw["output"])
        doc = files[aid]
        name = doc["case"]
        if not name.startswith("host.memory.") or name in probes.DIAGNOSTICS:
            continue
        field = 0
        if name == "host.memory.mapping":
            field = {"touch_ns":0, "mmap_ns":1, "munmap_ns":2}[obs["metric_id"].split(".")[-1]]
        elapsed = [s[field] for s in doc["samples"]]
        entry = dict(attempt_id=aid, metric_id=obs["metric_id"], unit="ns",
                     scope="batch" if name == probes.BATCH else "iteration",
                     elapsed=distribution(elapsed))
        if name == probes.BATCH:
            entry["within_batch_ns"] = distribution(t for batch in doc["durations_ns"] for t in batch)
            entry["individual_overlap_verified"] = False
        output.append(entry)
    return output


def effects(pairs, direction="lower"):
    """Two-sided sign test on independent, pre-paired units. No equivalence claim."""
    if direction not in ("higher", "lower", "neutral"):
        raise ValueError("unknown direction")
    pairs = list(pairs)
    if any(not all(isfinite(x) and x >= 0 for x in pair) for pair in pairs):
        raise ValueError("invalid observation")
    differences = [b-a for a, b in pairs]
    percentages = [100*(b/a-1) for a, b in pairs if a > 0]
    worse = sum(v > 0 if direction == "lower" else v < 0 for v in differences)
    nonzero = sum(v != 0 for v in differences)
    k = min(worse, nonzero-worse)
    p = min(1, 2*sum(comb(nonzero, i) for i in range(k+1))/2**nonzero)
    return dict(pairs=len(pairs), nonzero=nonzero,
                median_difference=median(differences) if pairs else None,
                median_percent=median(percentages) if percentages and len(percentages)==len(pairs) else None,
                direction=direction, sign_p=p if direction != "neutral" and nonzero else None,
                interpretation="insufficient_units" if nonzero < 6 else "exploratory_only")


def sample_budget(noise_pairs, target_fraction):
    """Planning heuristic on log ratios, normal approximation, two-sided 5% and 80% power."""
    if not 0 < target_fraction < 1:
        raise ValueError("target must be a positive fraction")
    from math import log
    logs = [log(b/a) for a, b in noise_pairs if a > 0 and b > 0]
    if len(logs) < 3 or len(logs) != len(noise_pairs):
        return dict(pairs=len(logs), recommended=None, reason="insufficient_calibration")
    sigma = stdev(logs)
    return dict(pairs=len(logs), log_ratio_sd=sigma, target_fraction=target_fraction,
                recommended=max(6, ceil(((1.96+0.842)*sigma/log1p(target_fraction))**2)),
                reason="planning_only_recalibrate")


def cold_summary(snapshot, observations, reference=None):
    """Aggregate only within a matching protocol, role, instance family and actual boot."""
    slots = {s["slot_id"]:s for s in snapshot["slots"]}
    groups = defaultdict(lambda: defaultdict(list))
    planned = Counter()
    protocols = {}
    for slot in slots.values():
        protocol = digest(encoded({k:slot[k] for k in ("target_id", "parameters", "case_sha256", "profiles")}))
        protocols[slot["slot_id"]] = protocol
        planned[protocol, slot["block_id"], slot["variant_id"]] += 1
    for obs in observations:
        if obs["exclusions"] or obs["eligibility"] != "eligible":
            continue
        slot = slots[obs["slot_id"]]
        protocol = protocols[slot["slot_id"]]
        key = (protocol, slot["case_id"], obs["metric_id"], obs["unit"], slot["metrics"][obs["metric_id"]]["direction"])
        groups[key][slot["block_id"], obs["variant_id"], obs["host_boot_id"]].append(obs["value"])
    result = []
    for (protocol, case, metric, unit, direction), samples in groups.items():
        cells = defaultdict(dict)
        for (block, variant, boot), values in samples.items():
            n = planned[protocol, block, variant]
            cells[variant][block] = dict(boot_id=boot, value=median(values), within_boot_n=len(values),
                                         planned=n, complete=len(values) == n)
        paired = {}
        if reference in cells:
            for other, right in cells.items():
                if other == reference:
                    continue
                left = cells[reference]
                pairs = [(left[b]["value"], right[b]["value"]) for b in sorted(left.keys() & right.keys())
                         if left[b]["complete"] and right[b]["complete"]]
                paired[other] = effects(pairs, direction)
        result.append(dict(protocol=protocol, case=case, metric=metric, unit=unit, direction=direction,
                           by_variant=dict(cells), reference=reference, contrasts=paired))
    return result
