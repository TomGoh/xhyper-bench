"""解析控制端命令，连接计划解析、执行、快照、单计划报告和跨计划趋势的公开入口。

plan、inspect、run 和 resume 根据请求加载扩展（默认记录版本/字节漂移而不阻塞恢复，
传入 --strict-plugins 时执行严格字节校验）。export 从账本制作快照；report 与 trend
直接离线读取导出目录，trend 支持输出 JSON 或适合 CI 展示的 Markdown 表格。
"""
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
    """建立七个子命令的参数约束，并把磁盘路径转换成 Path。"""
    parser = argparse.ArgumentParser(prog="xhyper-bench")
    parser.add_argument("--state-root", type=Path, default=Path(".xhyper-bench"),
                        help="shared controller ledger and receiver directory")
    def plugin(name):
        if name == "builtin:suite":
            return Path(__file__).with_name("suite_plugin.py")
        if name == "builtin:installed":
            return Path(__file__).with_name("resident_tools.py")
        if name == "builtin:android":
            return Path(__file__).with_name("android") / "plugin.py"
        if name == "builtin:qemu":
            return Path(__file__).with_name("qemu") / "plugin.py"
        return Path(name)
    parser.add_argument("--plugin", type=plugin, action="append", default=[],
                        help="trusted Python extension file or builtin:qemu, builtin:android or builtin:installed or builtin:suite (repeatable)")
    parser.add_argument("--strict-plugins", action="store_true",
                        help="refuse to run or resume when plugin file bytes differ from frozen plan")
    sub = parser.add_subparsers(dest="command", required=True)
    from .suite import commands
    commands.add(sub)
    plan = sub.add_parser("plan", help="resolve an experiment without accessing any target")
    plan.add_argument("input", type=Path)
    plan.add_argument("--inventory", type=Path, required=True)
    plan.add_argument("--out", type=Path, required=True)
    for name in ("inspect", "run"):
        cmd = sub.add_parser(name)
        cmd.add_argument("plan", type=Path)
        cmd.add_argument("--inventory", type=Path, default=None,
                         help="optional local inventory JSON passed to plugins accepting inventory")
    resume_cmd = sub.add_parser("resume")
    resume_cmd.add_argument("plan_id")
    resume_cmd.add_argument("--inventory", type=Path, default=None,
                            help="optional local inventory JSON passed to plugins accepting inventory")
    export = sub.add_parser("export")
    export.add_argument("plan_id")
    export.add_argument("--out", required=True, type=Path)
    report_cmd = sub.add_parser("report")
    report_cmd.add_argument("directories", nargs="+", type=Path)
    report_cmd.add_argument("--reference")
    trend_cmd = sub.add_parser("trend", help="build cross-plan / cross-commit trend report")
    trend_cmd.add_argument("directories", nargs="+", type=Path)
    trend_cmd.add_argument("--reference")
    trend_cmd.add_argument("--format", choices=("json", "markdown"), default="json")
    return parser.parse_args(argv)


def _brief(snap):
    """将一份执行快照投影为适合命令行显示的进度摘要。"""
    return {"plan_id": snap["plan"]["plan_id"], "revision": snap["revision"],
            "state": snap["state"], "slots": dict(Counter(s["state"] for s in snap["slots"])),
            "attempts": len(snap["attempts"])}


def _adapters(args, plan):
    """按冻结的扩展清单重新注册本次命令需要的后端，并收集任何非阻塞漂移记录。"""
    registry = Registry()
    inventory = read_json(args.inventory) if getattr(args, "inventory", None) is not None else None
    manifests = register_extensions(
        registry, args.plugin, args.state_root, plan["extensions"],
        strict=args.strict_plugins, inventory=inventory,
    )
    drifts = [
        {"file": m["file"], **m["drift"]}
        for m in manifests if "drift" in m
    ]
    return registry.adapters, drifts


def dispatch(args):
    """根据子命令选择唯一的操作，并返回可序列化结果或 Markdown 文本。"""
    if args.command == "suite":
        from .suite import commands
        return commands.dispatch(args)
    if args.command == "report":
        from .reporting import report
        return report(args.directories, args.reference)
    if args.command == "trend":
        from .reporting import format_trend_markdown, trend
        data = trend(args.directories, args.reference)
        return format_trend_markdown(data) if args.format == "markdown" else data
    if args.command == "plan":
        registry = Registry()
        inventory = read_json(args.inventory)
        extensions = register_extensions(registry, args.plugin, args.state_root, inventory=inventory)
        plan = resolve_plan(read_json(args.input), inventory, registry)
        write_frozen_plan(args.out, plan, extensions)
        return {"plan_id": plan["plan_id"], "slots": len(plan["slots"]), "out": str(args.out)}
    if args.command in ("inspect", "run"):
        plan = read_frozen_plan(args.plan)
        adapters, drifts = _adapters(args, plan)
        if args.command == "inspect":
            result = inspect_targets(plan, adapters)
            if drifts:
                result["extension_drifts"] = drifts
            return result
        from .engine import Engine
        return _brief(Engine(args.state_root).run(plan, adapters, extension_drifts=drifts))

    from .engine import Engine
    engine = Engine(args.state_root)
    if args.command == "resume":
        plan = engine.snapshot(args.plan_id)["plan"]
        adapters, drifts = _adapters(args, plan)
        return _brief(engine.resume(args.plan_id, adapters, extension_drifts=drifts))
    if args.command == "export":
        from .export import export_snapshot
        snap = engine.snapshot(args.plan_id)
        export_snapshot(snap, engine.evidence_root(args.plan_id), args.out)
        return {**_brief(snap), "out": str(args.out)}
    raise ValueError(f"unknown command: {args.command}")


def main(argv=None):
    """执行命令并向 shell 返回进程退出码。"""
    args = _arguments(argv)
    try:
        result = dispatch(args)
        if isinstance(result, str):
            sys.stdout.write(result)
        else:
            print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2))
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        print(f"xhyper-bench: {exc}", file=sys.stderr)
        return 2
    return 0
