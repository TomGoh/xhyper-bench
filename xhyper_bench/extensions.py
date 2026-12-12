"""从明确指定的本地 Python 文件加载可信扩展，记录版本与仓库身份，并检测漂移。

加载器读取一次文件，计算字节摘要用于审计溯源，同时采集可选的语义版本号
（EXTENSION_NAME / EXTENSION_VERSION）与所在 git 仓库/包目录的提交与脏状态信息。
默认情况下，单文件字节变化会记为可追溯的漂移告警而非阻塞恢复，仅在显式启用 strict 模式、
扩展名不符或声明的主版本号不兼容（含移除或非法版本）时拒绝加载。
"""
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


def load_extension(path, expected=None, *, strict=False, include_git=True):
    """编译并执行扩展入口，返回模块、审计清单以及漂移说明。

    Args:
        path: 能解析为本地文件的扩展路径。
        expected: 可选的原计划扩展条目字典或旧式 SHA-256 字符串。
        strict: 为真时要求字节摘要与原计划完全一致；为假时只拦截名称/主版本不兼容并记录漂移。
        include_git: 为真时查询所在目录的 git 提交与脏状态；内部工作进程可设为 False 避免重复开销。

    Returns:
        (module, manifest) 二元组；manifest 包含 file、sha256、可选的 name/version/git 信息及 drift。

    Raises:
        ValueError: strict 模式下字节摘要不符，EXTENSION_NAME 不匹配，或语义版本号非法/被移除/主版本不兼容。
        OSError: 入口文件无法读取。
    """
    path = Path(path).resolve()
    data = path.read_bytes()
    sha = digest(data)
    expected_sha = expected.get("sha256") if isinstance(expected, dict) else expected
    if strict and expected_sha and sha != expected_sha:
        raise ValueError(f"extension changed since plan resolution: {path}")
    name = f"_xhyper_bench_ext_{sha}"
    module = types.ModuleType(name)
    module.__file__ = str(path)
    module.__xhyper_bench_sha256__ = sha
    sys.modules[name] = module
    try:
        exec(compile(data, str(path), "exec"), module.__dict__)
        ext_name = getattr(module, "EXTENSION_NAME", None)
        ext_version = getattr(module, "EXTENSION_VERSION", None)
        if ext_name is not None and (not isinstance(ext_name, str) or not ext_name):
            raise ValueError(f"invalid EXTENSION_NAME in {path.name}")
        if ext_version is not None and _parse_semver(ext_version) is None:
            raise ValueError(f"invalid EXTENSION_VERSION in {path.name}: {ext_version!r}")

        expected_dict = expected if isinstance(expected, dict) else None
        if expected_dict is not None:
            expected_name = expected_dict.get("name")
            if expected_name is not None and ext_name != expected_name:
                raise ValueError(
                    f"extension name mismatch for {path.name}: "
                    f"expected {expected_name!r}, got {ext_name!r}"
                )
            expected_version = expected_dict.get("version")
            if expected_version is not None:
                if ext_version is None:
                    raise ValueError(
                        f"extension version removed for {path.name}: expected {expected_version}"
                    )
                exp_parsed = _parse_semver(expected_version)
                cur_parsed = _parse_semver(ext_version)
                if exp_parsed is None or cur_parsed is None or exp_parsed[0] != cur_parsed[0]:
                    raise ValueError(
                        f"incompatible extension major version for {path.name}: "
                        f"expected {expected_version}, got {ext_version}"
                    )
    except BaseException:
        sys.modules.pop(name, None)
        raise

    commit, dirty = _git_identity(path) if include_git else (None, None)
    manifest = {"file": path.name, "sha256": sha}
    if ext_name is not None:
        manifest["name"] = ext_name
    if ext_version is not None:
        manifest["version"] = ext_version
    if commit is not None:
        manifest["git_commit"] = commit
        if dirty is not None:
            manifest["git_dirty"] = dirty

    expected_dict = expected if isinstance(expected, dict) else None
    expected_commit = expected_dict.get("git_commit") if expected_dict is not None else None
    expected_dirty = expected_dict.get("git_dirty") if expected_dict is not None else None
    sha_changed = bool(expected_sha and sha != expected_sha)
    commit_changed = bool(
        include_git
        and expected_dict is not None
        and (expected_commit is not None or commit is not None)
        and expected_commit != commit
    )
    dirty_changed = bool(
        include_git
        and expected_dict is not None
        and (expected_dirty is not None or dirty is not None)
        and expected_dirty != dirty
    )
    if sha_changed or commit_changed or dirty_changed:
        drift = {
            "expected_sha256": expected_sha,
            "actual_sha256": sha,
            "expected_version": expected_dict.get("version") if expected_dict is not None else None,
            "actual_version": ext_version,
            "expected_git_commit": expected_commit,
            "actual_git_commit": commit,
        }
        if expected_dirty is not None or dirty is not None:
            drift["expected_git_dirty"] = expected_dirty
            drift["actual_git_dirty"] = dirty
        manifest["drift"] = drift
    return module, manifest


def register_extensions(registry, paths, state_root, expected=None, *, strict=False, inventory=None):
    """依次加载插件并调用 register(registry, state_root=...)，返回便携扩展清单。

    若插件的 register 签名接受 inventory 关键字参数（或 **kwargs），同时传入本地 inventory 数据。

    Args:
        registry: 本次解析或执行使用的注册表；各扩展就地添加描述和适配器。
        paths: 按声明顺序排列的扩展入口 Path 列表。
        state_root: 传给注册回调的状态目录，调用前解析成绝对路径。
        expected: 可选的原计划清单，核对文件数量、顺序、文件名与版本兼容性。
        strict: 为真时要求字节摘要与原计划完全一致；默认记录漂移而不阻塞续跑。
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
