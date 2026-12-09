"""Publish and verify self-contained benchmark snapshots."""
from .format import TABLES
from .reader import read_snapshot

__all__ = ["TABLES", "read_snapshot", "export_snapshot"]


def export_snapshot(snapshot, raw_root, destination):
    """Publish a verified export. Offline readers need only the format and reader."""
    from .writer import export_snapshot as write_snapshot
    return write_snapshot(snapshot, raw_root, destination)
