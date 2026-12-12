"""加载可信扩展并记录可随冻结计划移交的源文件身份。

入口和依赖按内容核对，Git 提交及目录状态补充来源信息。控制器和工作进程
共用同一份清单，后者不依赖 Git 并严格核对注册时的源码与版本。
"""
from copy import deepcopy
import hashlib
import inspect
import re
import subprocess
import sys
import types
from pathlib import Path

from .files import digest

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?(?:[-+][0-9A-Za-z.-]+)?$")


def _git_identity(path: Path):
    """查询扩展文件所在目录（含同目录依赖模块）的 git 提交与脏状态；不可用时返回 None。"""
    try:
        head = subprocess.run(
            ["git", "-C", str(path.parent), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=2,
        )
        if head.returncode != 0:
            return None, None
        commit = head.stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(path.parent), "status", "--porcelain", "--", "."],
            capture_output=True, text=True, timeout=2,
        )
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else None
        return commit or None, dirty
    except (OSError, subprocess.SubprocessError):
        return None, None


def _parse_semver(version):
    """解析语义版本号字符串并返回主版本整数；格式非法时返回 None。"""
    if not isinstance(version, str) or not version:
        return None
    match = _SEMVER_RE.fullmatch(version)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def _dependencies(entry, names):
    """显式清单覆盖默认的同目录 Python 文件集合。只记录相对路径与文件摘要。"""
    if names is None:
        names = [p.name for p in entry.parent.glob("*.py")
                 if p != entry and not p.is_symlink() and p.is_file()]
    if not isinstance(names, (list, tuple)):
        raise ValueError("EXTENSION_DEPENDENCIES must be a list of relative files")
    result = {}
    for name in names:
        if (not isinstance(name, str) or not name or name in result or name == entry.name
                or Path(name).as_posix() != name or Path(name).is_absolute() or ".." in Path(name).parts
                or "\\" in name or any(ord(c) < 32 for c in name)):
            raise ValueError(f"invalid EXTENSION_DEPENDENCIES entry: {name!r}")
        path = entry.parent / name
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"invalid EXTENSION_DEPENDENCIES file: {name!r}")
        hasher = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                hasher.update(chunk)
        result[name] = hasher.hexdigest()
    return dict(sorted(result.items()))


def _validate_identity(entry, name, version, expected):
    """名称变更和已声明版本的移除或主版本不兼容，均不能沿用原实验计划。"""
    if name is not None and (not isinstance(name, str) or not name.strip()):
        raise ValueError(f"invalid EXTENSION_NAME in {entry}")
    if version is not None and _parse_semver(version) is None:
        raise ValueError(f"invalid EXTENSION_VERSION in {entry}: {version!r}")
    if expected.get("name") is not None and expected["name"] != name:
        raise ValueError(f"extension name mismatch for {entry}: expected {expected['name']!r}, got {name!r}")
    previous = expected.get("version")
    if previous is not None:
        if version is None:
            raise ValueError(f"extension version removed for {entry}: expected {previous}")
        parsed = _parse_semver(previous)
        if parsed is None or parsed[0] != _parse_semver(version)[0]:
            raise ValueError(f"incompatible extension major version for {entry}: "
                             f"expected {previous}, got {version}")


def _drift(expected, actual, *, include_git, strict):
    """旧清单按已有字段比对。纯 Git 状态变化只追加审计记录。"""
    fields = ["sha256", "version"]
    if "dependencies" in expected:
        fields.extend(("name", "dependencies"))
    content_changed = any(expected.get(k) != actual.get(k) for k in fields
                          if k in expected or "dependencies" in expected)
    if strict and content_changed:
        raise ValueError(f"extension changed since plan resolution: {actual['file']}")
    git_fields = ("git_commit", "git_dirty") if include_git else ()
    if not content_changed and all(expected.get(k) == actual.get(k) for k in git_fields):
        return None
    return {
        f"{source}_{key}": manifest.get(key)
        for key in (*fields, *git_fields)
        for source, manifest in (("expected", expected), ("actual", actual))
    }


def load_extension(path, expected=None, *, strict=False, include_git=True):
    """执行可信扩展入口并返回模块和清单。expected 可以是冻结清单或旧版入口摘要。

    strict 模式在执行前校验入口及已知依赖，加载后复核声明的版本与文件集合。
    默认模式保留兼容变更的详细漂移记录。工作进程可以关闭 Git 查询。
    """
    path = Path(path).resolve()
    data = path.read_bytes()
    sha = digest(data)
    pin = expected if isinstance(expected, dict) else {}
    if isinstance(expected, str):
        pin = {"sha256": expected}
    if strict and pin:
        if pin.get("sha256") != sha:
            raise ValueError(f"extension changed since plan resolution: {path}")
        if "dependencies" in pin:
            known = pin["dependencies"]
            if not isinstance(known, dict) or _dependencies(path, list(known)) != known:
                raise ValueError(f"extension changed since plan resolution: {path}")

    name = f"_xhyper_bench_ext_{sha}"
    module = types.ModuleType(name)
    module.__file__ = str(path)
    module.__xhyper_bench_sha256__ = sha
    sys.modules[name] = module
    try:
        exec(compile(data, str(path), "exec"), module.__dict__)
        ext_name = getattr(module, "EXTENSION_NAME", None)
        version = getattr(module, "EXTENSION_VERSION", None)
        _validate_identity(path.name, ext_name, version, pin)
        dependencies = _dependencies(path, getattr(module, "EXTENSION_DEPENDENCIES", None))
        commit, dirty = _git_identity(path) if include_git else (None, None)
        manifest = {"file": path.name, "sha256": sha, "dependencies": dependencies}
        for field, value in (("name", ext_name), ("version", version),
                             ("git_commit", commit), ("git_dirty", dirty)):
            if value is not None:
                manifest[field] = value
        compare_git = include_git and isinstance(expected, dict)
        drift = _drift(pin, manifest, include_git=compare_git, strict=strict) if pin else None
        module.__xhyper_bench_manifest__ = deepcopy(manifest)
        if drift:
            manifest["drift"] = drift
        return module, manifest
    except BaseException:
        sys.modules.pop(name, None)
        raise


def register_extensions(registry, paths, state_root, expected=None, *, strict=False, inventory=None):
    """依次加载插件并调用 register(registry, state_root=...)，返回便携扩展清单。

    若插件的 register 签名接受 inventory 关键字参数（或 **kwargs），同时传入本地 inventory 数据。

    Args:
        registry: 本次解析或执行使用的注册表；各扩展就地添加描述和适配器。
        paths: 按声明顺序排列的扩展入口 Path 列表。
        state_root: 传给注册回调的状态目录，调用前解析成绝对路径。
        expected: 可选的原计划清单，核对文件数量、顺序、文件名与版本兼容性。
        strict: 为真时要求入口、已登记依赖和已声明版本与原计划一致。
        inventory: 可选的本地目标清单字典，供接受 inventory 参数的插件绑定本地连接信息。

    Returns:
        按加载顺序排列的扩展清单列表，发生漂移的条目附带 drift 字段。

    Raises:
        ValueError: 清单长度、文件名或扩展名不匹配，版本非法或主版本不兼容，strict 模式下字节变化，或注册键冲突。
    """
    manifests = []
    if expected is not None and len(expected) != len(paths):
        raise ValueError("supply the extension files used when resolving the plan")
    for i, path in enumerate(paths):
        resolved = Path(path).resolve()
        pin = expected[i] if expected is not None else None
        if pin and resolved.name != pin["file"]:
            raise ValueError(f"expected extension {pin['file']}, got {resolved.name}")
        module, manifest = load_extension(resolved, pin, strict=strict)
        sig = inspect.signature(module.register)
        accepts_inventory = (
            "inventory" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        )
        kwargs = {"state_root": state_root.resolve()}
        if accepts_inventory:
            kwargs["inventory"] = inventory
        module.register(registry, **kwargs)
        for adapter in registry.adapters.values():
            pin_fn = getattr(adapter, "_pin_extension", None)
            if callable(pin_fn) and getattr(adapter, "extension", None) == resolved:
                pin_fn(module, manifest["sha256"])
        manifests.append(manifest)
    return manifests
