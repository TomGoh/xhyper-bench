"""Durably publish verified directories and serialize updates to the active revision."""
import errno
import fcntl
import os
import re

from ..files import publish
from .format import snapshot_path
from .reader import verify_existing


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_directory(staging, destination, sums):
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
