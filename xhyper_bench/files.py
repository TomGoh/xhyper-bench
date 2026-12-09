"""控制端共享的严格 JSON 编解码、摘要与文件发布原语。

计划及回执使用稳定的 UTF-8 字节表示。发布先同步临时文件，再创建最终名称并同步父目录。需要整条目录链具备持久性时，调用方先用 mkdir_durable 建立目录。
"""
import hashlib
import json
import math
import os
import tempfile
from pathlib import Path


def _unique(pairs):
    """将 JSON 对象成员转换成字典，在覆盖前检查重名字段。

    Args:
        pairs: 解码器按文本顺序提供的键值对。

    Returns:
        保留字段及其值的字典。

    Raises:
        ValueError: 同一对象中出现重复的键。
    """
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key: {key}")
        obj[key] = value
    return obj


def _float(s):
    """将 JSON 数值词法单元解析为有限浮点数。

    Args:
        s: 解码器传入的浮点或常量字符串。

    Returns:
        Python float。

    Raises:
        ValueError: 转换结果为 NaN 或无穷，或不能转换为浮点数。
    """
    result = float(s)
    if not math.isfinite(result):
        raise ValueError(f"non-finite JSON number: {s}")
    return result


def read_json(path):
    """从 UTF-8 文件读取一个 JSON 值，检查重复键和非有限浮点数。

    Args:
        path: 文件路径。

    Returns:
        解码后的对象、数组或标量。

    Raises:
        ValueError: JSON 非法、含重复字段、字符编码错误或数值超出有限范围。
        OSError: 文件读取失败。
    """
    return json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique,
                      parse_float=_float, parse_constant=_float)


def encoded(value):
    """为冻结、入账或导出产生稳定的 JSON 字节。对象按键排序、使用紧凑分隔符，保留 Unicode 字符并附加一个换行。

    Args:
        value: 可由标准 JSON 编码的对象。

    Returns:
        确定的 UTF-8 bytes，可直接写盘或计算摘要。

    Raises:
        TypeError: 对象无法由 JSON 编码。
        ValueError: 对象引用成环或包含非有限浮点数。
    """
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode()


def digest(data):
    """计算调用方实际提供的字节序列的 SHA-256。

    Args:
        data: 支持缓冲区协议的输入，通常为编码过的计划或文件原始字节。

    Returns:
        由 64 个小写十六进制字符组成的摘要字符串。
    """
    return hashlib.sha256(data).hexdigest()


def sync_directory(directory):
    """打开目录并执行 fsync，使刚发布的目录项进入文件系统的持久化边界。

    Args:
        directory: 已经存在的目录路径。

    Raises:
        OSError: 路径不是可打开的目录，或文件系统同步失败。
    """
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def mkdir_durable(directory):
    """递归创建缺失的目录层级，每新建一层就同步其父目录。

    Args:
        directory: 目标 Path。新目录的模式参数为 0o700，已存在的路径直接返回。

    Raises:
        OSError: 无法创建目录或同步父目录。
    """
    if not directory.exists():
        mkdir_durable(directory.parent)
        directory.mkdir(mode=0o700, exist_ok=True)
        sync_directory(directory.parent)


def publish(path, data, *, replace=False):
    """写入同目录临时文件并 fsync，再通过硬链接或原子替换发布完整字节。

    Args:
        path: 目标文件路径，父目录按需创建。
        data: 待持久化的 bytes。
        replace: 为 True 时原子替换目标；默认接受已有的相同内容，保留已有文件。

    Raises:
        ValueError: 默认模式下，目标文件存在且内容不同。
        OSError: 创建、写入、同步、链接或替换失败。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            if replace:
                os.replace(tmp, path)
            else:
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    if path.read_bytes() != data:
                        raise ValueError(f"conflicting file: {path}") from None
            sync_directory(path.parent)
        finally:
            tmp.unlink(missing_ok=True)
