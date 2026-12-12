"""保存计划文件与尝试的原始证据，供中断恢复和离线核验。

写入使用只创建一次的文件名。同名内容不同会产生按散列命名的冲突副本。支持直接传入
bytes 或本地文件 Path（流式分块拷贝与增量 SHA-256，避免大文件常驻内存）。调用方负责将
返回的索引或冲突条目写入账本，使文件发布与数据库提交之间的中断可以对账。
"""
import hashlib
import os
from pathlib import Path
import tempfile

from ..files import digest, mkdir_durable, publish, sync_directory

_CHUNK_SIZE = 64 * 1024


class _StreamConflict(Exception):
    """内部异常：流式发布发现目标已存在且字节内容不同，同时携带已算出的摘要与长度。"""

    def __init__(self, sha, size):
        super().__init__(sha)
        self.sha = sha
        self.size = size


def _files_equal(left: Path, right: Path) -> bool:
    """以固定分块流式比较两个文件的全部字节，避免把大文件整块读入内存。"""
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as fl, right.open("rb") as fr:
        while True:
            a = fl.read(_CHUNK_SIZE)
            b = fr.read(_CHUNK_SIZE)
            if a != b:
                return False
            if not a:
                return True


def _publish_stream(target_path: Path, source_path: Path, conflict_target=None) -> tuple[str, int]:
    """流式复制本地文件到目标位置并增量计算 SHA-256；冲突时直接复用已同步的临时文件发布冲突副本。"""
    target_path = Path(target_path)
    if target_path.exists():
        try:
            if source_path.resolve() == target_path.resolve():
                hasher = hashlib.sha256()
                size = 0
                with target_path.open("rb") as existing:
                    while True:
                        chunk = existing.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        hasher.update(chunk)
                        size += len(chunk)
                return hasher.hexdigest(), size
        except OSError:
            pass
    mkdir_durable(target_path.parent)
    hasher = hashlib.sha256()
    size = 0
    with tempfile.NamedTemporaryFile(dir=target_path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            with source_path.open("rb") as src:
                while True:
                    chunk = src.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    size += len(chunk)
                    stream.write(chunk)
            stream.flush()
            os.fsync(stream.fileno())
            sha = hasher.hexdigest()
            try:
                os.link(tmp, target_path)
            except FileExistsError:
                if not _files_equal(target_path, tmp):
                    if conflict_target is not None:
                        conflict_path = Path(conflict_target(sha))
                        mkdir_durable(conflict_path.parent)
                        try:
                            os.link(tmp, conflict_path)
                        except FileExistsError:
                            if not _files_equal(conflict_path, tmp):
                                raise ValueError(f"conflicting file: {conflict_path}") from None
                        sync_directory(conflict_path.parent)
                    raise _StreamConflict(sha, size) from None
            sync_directory(target_path.parent)
            return sha, size
        finally:
            tmp.unlink(missing_ok=True)


def publish_file(path, data):
    """持久化创建父目录并原子发布完整字节，相同路径和相同内容可以重放。

    Args:
        path: 计划文件或证据文件的目标 Path。
        data: 应保留的完整 bytes。

    Raises:
        ValueError: 已有文件的字节与本次输入不同。
        OSError: 创建目录、写入、链接、读取或同步文件失败。
    """
    mkdir_durable(path.parent)
    publish(path, data)


class EvidenceConflict(Exception):
    """告知账本层同名证据的另一份内容已经落盘。

    Attributes:
        key: 冲突副本相对本次 raw 目录的索引键，含替代内容的散列。
        entry: 可直接登记的证据行，包括新路径、大小、散列和指向原始路径的 conflicts_with_path。
    """

    def __init__(self, key, entry):
        """携带调用方必须入账的冲突位置，同时将副本路径用作异常消息。

        Args:
            key: raw 目录内的冲突副本键。
            entry: 已发布副本的证据字典，必须包含 path。
        """
        super().__init__(entry["path"])
        self.key = key
        self.entry = entry


def publish_raw(run_dir, base, raw):
    """把本次回执的原始字节或本地文件路径按名称写入尝试目录，并计算逐文件证据索引。

    Args:
        run_dir: 本计划的文件根目录。
        base: 尝试、操作及计划格等归属字段，其中 attempt_id 用于构造目录名。
        raw: 经 receipts 校验的相对名称到 bytes 或本地文件 Path 的映射。

    Returns:
        逻辑名称到证据行的字典。每行含相对计划根的 path、SHA-256、字节数和归属字段。

    Raises:
        EvidenceConflict: 同名原文件内容不同。函数先发布冲突副本，再抛出带索引信息的异常。
        OSError: 文件系统无法完成证据发布。此前成功发布的文件可以在对账时复用。
    """
    files = {}
    raw_dir = f"attempts/{base['attempt_id']}/raw"
    for key, value in raw.items():
        path = f"{raw_dir}/{key}"
        if isinstance(value, Path):
            try:
                sha, size = _publish_stream(
                    run_dir / path,
                    value,
                    conflict_target=lambda h, k=key: run_dir / f"{raw_dir}/.conflicts/{h}/{k}",
                )
            except _StreamConflict as exc:
                sha, size = exc.sha, exc.size
                conflict_key = f".conflicts/{sha}/{key}"
                conflict_path = f"{raw_dir}/{conflict_key}"
                entry = dict(base, path=conflict_path, conflicts_with_path=path,
                             sha256=sha, size=size)
                raise EvidenceConflict(conflict_key, entry) from None
            files[key] = dict(base, path=path, sha256=sha, size=size)
            continue

        sha = digest(value)
        try:
            publish_file(run_dir / path, value)
        except ValueError:
            # The first bytes may be an unindexed file from a crashed controller.
            conflict_key = f".conflicts/{sha}/{key}"
            conflict_path = f"{raw_dir}/{conflict_key}"
            publish_file(run_dir / conflict_path, value)
            entry = dict(base, path=conflict_path, conflicts_with_path=path,
                         sha256=sha, size=len(value))
            raise EvidenceConflict(conflict_key, entry) from None
        files[key] = dict(base, path=path, sha256=sha, size=len(value))
    return files
