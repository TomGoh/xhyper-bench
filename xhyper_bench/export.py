"""Publish and read self-contained, checksummed benchmark snapshots."""
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from .files import encoded, publish

TABLES = ("slots", "attempts", "operations", "events", "checks", "metrics", "evidence")


def _object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def _parse(line):
    obj = json.loads(line, object_pairs_hook=_object)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    encoded(obj)  # Also reject overflow to infinity and non-standard NaN.
    return obj


def _digest(path):
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def _path(root, name):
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


def _raw_path(root, row):
    name = row["path"]
    path = _path(root, name)
    parts = Path(name).parts
    if len(parts) < 4 or parts[0] != "attempts" or parts[2] != "raw":
        raise ValueError(f"invalid evidence path {name}")
    if row.get("attempt_id", parts[1]) != parts[1]:
        raise ValueError(f"evidence owner disagrees with path {name}")
    return path


def _index(rows, key):
    result = {}
    for row in rows:
        value = row[key]
        if value is None or value in result:
            raise ValueError(f"empty or duplicate {key}: {value}")
        result[value] = row
    return result


def _validate_links(snap):
    slots = _index(snap["slots"], "slot_id")
    attempts = _index(snap["attempts"], "attempt_id")
    operations = _index(snap["operations"], "operation_id")
    evidence = _index(snap["evidence"], "path")
    events = _index(snap["events"], "event_seq")
    if "slots" in snap["plan"]:
        planned = _index(snap["plan"]["slots"], "slot_id")
        if planned.keys() != slots.keys():
            raise ValueError("exported slots do not cover the frozen plan")
        for sid, original in planned.items():
            if any(encoded(slots[sid].get(k)) != encoded(v) for k, v in original.items()):
                raise ValueError(f"slot differs from frozen plan: {sid}")
    attempt_numbers = set()
    for attempt in attempts.values():
        key = (attempt["slot_id"], attempt["attempt_no"])
        if (key[0] not in slots or type(key[1]) is not int or key[1] < 1
                or key in attempt_numbers):
            raise ValueError(f"invalid slot or attempt number {key}")
        attempt_numbers.add(key)
        if type(attempt.get("authorized")) is not bool or type(attempt.get("completed")) is not bool:
            raise ValueError(f"invalid authorization or completion flag: {key}")
        if key[1] == 1 and attempt.get("retry_of") is not None:
            raise ValueError(f"first attempt has a retry parent: {key}")
        previous = attempts.get(attempt.get("retry_of"))
        if key[1] > 1 and (not previous or previous["slot_id"] != key[0]
                            or previous["attempt_no"] >= key[1]):
            raise ValueError(f"invalid retry parent for {key}")
    measurements = set()
    for row in snap["metrics"]:
        key = (row["attempt_id"], row["metric_id"], row["metric_version"],
               row.get("window"), row.get("observation_index", 0))
        if key in measurements:
            raise ValueError(f"duplicate metric observation {key}")
        measurements.add(key)
    for table in TABLES:
        for row in snap[table]:
            aid = row.get("attempt_id")
            if row.get("plan_id", snap["plan"]["plan_id"]) != snap["plan"]["plan_id"]:
                raise ValueError("row belongs to another plan")
            if aid is not None and aid not in attempts:
                raise ValueError(f"unknown attempt {aid}")
            if table in ("checks", "metrics", "operations", "evidence") and aid is None:
                raise ValueError(f"missing owner for {table} row")
            if aid is not None and row.get("slot_id", attempts[aid]["slot_id"]) != attempts[aid]["slot_id"]:
                raise ValueError(f"slot owner mismatch for {aid}")
            for ref in row.get("event_refs", []):
                if ref not in events or (aid and events[ref].get("attempt_id") != aid):
                    raise ValueError(f"unresolved or misattributed event {ref}")
            for ref in row.get("evidence_refs", []):
                if ref not in evidence or (aid and evidence[ref]["attempt_id"] != aid):
                    raise ValueError(f"unresolved or misattributed evidence {ref}")
            operation_refs = list(row.get("operation_refs", []))
            if row.get("operation_id") is not None:
                operation_refs.append(row["operation_id"])
            for ref in operation_refs:
                op = operations.get(ref)
                if op is None or op["attempt_id"] != aid:
                    raise ValueError(f"unresolved or misattributed operation {ref}")


def read_snapshot(root):
    """Validate the whole portable directory before returning any record."""
    root = Path(root)
    manifest = _path(root, "SHA256SUMS")
    digests = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if not match:
            raise ValueError("invalid checksum entry")
        digest, name = match.groups()
        path = _path(root, name)
        if name in digests or not path.is_file() or _digest(path) != digest:
            raise ValueError(f"duplicate, missing, or corrupted file {name}")
        digests[name] = digest

    required = {"plan.json", "snapshot.json", *(t + ".jsonl" for t in TABLES)}
    if not required <= digests.keys():
        raise ValueError("missing required checksum entries")
    plan = _parse((root / "plan.json").read_bytes())
    meta = _parse((root / "snapshot.json").read_bytes())
    if (type(meta.get("schema_version")) is not int or meta["schema_version"] != 1 or meta["plan_id"] != plan["plan_id"]
            or meta["plan_sha256"] != digests["plan.json"]
            or type(meta["revision"]) is not int or meta["revision"] < 0):
        raise ValueError("inconsistent snapshot header")
    snap = {**meta, "plan": plan}
    for name in TABLES:
        filename = name + ".jsonl"
        with (root / filename).open("rb") as handle:
            snap[name] = [_parse(line) for line in handle]
        count = meta["row_counts"].get(filename)
        if type(count) is not int or len(snap[name]) != count:
            raise ValueError(f"row count mismatch for {filename}")
    for row in snap["evidence"]:
        path = _raw_path(root, row)
        if digests.get(row["path"]) != row["sha256"] or path.stat().st_size != row["size"]:
            raise ValueError(f"evidence mismatch for {row['path']}")
        required.add(row["path"])
    actual = set()
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"unexpected file type at {path}")
        if path.is_file():
            actual.add(path.relative_to(root).as_posix())
    if set(digests) != required or actual != required | {"SHA256SUMS"}:
        raise ValueError("snapshot contains unindexed files")
    _validate_links(snap)
    return snap


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish_directory(staging, destination, sums):
    for path in sorted(staging.rglob("*"), reverse=True):
        _sync(path)
    _sync(staging)
    if not destination.is_symlink() and (not destination.exists()
                                         or destination.is_dir() and not any(destination.iterdir())):
        try:
            staging.rename(destination)
            _sync(destination.parent)
            return
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
    if destination.is_symlink() or not destination.is_dir():
        raise ValueError(f"destination already exists: {destination}")
    read_snapshot(destination)
    if (destination / "SHA256SUMS").read_bytes() != sums:
        raise ValueError(f"conflicting existing export: {destination}")


def _advance_current(raw_root, revision):
    # Directory lock serializes concurrent exporters only during the pointer update.
    fd = os.open(raw_root / "exports", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        pointer = _path(raw_root, "CURRENT")
        if pointer.exists():
            current = pointer.read_text(encoding="ascii").strip()
            if not re.fullmatch(r"0|[1-9][0-9]*", current):
                raise ValueError("invalid current snapshot revision")
            if revision <= int(current):
                return
        publish(pointer, f"{revision}\n".encode(), replace=True)
    finally:
        os.close(fd)


def export_snapshot(snapshot, raw_root, destination):
    """Archive a revision, advance CURRENT monotonically, and publish a portable copy."""
    destination = Path(destination).absolute()
    raw_root = Path(raw_root).absolute()
    revision = snapshot["revision"]
    if type(revision) is not int or revision < 0:
        raise ValueError("invalid revision")
    archive = _path(raw_root, f"exports/{revision}")
    if destination.resolve().is_relative_to(raw_root.resolve()) and destination != archive:
        raise ValueError("choose a portable destination outside the active run directory")
    archive.parent.mkdir(parents=True, exist_ok=True)
    _sync(raw_root)
    staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=archive.parent))
    try:
        plan = snapshot["plan"]
        plan_bytes = encoded(plan)
        local_plan = _path(raw_root, "plan.json")
        if local_plan.exists():
            plan_bytes = local_plan.read_bytes()
            if _parse(plan_bytes) != plan:
                raise ValueError("stored plan differs from the ledger")
        (staging / "plan.json").write_bytes(plan_bytes)
        digest = hashlib.sha256(plan_bytes).hexdigest()
        if snapshot.get("plan_sha256", digest) != digest:
            raise ValueError("stored plan digest differs from the ledger")
        counts = {}
        for name in TABLES:
            filename = name + ".jsonl"
            with (staging / filename).open("wb") as handle:
                for row in snapshot[name]:
                    handle.write(encoded(row))
            counts[filename] = len(snapshot[name])
        meta = {"schema_version": 1, "plan_id": plan["plan_id"], "plan_sha256": digest,
                "revision": snapshot["revision"], "row_counts": counts}
        if "state" in snapshot:
            meta["state"] = snapshot["state"]
        (staging / "snapshot.json").write_bytes(encoded(meta))
        for row in snapshot["evidence"]:
            source = _raw_path(raw_root, row)
            dest = _raw_path(staging, row)
            if not source.is_file() or dest.exists():
                raise ValueError(f"missing or duplicate evidence {row['path']}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)

        sums = "".join(f"{_digest(p)}  {p.relative_to(staging)}\n"
                       for p in sorted(staging.rglob("*")) if p.is_file())
        (staging / "SHA256SUMS").write_text(sums, encoding="utf-8")
        read_snapshot(staging)
        _publish_directory(staging, archive, sums.encode())
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    _advance_current(raw_root, revision)
    if destination == archive:
        return destination
    if destination.is_dir() and not destination.is_symlink() and any(destination.iterdir()):
        read_snapshot(destination)
        if (destination / "SHA256SUMS").read_bytes() != sums.encode():
            raise ValueError(f"conflicting existing export: {destination}")
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".export-", dir=destination.parent) as temp:
        portable = Path(temp) / "snapshot"
        shutil.copytree(archive, portable)
        read_snapshot(portable)
        _publish_directory(portable, destination, sums.encode())
    return destination
