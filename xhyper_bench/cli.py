"""解析控制端命令，连接计划解析、执行、快照和报告的公开入口。

plan、inspect、run 和 resume 根据请求加载扩展。report 直接读取导出目录，export 从账本制作快照。命令成功时在标准输出写 JSON；常见输入和运行错误写入标准错误。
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
    """建立六个子命令的参数约束，并把磁盘路径转换成 Path。

    Args:
        argv: 参数字符串序列；传入 None 时由 argparse 读取进程命令行。

    Returns:
        带 command、state_root、plugin 和子命令专用字段的 Namespace。

    Raises:
        SystemExit: 请求帮助，或缺少子命令、必需参数或使用了无效选项。
    """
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
    """将一份执行快照投影为适合命令行显示的进度摘要。

    Args:
        snap: Engine 返回的同一修订下的计划、计划格、尝试与状态。

    Returns:
        计划标识、修订号、计划状态、各状态计划格的计数以及尝试总数。
    """
    return {"plan_id": snap["plan"]["plan_id"], "revision": snap["revision"],
            "state": snap["state"], "slots": dict(Counter(s["state"] for s in snap["slots"])),
            "attempts": len(snap["attempts"])}


def _adapters(args, plan):
    """按冻结的扩展清单重新注册本次命令需要的后端。

    Args:
        args: 带 plugin 文件序列与 state_root 的命令行参数。
        plan: 冻结计划，其中 extensions 固定了入口名、顺序和文件摘要。

    Returns:
        该次注册产生的适配器映射。

    Raises:
        ValueError: 所给扩展的数量、名称、内容摘要或注册键与要求不符。
    """
    registry = Registry()
    register_extensions(registry, args.plugin, args.state_root, plan["extensions"])
    return registry.adapters


def dispatch(args):
    """根据子命令选择唯一的操作，并返回可序列化的结果。

    plan 写冻结文件，inspect 调用只读 probe，run 和 resume 推进账本，export 发布快照，report 分析已校验的快照。

    Args:
        args: 由 _arguments 生成的参数对象；全局选项和位置参数随子命令使用。

    Returns:
        计划摘要、探测结果、执行进度、导出位置或离线报告字典。

    Raises:
        ValueError: 输入、扩展或冻结数据校验失败。
        OSError: 无法读写所选文件或状态目录。
        RuntimeError: 控制器或后端报告运行错误。
    """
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
    """执行命令并向 shell 返回进程退出码。

    Args:
        argv: 参数字符串序列；默认 None 表示从 sys.argv 解析。

    Returns:
        成功返回 0；捕获 ValueError、KeyError、OSError 或 RuntimeError 时输出错误并返回 2。

    Raises:
        SystemExit: argparse 处理帮助或语法错误时直接退出。
    """
    args = _arguments(argv)
    try:
        result = dispatch(args)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True, indent=2))
    except (ValueError, KeyError, OSError, RuntimeError) as exc:
        print(f"xhyper-bench: {exc}", file=sys.stderr)
        return 2
    return 0
