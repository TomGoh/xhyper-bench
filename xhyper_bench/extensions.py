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


def register_extensions(registry, paths, state_root, expected=None):
    """Populate a registry in order and return the verified extension manifest."""
    manifests = []
    if expected is not None and len(expected) != len(paths):
        raise ValueError("supply the extension files used when resolving the plan")
    for i, path in enumerate(paths):
        pin = expected[i] if expected is not None else None
        if pin and path.name != pin["file"]:
            raise ValueError(f"expected extension {pin['file']}, got {path.name}")
        module, sha = load_extension(path, pin["sha256"] if pin else None)
        module.register(registry, state_root=state_root.resolve())
        manifests.append({"file": path.name, "sha256": sha})
    return manifests
