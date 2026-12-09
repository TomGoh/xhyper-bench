"""Command-line entry points. All command results are JSON on stdout."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from .adapters import inspect_targets
from .extensions import register_extensions
from .files import read_json
from .planning import Registry, resolve_plan
from .planning.frozen import read_frozen_plan, write_frozen_plan


def _arguments(argv):
    parser = argparse.ArgumentParser(prog="xhyper-bench")
    parser.add_argument("--state-root", type=Path, default=Path(".xhyper-bench"),
                        help="shared controller ledger and receiver directory")
    parser.add_argument("--plugin", type=Path, action="append", default=[],
                        help="trusted Python extension file (repeatable)")
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="resolve an experiment without accessing any target")
    plan.add_argument("input", type=Path)
    plan.add_argument("--inventory", type=Path, required=True)
    plan.add_argument("--out", type=Path, required=True)
    for name in ("inspect", "run"):
        sub.add_parser(name).add_argument("plan", type=Path)
    sub.add_parser("resume").add_argument("plan_id")
    export = sub.add_parser("export")
    export.add_argument("plan_id")
    export.add_argument("--out", required=True, type=Path)
    report = sub.add_parser("report")
    report.add_argument("directories", nargs="+", type=Path)
    report.add_argument("--reference")
    return parser.parse_args(argv)


def _brief(snap):
    return {"plan_id": snap["plan"]["plan_id"], "revision": snap["revision"],
            "state": snap["state"], "slots": dict(Counter(s["state"] for s in snap["slots"])),
            "attempts": len(snap["attempts"])}


def _adapters(args, plan):
    registry = Registry()
    register_extensions(registry, args.plugin, args.state_root, plan["extensions"])
    return registry.adapters


def dispatch(args):
    if args.command == "report":
        from .reporting import report
        return report(args.directories, args.reference)
    if args.command == "plan":
        registry = Registry()
        extensions = register_extensions(registry, args.plugin, args.state_root)
        plan = resolve_plan(read_json(args.input), read_json(args.inventory), registry)
        write_frozen_plan(args.out, plan, extensions)
        return {"plan_id": plan["plan_id"], "slots": len(plan["slots"]), "out": str(args.out)}
    if args.command in ("inspect", "run"):
        plan = read_frozen_plan(args.plan)
        adapters = _adapters(args, plan)
        if args.command == "inspect":
            return inspect_targets(plan, adapters)
        from .engine import Engine
        return _brief(Engine(args.state_root).run(plan, adapters))

    from .engine import Engine
    engine = Engine(args.state_root)
    if args.command == "resume":
        plan = engine.snapshot(args.plan_id)["plan"]
        return _brief(engine.resume(args.plan_id, _adapters(args, plan)))
    if args.command == "export":
        from .export import export_snapshot
        snap = engine.snapshot(args.plan_id)
        export_snapshot(snap, engine.evidence_root(args.plan_id), args.out)
        return {**_brief(snap), "out": str(args.out)}
    raise ValueError(f"unknown command: {args.command}")


def main(argv=None):
    args = _arguments(argv)
    try:
        result = dispatch(args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2))
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        print(f"xhyper-bench: {exc}", file=sys.stderr)
        return 2
    return 0
