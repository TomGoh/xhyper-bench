"""读取并验证独立快照，按计划选择调用方提交的最新修订。

验证依次覆盖清单、实际文件、头部、表行数、原始证据和跨表引用。返回快照
和清单的内部接口也供发布器处理已有目录，确保幂等比较使用确切清单字节。
"""
import re
from pathlib import Path

from .format import (
    CHECKSUM_FILE, FORMAT_VERSION, METADATA_FILE, PLAN_FILE, TABLE_FILES, evidence_path,
    file_digest, parse_object, snapshot_path,
)
from .links import validate_links


def _verified_snapshot(root):
    """验证目录的文件和记录图，并保留用于修订比对的原始清单。

    Args:
        root: 包含 SHA256SUMS、计划、快照头、表文件及引用证据的目录路径对象。

    Returns:
        二元组 (快照字典, 清单字节)。字典包含头部字段、plan 以及七张表的行列表。

    Raises:
        ValueError: 清单、摘要、文件集合、路径、元数据、行数或引用不一致。
        KeyError: 快照缺少校验所需字段。
        OSError: 无法读取目录或其中的文件。
    """
    manifest = snapshot_path(root, CHECKSUM_FILE).read_bytes()
    digests = {}
    for line in manifest.decode("utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not match:
            raise ValueError("invalid checksum entry")
        digest, name = match.groups()
        path = snapshot_path(root, name)
        if name in digests or not path.is_file() or file_digest(path) != digest:
            raise ValueError(f"duplicate, missing, or corrupted file {name}")
        digests[name] = digest

    required = {PLAN_FILE, METADATA_FILE, *TABLE_FILES.values()}
    if not required <= digests.keys():
        raise ValueError("missing required checksum entries")
    plan = parse_object((root / PLAN_FILE).read_bytes())
    meta = parse_object((root / METADATA_FILE).read_bytes())
    if (type(meta.get("schema_version")) is not int or meta["schema_version"] != FORMAT_VERSION
            or not isinstance(plan.get("plan_id"), str) or not plan["plan_id"].strip()
            or meta.get("plan_id") != plan["plan_id"] or meta.get("plan_sha256") != digests[PLAN_FILE]
            or not isinstance(meta.get("row_counts"), dict)
            or type(meta.get("revision")) is not int or meta["revision"] < 0):
        raise ValueError("inconsistent snapshot header")
    snap = {**meta, "plan": plan}
    for name, filename in TABLE_FILES.items():
        with (root / filename).open("rb") as handle:
            snap[name] = [parse_object(line) for line in handle]
        count = meta["row_counts"].get(filename)
        if type(count) is not int or len(snap[name]) != count:
            raise ValueError(f"row count mismatch for {filename}")
    for row in snap["evidence"]:
        path = evidence_path(root, row)
        if (row["path"] not in digests or digests[row["path"]] != row.get("sha256")
                or type(row.get("size")) is not int or path.stat().st_size != row["size"]):
            raise ValueError(f"evidence mismatch for {row['path']}")
        required.add(row["path"])
    actual = set()
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"unexpected file type at {path}")
        if path.is_file():
            actual.add(path.relative_to(root).as_posix())
    if set(digests) != required or actual != required | {CHECKSUM_FILE}:
        raise ValueError("snapshot contains unindexed files")
    validate_links(snap)
    return snap, manifest


def read_snapshot(root):
    """在所有校验完成后把一份可复制的实验快照读入内存。

    Args:
        root: 单个导出目录的字符串或路径对象。

    Returns:
        带冻结计划、修订、记录表与元数据的字典。原始证据以经过核验的相对路径标识。

    Raises:
        ValueError: 快照格式或完整性检查失败。
        KeyError: 缺少必填记录字段。
        OSError: 无法读取快照文件。
    """
    snapshot, _ = _verified_snapshot(Path(root))
    return snapshot


def verify_existing(root, expected_manifest):
    """重新读取并校验一个现存目的目录，再比对两份清单的完整字节。

    Args:
        root: 已经发布快照的目录路径对象。
        expected_manifest: 本次暂存快照生成的 SHA256SUMS 字节。

    Raises:
        ValueError: 现存目录损坏，或完整清单与预期有差异。
        KeyError: 现存快照缺少必填字段。
        OSError: 无法读取现存目录。
    """
    _, manifest = _verified_snapshot(root)
    if manifest != expected_manifest:
        raise ValueError(f"conflicting existing export: {root}")


def latest_snapshots(directories):
    """逐份校验输入目录，按计划去重并保留最高修订。

    Args:
        directories: 要纳入本次分析的导出目录序列。

    Returns:
        以 plan_id 为键、以 (快照字典, 目录路径) 为值的字典。同修订的相同
        副本保留首次遇到的路径。

    Raises:
        ValueError: 任一快照损坏，同一计划标识对应不同计划摘要，或同一
            计划同一修订出现不同清单。
        OSError: 任一输入目录无法读取。
    """
    latest, revisions, plans = {}, {}, {}
    for directory in directories:
        path = Path(directory)
        snap, manifest = _verified_snapshot(path)
        pid, rev = snap["plan_id"], snap["revision"]
        if plans.setdefault(pid, snap["plan_sha256"]) != snap["plan_sha256"]:
            raise ValueError(f"conflicting frozen plans for {pid}")
        if revisions.setdefault((pid, rev), manifest) != manifest:
            raise ValueError(f"conflicting snapshots for {pid} revision {rev}")
        if pid not in latest or rev > latest[pid][0]["revision"]:
            latest[pid] = (snap, path)
    return latest
