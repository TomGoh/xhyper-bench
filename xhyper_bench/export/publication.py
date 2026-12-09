"""将完整目录发布到最终名称，并串行更新活动修订指针。

发布先同步暂存内容，再在同一文件系统重命名并同步父目录。并发写入同一目录时，
调用方只有在现存内容与给定清单一致时才能复用结果。CURRENT 的单调更新单独对
exports 目录加排他锁，旧修订仍可留下自己的归档。
"""
import errno
import fcntl
import os
import re

from ..files import publish
from .format import snapshot_path
from .reader import verify_existing


def sync(path):
    """打开指定文件或目录，调用 fsync 后关闭描述符。

    Args:
        path: 已存在且可打开的文件或目录。

    Raises:
        OSError: 文件系统未能打开、同步或关闭该路径。
    """
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_directory(staging, destination, sums):
    """以重命名发布已校验目录，遇到并发发布时验证获胜方的内容。

    Args:
        staging: 目标同一文件系统上的暂存目录。成功重命名会转移整个目录。
        destination: 最终目录路径，可以尚不存在或为空目录。
        sums: 预期的 SHA256SUMS 原始字节，用于核对已发布的目录。

    Raises:
        ValueError: 目标是符号链接、不是目录，或已发布快照无法通过全量校验和清单比对。
        OSError: 同步或重命名失败。
    """
    for path in sorted(staging.rglob("*"), reverse=True):
        sync(path)
    sync(staging)
    if not destination.is_symlink() and (not destination.exists()
                                         or destination.is_dir() and not any(destination.iterdir())):
        try:
            staging.rename(destination)
            sync(destination.parent)
            return
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError(f"destination already exists: {destination}")
    verify_existing(destination, sums)


def advance_current(raw_root, revision):
    # Directory lock serializes concurrent exporters only during the pointer update.
    """在目录锁内将运行目录的 CURRENT 指向已归档的更高修订。

    Args:
        raw_root: 含 exports 目录及可选 CURRENT 文件的计划运行目录。
        revision: 写入器已验证的非负整数修订。小于或等于当前值时直接返回。

    Raises:
        ValueError: 已有指针不是规范的非负十进制整数，或路径包含符号链接。
        OSError: 读取、加锁或原子更新指针失败。
    """
    fd = os.open(raw_root / "exports", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        pointer = snapshot_path(raw_root, "CURRENT")
        if pointer.exists():
            current = pointer.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"0|[1-9][0-9]*", current):
                raise ValueError("invalid current snapshot revision")
            if revision <= int(current):
                return
        publish(pointer, f"{revision}\n".encode(), replace=True)
    finally:
        os.close(fd)
