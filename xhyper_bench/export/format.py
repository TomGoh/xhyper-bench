"""On-disk names, strict record decoding and path rules shared by both directions."""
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
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key}")
        obj[key] = value
    return obj


def parse_object(line):
    obj = json.loads(line, object_pairs_hook=_object)
    if not isinstance(obj, dict):
        raise ValueError("expected a JSON object")
    encoded(obj)  # Also reject overflow to infinity and non-standard NaN.
    return obj


def file_digest(path):
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def snapshot_path(root, name):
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
    name = row["path"]
    path = snapshot_path(root, name)
    parts = Path(name).parts
    if len(parts) < 4 or parts[0] != "attempts" or parts[2] != "raw":
        raise ValueError(f"invalid evidence path {name}")
    if row.get("attempt_id", parts[1]) != parts[1]:
        raise ValueError(f"evidence owner disagrees with path {name}")
    return path
