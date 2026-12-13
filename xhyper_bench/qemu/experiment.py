"""生成顺序平衡的 Primary 对照计划。只构造作者输入，计划仍由通用规划器冻结。"""
import argparse
import json
from pathlib import Path

from ..files import encoded, publish
from .cases import CASES, descriptor
from .profiles import HOST, INTERFERENCE, MODES, VM


def experiment(case, *, blocks, guest=None, cross=False, parameters=None, diagnostic=False, timeout=None):
    """单因素按 AB/BA 交替，四组合使用平衡的四行交叉顺序。"""
    if cross and not guest:
        raise ValueError("cross requires a Guest mode")
    scene = INTERFERENCE if guest else (VM if case == "host.vm.lifecycle" else HOST)
    if scene not in descriptor(case)["scenarios"] or guest and guest not in MODES[1:]:
        raise ValueError("workload cannot be used with this treatment")
    orders = ((0, 1, 3, 2), (1, 2, 0, 3), (2, 3, 1, 0), (3, 0, 2, 1)) if cross else ((0, 1), (1, 0))
    if blocks < 1 or (blocks != 1 and blocks % len(orders)):
        raise ValueError(f"expected one smoke block or a multiple of {len(orders)} blocks")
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
    names = list(variants)
    order = [dict(block_id=f"b{i+1}", variant_order=[names[j] for j in orders[i % len(orders)]])
             for i in range(blocks)]
    selection = dict(case_id=case, case_version=1, parameters=parameters or {})
    if timeout or guest:
        selection["timeout_s"] = timeout or (1200 if guest == "cycle" else 600)
    return dict(schema_version=1, scenario=scene, variants=variants, pairing="paired",
                independent_unit="block", max_attempts_per_slot=1, blocks=order,
                analysis_set="diagnostic" if diagnostic else "primary", cases=[selection])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=sorted(CASES))
    parser.add_argument("--blocks", type=int, default=8)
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
