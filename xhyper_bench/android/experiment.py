"""由私有清单生成不含连接资料的作者计划，仍由通用 plan 命令展开并校验。"""
import argparse
import json
from pathlib import Path
import random

from ..files import read_json
from ..workloads.coexistence import CASES
from ..workloads.probes import DIAGNOSTICS
from . import design


def experiment(inventory, target, builds, scene, *, workload="memory.first-touch", blocks=1,
               seed=0, parameters=None):
    """每轮包含全部单元。循环移位配合相反方向，使完整周期内每种位置均衡。"""
    expected = {design.CROSS: 3, design.COEXIST: 1, design.RESIDENT: 1, design.SECONDARY: 1}
    if (not builds or len(builds) != len(set(builds)) or blocks < 1
            or len(builds) != expected.get(scene, len(builds))):
        raise ValueError("invalid number of builds or blocks")
    namespace, modes = {design.HOST: ("host", ["absent"]), design.SECONDARY: ("guest", ["idle", "memory"]),
                        design.CROSS: ("primary", design.MODES), design.RESIDENT: ("primary", design.MODES[1:]), design.COEXIST: ("primary", design.MODES)}[scene]
    variants = {}
    for build in builds:
        parts = inventory["artifact_sets"][build]["components"]
        for mode in modes:
            factors = {}
            if scene in (design.CROSS, design.HOST):
                factors.update({"host."+k:parts[k] for k in design.VARIABLE})
            if scene != design.HOST:
                factors["host.mode" if scene == design.SECONDARY else "guest.mode"] = mode
            variants[build+"-"+mode] = dict(target=target, artifact_set=build, variant_conditions=factors)
    order = list(variants)
    random.Random(seed).shuffle(order)
    schedule = []
    for i in range(blocks):
        n = (i // 2) % len(order)
        row = order[n:] + order[:n]
        schedule.append(dict(block_id=f"round{i+1}", variant_order=row[::-1] if i % 2 else row))
    diagnostic = "host." + workload in DIAGNOSTICS
    if diagnostic and scene != design.HOST:
        raise ValueError("pin diagnostics require host-only")
    return dict(schema_version=1, scenario=scene, pairing="paired", max_attempts_per_slot=1,
                analysis_set="diagnostic" if diagnostic else "primary",
                order_seed=seed, blocks=schedule, variants=variants,
                cases=[dict(case_id=f"android.{namespace}.{workload}", case_version=1, parameters=parameters or {})])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("target")
    parser.add_argument("scene", choices=[design.HOST, design.COEXIST, design.RESIDENT, design.CROSS, design.SECONDARY])
    parser.add_argument("builds", nargs="+")
    parser.add_argument("--workload", choices=[k[5:] for k in CASES], default="memory.first-touch")
    parser.add_argument("--blocks", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--parameters", type=json.loads, default={})
    args = parser.parse_args()
    print(json.dumps(experiment(read_json(args.inventory), args.target, args.builds, args.scene,
                                workload=args.workload, blocks=args.blocks, seed=args.seed,
                                parameters=args.parameters), indent=2))


if __name__ == "__main__":
    main()
