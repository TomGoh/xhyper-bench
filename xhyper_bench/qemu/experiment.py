"""生成顺序平衡的 Primary 对照计划。只构造作者输入，计划仍由通用规划器冻结。"""
import argparse
import json
import math
import random
import secrets
from pathlib import Path

from ..files import encoded, publish
from ..planning.validation import PlanError
from ..reporting.analysis import experiment_kind
from .cases import CASES, descriptor
from .profiles import HOST, INTERFERENCE, MODES, VM


def _orders(names, blocks, seed):
    """每轮独立洗牌平衡序列。四组合每轮的每种有向相邻关系恰好出现一次。"""
    rows = ([(0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1)]
            if len(names) == 4 else [(0, 1), (1, 0)])
    if type(seed) is not int or seed < 0:
        raise PlanError("expected a nonnegative integer order seed")
    if type(blocks) is not int or blocks < 1 or (blocks != 1 and blocks % len(rows)):
        raise PlanError(f"expected one smoke block or a multiple of {len(rows)} blocks")
    rng = random.Random(seed)
    schedule = []
    for i in range(blocks):
        if i % len(rows) == 0:
            rng.shuffle(rows)
        schedule.append([names[j] for j in rows[i % len(rows)]])
    return schedule


def _validate_thresholds(thresholds, metrics):
    if not isinstance(thresholds, dict) or not thresholds:
        raise PlanError("expected nonempty performance_thresholds")
    for name, margin in thresholds.items():
        if (type(margin) not in (int, float) or margin <= 0
                or type(margin) is float and not math.isfinite(margin)):
            raise PlanError(f"expected positive finite absolute margin for {name}")
        definitions = {(m[name].get("unit"), m[name].get("direction")) for m in metrics if name in m}
        if len(definitions) != 1 or next(iter(definitions))[1] not in ("higher", "lower"):
            raise PlanError(f"unknown, ambiguous or nondirectional metric {name}")


def validate_design(plan):
    """在冻结前核实真实因素矩阵，拒绝同一产物换名或交叉组内换版。"""
    variants = plan["variants"]
    kind = experiment_kind(plan)
    if kind == "unknown" or (kind != "single" and
                             (plan["scenario"] == INTERFERENCE) != (kind in {"guest", "cross"})):
        raise PlanError("invalid QEMU factor matrix")
    if "performance_thresholds" in plan:
        _validate_thresholds(plan["performance_thresholds"], [slot["metrics"] for slot in plan["slots"]])
        if kind == "single" or plan["pairing"] != "paired":
            raise PlanError("performance thresholds require paired comparisons")
    if kind == "single":
        if plan["scenario"] == INTERFERENCE and plan.get("analysis_set") != "diagnostic":
            raise PlanError("single interference cells are diagnostic only")
        return
    if kind in {"guest", "cross"} and plan["pairing"] != "paired":
        raise PlanError("interference requires paired blocks")
    names = ["reference", "candidate"]
    if kind == "cross":
        names += ["reference-guest", "candidate-guest"]
        if set(variants) != set(names):
            raise PlanError("cross requires named reference and candidate cells")
        for name in names[:2]:
            absent, active = variants[name], variants[name + "-guest"]
            if (absent["variant_conditions"]["guest.mode"] != "absent"
                    or absent["artifact"]["sha256"] != active["artifact"]["sha256"]):
                raise PlanError(f"cross requires the same image in both {name} cells")
    identities = {}
    for variant in variants.values():
        artifact = variant["artifact"]
        identity = (artifact.get("components", {}).get("image"), artifact.get("commits", {}).get("xhyper"))
        if not all(identity) or identities.setdefault(artifact["sha256"], identity) != identity:
            raise PlanError("missing or conflicting XHyper artifact identity")
    if any(len(set(values)) != len(identities) for values in zip(*identities.values())):
        raise PlanError("distinct bundles require distinct XHyper images and commits")
    if plan["pairing"] == "paired":
        orders = {}
        for slot in plan["slots"]:
            order = orders.setdefault(slot["block_id"], [])
            if slot["variant_id"] not in order:
                order.append(slot["variant_id"])
        if any(set(order) != set(variants) for order in orders.values()):
            raise PlanError("incomplete paired block")
        if "order_seed" in plan and list(orders.values()) != _orders(names, len(orders), plan["order_seed"]):
            raise PlanError("block order differs from order_seed")


def experiment(case, *, blocks, guest=None, cross=False, parameters=None, diagnostic=False,
               timeout=None, seed=None, performance_thresholds=None):
    """将随机种子、完整平衡顺序与可选的原量纲性能界限一起写入作者计划。"""
    if cross and not guest:
        raise ValueError("cross requires a Guest mode")
    scene = INTERFERENCE if guest else (VM if case == "host.vm.lifecycle" else HOST)
    if scene not in descriptor(case)["scenarios"] or guest and guest not in MODES[1:]:
        raise ValueError("workload cannot be used with this treatment")
    variants = {}

    def variant(name, image, mode):
        variants[name] = dict(target="worker", artifact_set=image)
        if guest:
            variants[name]["variant_conditions"] = {"guest.mode": mode}

    variant("reference", "reference", "absent")
    if cross:
        variant("candidate", "candidate", "absent")
        variant("reference-guest", "reference", guest)
        variant("candidate-guest", "candidate", guest)
    else:
        variant("candidate", "reference" if guest else "candidate", guest)
    seed = secrets.randbits(63) if seed is None else seed
    order = [dict(block_id=f"b{i}", variant_order=row)
             for i, row in enumerate(_orders(list(variants), blocks, seed), start=1)]
    selection = dict(case_id=case, case_version=1, parameters=parameters or {})
    if timeout or guest:
        selection["timeout_s"] = timeout or (1200 if guest == "cycle" else 600)
    author = dict(schema_version=1, scenario=scene, variants=variants, pairing="paired", order_seed=seed,
                  independent_unit="block", max_attempts_per_slot=1, blocks=order,
                  analysis_set="diagnostic" if diagnostic else "primary", cases=[selection])
    if performance_thresholds is not None:
        _validate_thresholds(performance_thresholds, [descriptor(case)["metrics"]])
        author["performance_thresholds"] = dict(performance_thresholds)
    return author


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=sorted(CASES))
    parser.add_argument("--blocks", type=int, default=8)
    parser.add_argument("--seed", type=int, help="nonnegative order seed, random if omitted")
    parser.add_argument("--performance-thresholds", type=json.loads,
                        help="JSON map from metric ID to positive absolute margin in its native unit")
    parser.add_argument("--guest", choices=MODES[1:])
    parser.add_argument("--cross", action="store_true")
    parser.add_argument("--diagnostic", action="store_true")
    parser.add_argument("--parameters", type=json.loads)
    parser.add_argument("--timeout", type=int)
    parser.add_argument("--out", type=Path, required=True)
    options = vars(parser.parse_args())
    out = options.pop("out")
    try:
        publish(out, encoded(experiment(**options)))
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
