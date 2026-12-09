"""Load explicitly selected local extension files from their verified bytes."""
import sys
import types
from pathlib import Path

from .files import digest


def load_extension(path, expected=None):
    path = Path(path).resolve()
    data = path.read_bytes()
    sha = digest(data)
    if expected and sha != expected:
        raise ValueError(f"extension changed since plan resolution: {path}")
    name = f"_xhyper_bench_ext_{sha}"
    module = types.ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    try:
        exec(compile(data, str(path), "exec"), module.__dict__)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module, sha
