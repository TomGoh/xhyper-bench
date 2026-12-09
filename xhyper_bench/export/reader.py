"""Load a portable revision after verifying the manifest, files and record graph."""
import re
from pathlib import Path

from .format import (
    CHECKSUM_FILE, FORMAT_VERSION, METADATA_FILE, PLAN_FILE, TABLE_FILES, evidence_path,
    file_digest, parse_object, snapshot_path,
)
from .links import validate_links


def _verified_snapshot(root):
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
            or meta["plan_id"] != plan["plan_id"]
            or meta["plan_sha256"] != digests[PLAN_FILE]
            or type(meta["revision"]) is not int or meta["revision"] < 0):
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
        if digests.get(row["path"]) != row["sha256"] or path.stat().st_size != row["size"]:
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
    """Validate the whole portable directory before returning any record."""
    snapshot, _ = _verified_snapshot(Path(root))
    return snapshot


def verify_existing(root, expected_manifest):
    """Accept an existing destination only when its verified contents match."""
    _, manifest = _verified_snapshot(root)
    if manifest != expected_manifest:
        raise ValueError(f"conflicting existing export: {root}")


def latest_snapshots(directories):
    """Select the highest verified revision per plan, rejecting divergent histories."""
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
