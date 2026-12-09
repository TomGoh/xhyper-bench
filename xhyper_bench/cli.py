"""Command-line entry points. All command results are JSON on stdout."""
import argparse
import json
import sys
from collections import Counter
from pathlib import Path

from .engine import Engine
from .extensions import load_extension
from .files import digest, encoded, publish, read_json
from .planning import Registry, resolve_plan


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


def _registry(args, expected=None):
    registry = Registry()
    manifests = []
    if expected is not None and len(expected) != len(args.plugin):
        raise ValueError("supply the extension files used when resolving the plan")
    for i, path in enumerate(args.plugin):
        pin = expected[i] if expected is not None else None
        if pin and path.name != pin["file"]:
            raise ValueError(f"expected extension {pin['file']}, got {path.name}")
        module, sha = load_extension(path, pin["sha256"] if pin else None)
        module.register(registry, state_root=args.state_root.resolve())
        manifests.append({"file": path.name, "sha256": sha})
    return registry, manifests


def _brief(snap):
    return {"plan_id": snap["plan"]["plan_id"], "revision": snap["revision"],
            "state": snap["state"], "slots": dict(Counter(s["state"] for s in snap["slots"])),
            "attempts": len(snap["attempts"])}


def _verify_frozen(plan):
    if not isinstance(plan, dict):
        raise ValueError("expected a resolved experiment plan")
    content = {k: v for k, v in plan.items() if k != "content_sha256"}
    if plan.get("content_sha256") != digest(encoded(content)):
        raise ValueError("resolved plan digest mismatch; expand the author input again")


def dispatch(args):
    if args.command == "plan":
        registry, manifests = _registry(args)
        plan = resolve_plan(read_json(args.input), read_json(args.inventory), registry)
        plan["extensions"] = manifests
        plan["content_sha256"] = digest(encoded(plan))
        publish(args.out, encoded(plan))
        return {"plan_id": plan["plan_id"], "slots": len(plan["slots"]), "out": str(args.out)}
    if args.command == "report":
        from .reporting import report
        return report(args.directories, args.reference)
    if args.command == "export":
        from .export import export_snapshot
        snap = Engine(args.state_root).snapshot(args.plan_id)
        export_snapshot(snap, args.state_root / "runs" / args.plan_id, args.out)
        return {**_brief(snap), "out": str(args.out)}
    if args.command == "resume":
        engine = Engine(args.state_root)
        plan = engine.snapshot(args.plan_id)["plan"]
        registry, _ = _registry(args, plan["extensions"])
        return _brief(engine.resume(args.plan_id, registry.adapters))
    plan = read_json(args.plan)
    _verify_frozen(plan)
    registry, _ = _registry(args, plan["extensions"])
    if args.command == "run":
        return _brief(Engine(args.state_root).run(plan, registry.adapters))
    checks = []
    for slot in plan["slots"]:
        adapter = registry.adapters[slot["adapter"]]
        observed = adapter.probe(slot) if hasattr(adapter, "probe") else None
        checks.append({"slot_id": slot["slot_id"], "expected_target_id": slot["target_id"],
                       "expected_artifact_sha256": slot["artifact"]["sha256"], "observed": observed})
    return {"plan_id": plan["plan_id"], "slots": checks}


def main(argv=None):
    args = _arguments(argv)
    try:
        result = dispatch(args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2))
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        print(f"xhyper-bench: {exc}", file=sys.stderr)
        return 2
    return 0
