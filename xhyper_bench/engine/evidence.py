"""Durable, write-once run files and preservation of conflicting source bytes."""
from ..files import digest, mkdir_durable, publish


def publish_file(path, data):
    """Link only after data is durable. Reconcile a matching orphaned file."""
    mkdir_durable(path.parent)
    publish(path, data)


class EvidenceConflict(Exception):
    """The alternate bytes are durable; the caller must index the conflict and retain the claim."""

    def __init__(self, key, entry):
        super().__init__(entry["path"])
        self.key = key
        self.entry = entry


def publish_raw(run_dir, base, raw):
    files = {}
    raw_dir = f"attempts/{base['attempt_id']}/raw"
    for key, value in raw.items():
        path = f"{raw_dir}/{key}"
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
