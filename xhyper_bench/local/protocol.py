"""Shared command line, import path and receipt format for the local processes."""

import os
import sys
from pathlib import Path

import xhyper_bench


def child_command(mode, directory):
    return [sys.executable, "-m", "xhyper_bench.local", mode, str(directory)]


def child_environment():
    # The worker runs in a private working directory, including for source checkouts.
    env = os.environ.copy()
    root = str(Path(xhyper_bench.__file__).resolve().parent.parent)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH"))))
    return env


def receipt(end, started, completed, exit_code, **fields):
    return dict(observation_end=end, start_state="confirmed" if started else "not_started",
                target_state="exited" if started else "not_started", target_exit=exit_code,
                cleanup_state="verified" if started else "not_needed", completed=completed,
                metrics=[], checks=[], **fields)
