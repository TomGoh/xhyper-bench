"""从明确指定的本地 Python 文件加载可信扩展，并按计划清单核对身份。

加载器读取一次文件，对同一份字节计算 SHA-256 并编译执行。清单描述入口文件；该文件引用的产物和第三方代码由相应部署与适配器记录。
"""
import sys
import types
from pathlib import Path

from .files import digest


def load_extension(path, expected=None):
    """以入口文件的 SHA-256 生成模块名，编译并执行已读入的字节。执行异常时从 sys.modules 删除本次条目。

    Args:
        path: 能解析为本地文件的扩展路径。
        expected: 可选的预期 SHA-256 十六进制串；给定非空值时在执行前校验。

    Returns:
        已执行的 Python 模块与实际摘要的二元组。

    Raises:
        ValueError: 文件摘要与期望不符。
        OSError: 入口文件无法读取。
        SyntaxError: 入口文件无法编译；扩展在导入时抛出的其他异常也向上传播。
    """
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
    """依次加载插件并调用 register(registry, state_root=...)，使后装载的入口能引用先前登记的描述。

    Args:
        registry: 本次解析或执行使用的注册表；各扩展就地添加描述和适配器。
        paths: 按声明顺序排列的扩展入口 Path 列表。
        state_root: 传给注册回调的状态目录，调用前解析成绝对路径。
        expected: 可选的原计划清单，用来核对文件数量、顺序、文件名和摘要。

    Returns:
        按同样顺序记录 file 与 sha256 的便携清单。

    Raises:
        ValueError: 清单不一致，或某项登记与已注册的键冲突。
    """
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
