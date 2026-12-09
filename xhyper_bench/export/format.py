"""规定快照磁盘格式与读写两端共用的路径约束。

plan.json 保存冻结计划，snapshot.json 记录格式版本、修订号、计划摘要与表行数。
每张表使用一个 JSON Lines 文件。SHA256SUMS 为这些文件和原始证据登记 SHA-256。
相对路径解析会逐段检查符号链接，证据路径还包含所属尝试的标识。
"""
import hashlib
import json
from pathlib import Path

from ..files import encoded


FORMAT_VERSION = 1
PLAN_FILE = "plan.json"
METADATA_FILE = "snapshot.json"
CHECKSUM_FILE = "SHA256SUMS"
TABLES = ("slots", "attempts", "operations", "events", "checks", "metrics", "evidence")
TABLE_FILES = {name: name + ".jsonl" for name in TABLES}


def _object(pairs):
    """从 JSON 解码器给出的键值对重建对象，并检出同一层的重复键。

    Args:
        pairs: 单个 JSON 对象按出现顺序提供的键值对。

    Returns:
        保留读入顺序的字段字典。

    Raises:
        ValueError: 对象中同一个键出现多次。
    """
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def parse_object(line):
    """把一条快照记录解码为具有有限数值的 JSON 对象。

    Args:
        line: 单个 JSON 文档的文本或字节，适用于计划、元数据或表中的一行。

    Returns:
        解码后的字典；嵌套对象同样经过重复键检查。

    Raises:
        ValueError: JSON 无法解码、根节点不是对象、键重复，或数值含无穷值或 NaN。
    """
    obj = json.loads(line, object_pairs_hook=_object)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    encoded(obj)  # Also reject overflow to infinity and non-standard NaN.
    return obj


def file_digest(path):
    """分块读取文件，计算磁盘上原始字节的 SHA-256。

    Args:
        path: 要读取的文件路径对象。

    Returns:
        64 个小写十六进制字符构成的摘要。每次最多读取 1 MiB。

    Raises:
        OSError: 文件无法打开或读取。
    """
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def snapshot_path(root, name):
    """按快照的相对路径规则解析一个成员名，并检查已有路径组件。

    Args:
        root: 调用方选定的快照或运行目录。
        name: 清单、证据行或发布器给出的规范 POSIX 相对路径字符串。

    Returns:
        root 下拼接得到的路径对象，末级路径可尚未创建。

    Raises:
        ValueError: 名称为空、形式不规范、越出父目录，含反斜杠或控制字符，
            或 root 之下的某一级组件是符号链接。
    """
    if (not isinstance(name, str) or not name or Path(name).as_posix() != name
            or Path(name).is_absolute() or ".." in Path(name).parts
            or "\\" in name or any(ord(ch) < 32 for ch in name)):
        raise ValueError(f"invalid relative snapshot path {name!r}")
    path = root
    for part in Path(name).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"symlink in snapshot path {name}")
    return path


def evidence_path(root, row):
    """解析尝试的原始证据文件路径，同时核对路径中的归属信息。

    Args:
        root: 证据相对定位的运行、暂存或导出目录。
        row: 具有 path 字段的证据记录。提供 attempt_id 时须与路径一致。

    Returns:
        形如 attempts/<attempt_id>/raw/<成员名> 的实际文件路径。

    Raises:
        ValueError: 相对路径、原始证据目录结构或所属尝试不合法。
        KeyError: 证据行缺少 path 字段。
    """
    name = row["path"]
    path = snapshot_path(root, name)
    parts = Path(name).parts
    if len(parts) < 4 or parts[0] != "attempts" or parts[2] != "raw":
        raise ValueError(f"invalid evidence path {name}")
    if row.get("attempt_id", parts[1]) != parts[1]:
        raise ValueError(f"evidence owner disagrees with path {name}")
    return path
