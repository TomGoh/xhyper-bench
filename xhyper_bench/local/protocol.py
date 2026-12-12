"""定义本地工作进程共用的命令行、模块搜索路径与回执初始字段。

调用方以 execute 模式使用相同解释器启动独立工作子进程。receipt 提供起始状态；工作进程添加测量结果，监督进程确认终态并发布。
"""

import os
import sys
from pathlib import Path

import xhyper_bench


def child_command(mode, directory):
    """为同一个 Python 解释器构造本地工作子进程参数。

    Args:
        mode: 内部模式 execute。
        directory: 本次操作的目录。

    Returns:
        可直接传给 Popen 的参数列表。调用方另行附上启动通知与就绪管道描述符。
    """
    return [sys.executable, "-m", "xhyper_bench.local", mode, str(directory)]


def child_environment(extra_keys=()):
    """仅传递运行时基础环境和后端明确选择的变量。插件预设的修改由监督进程另行传递。"""
    keys = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", *extra_keys)
    env = {key: os.environ[key] for key in keys if key in os.environ}
    root = str(Path(xhyper_bench.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def receipt(end, started, completed, exit_code, **fields):
    """按正式观察是否开始生成统一回执的初始状态，供成功、超时和先决条件失败路径复用。

    Args:
        end: 观察终点，如 endpoint、prerequisite 或 deadline。
        started: 是否拥有正式观察开始的证据。
        completed: 本次操作是否达到用例定义的完成条件。
        exit_code: 已知的目标退出码；未启动等情形可为 None。
        **fields: 附加字段，如 reason_code；字段名称须与固定回执键互异。

    Returns:
        包含启动状态、目标终态、清理状态、退出码及空 checks、metrics 列表的字典。
    """
    return dict(observation_end=end, start_state="confirmed" if started else "not_started",
                target_state="exited" if started else "not_started", target_exit=exit_code,
                cleanup_state="verified" if started else "not_needed", completed=completed,
                metrics=[], checks=[], **fields)
