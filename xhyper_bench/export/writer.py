"""Serialize ledger snapshots and export verified copies for offline analysis."""
import shutil
import tempfile
from pathlib import Path

from ..files import digest, encoded
from .format import (
    CHECKSUM_FILE, FORMAT_VERSION, METADATA_FILE, PLAN_FILE, TABLE_FILES, evidence_path,
    file_digest, parse_object, snapshot_path,
)
from .publication import advance_current, publish_directory, sync
from .reader import read_snapshot, verify_existing


def _write_snapshot(snapshot, raw_root, staging):
    plan = snapshot["plan"]
    plan_bytes = encoded(plan)
    local_plan = snapshot_path(raw_root, PLAN_FILE)
    if local_plan.exists():
        plan_bytes = local_plan.read_bytes()
        if parse_object(plan_bytes) != plan:
            raise ValueError("stored plan differs from the ledger")
    (staging / PLAN_FILE).write_bytes(plan_bytes)
    plan_digest = digest(plan_bytes)
    if snapshot.get("plan_sha256", plan_digest) != plan_digest:
        raise ValueError("stored plan digest differs from the ledger")
    counts = {}
    for name, filename in TABLE_FILES.items():
        with (staging / filename).open("wb") as handle:
            for row in snapshot[name]:
                handle.write(encoded(row))
        counts[filename] = len(snapshot[name])
    meta = {"schema_version": FORMAT_VERSION, "plan_id": plan["plan_id"], "plan_sha256": plan_digest,
            "revision": snapshot["revision"], "row_counts": counts}
    if "state" in snapshot:
        meta["state"] = snapshot["state"]
    (staging / METADATA_FILE).write_bytes(encoded(meta))
    for row in snapshot["evidence"]:
        source = evidence_path(raw_root, row)
        dest = evidence_path(staging, row)
        if not source.is_file() or dest.exists():
            raise ValueError(f"missing or duplicate evidence {row['path']}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)

    sums = "".join(f"{file_digest(p)}  {p.relative_to(staging)}\n"
                   for p in sorted(staging.rglob("*")) if p.is_file())
    (staging / CHECKSUM_FILE).write_text(sums, encoding="utf-8")
    return sums.encode()


def export_snapshot(snapshot, raw_root, destination):
    """Archive a revision, advance CURRENT monotonically, and publish a portable copy."""
    destination = Path(destination).absolute()
    raw_root = Path(raw_root).absolute()
    revision = snapshot["revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError("invalid revision")
    archive = snapshot_path(raw_root, f"exports/{revision}")
    if destination.resolve().is_relative_to(raw_root.resolve()) and destination != archive:
        raise ValueError("choose a portable destination outside the active run directory")
    archive.parent.mkdir(parents=True, exist_ok=True)
    sync(raw_root)
    staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=archive.parent))
    try:
        sums = _write_snapshot(snapshot, raw_root, staging)
        read_snapshot(staging)
        publish_directory(staging, archive, sums)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    advance_current(raw_root, revision)
    if destination == archive:
        return destination
    if destination.is_dir() and not destination.is_symlink() and any(destination.iterdir()):
        verify_existing(destination, sums)
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=destination.parent) as temp:
        portable = Path(temp) / "snapshot"
        shutil.copytree(archive, portable)
        read_snapshot(portable)
        publish_directory(portable, destination, sums)
    return destination
