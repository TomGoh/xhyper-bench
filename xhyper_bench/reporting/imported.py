"""Bundle a read-only external export with its referenced files, then replay all decisions."""
import argparse
import json
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory

from ..files import digest, encoded, publish
from ..workloads.coexistence import object_json
from . import admission


def _records(data):
    rows = [object_json(line) for line in data.decode().splitlines()]
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("expected one record per line")
    return rows


def _decide(root, rows, manifest):
    decisions = admission.admit(rows, root, manifest)
    groups = {}
    for record, decision in zip(rows, decisions):
        for name, metric in decision["metrics"].items():
            if metric["eligible"]:
                key = (record["batch_id"], record["case"], record["frontend_group"],
                       record["kernel"], record["condition_sha256"], record.get("elapsed_scope"), name, metric["unit"])
                groups.setdefault(key, {}).setdefault(record["boot_id"], []).append(metric["value"])
    scores = []
    for key, boots in sorted(groups.items(), key=lambda t: encoded(t[0])):
        if key[-1] in ("exit_code", "verdict", "bool"):
            scores.append(dict(group=key, boots=len(boots), results=[v for vv in boots.values() for v in vv],
                               inference="categorical_only"))
            continue
        values = [median(v) for v in boots.values()]
        scores.append(dict(group=key, boots=len(boots), median=median(values),
                           inference="descriptive_only"))
    return dict(decisions=decisions, scores=scores)


def pack(records, manifest, source_root, destination):
    """Copy verified relative references only. Missing/broken references remain explicit rejections."""
    source_root = source_root.resolve(strict=True)
    if destination.exists():
        raise FileExistsError(destination)
    data = records.read_bytes()
    rows = _records(data)
    refs = {}
    with TemporaryDirectory(dir=destination.parent) as tmp:
        folder = Path(tmp) / "inputs"
        folder.mkdir()
        for row in rows:
            evidence = row.get("evidence_map") or {}
            if not isinstance(evidence, dict):
                evidence = {}
            items = [(ref, False) for ref in [row.get("evidence"), *evidence.values()]]
            desktop = evidence.get("desktop_interaction_verdict")
            if isinstance(desktop, dict):
                try:
                    line, = admission.lines(source_root, desktop)
                    frames = object_json(line)["bundle"]["frames"]
                    items.extend((frame, True) for frame in frames)
                except (ValueError, TypeError, KeyError, OSError):
                    pass  # The missing event cannot authorize a desktop score.
            for ref, binary in items:
                if not isinstance(ref, dict):
                    continue
                try:
                    # Retain even an empty cited file so its missing line can be reproduced.
                    if not binary and not any(k in ref for k in ("line", "line_start")):
                        continue
                    admission.blob(source_root, ref)
                except (ValueError, TypeError, KeyError, OSError):
                    continue
                file = ref["file"]
                if file in refs:
                    continue
                blob = (source_root/file).read_bytes()
                if digest(blob) != ref["sha256"]:
                    raise ValueError("source changed during import")
                path = folder/file
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(blob)
                refs[file] = digest(blob)
        policy = object_json(manifest.read_bytes()) if manifest else None
        result = _decide(folder, rows, policy)
        bundle = dict(schema=1, records=rows, manifest=policy, files=refs, result=result)
        publish(Path(tmp)/"index.json", encoded(bundle))
        publish(Path(tmp)/"index.sha256", digest(encoded(bundle)).encode())
        Path(tmp).rename(destination)
    return result


def replay(directory):
    data = (directory/"index.json").read_bytes()
    if digest(data) != (directory/"index.sha256").read_text():
        raise ValueError("import digest mismatch")
    doc = object_json(data)
    root = directory/"inputs"
    for name, sha in doc["files"].items():
        path = root/name
        if path.resolve() != path.absolute() or not path.resolve().is_relative_to(root.resolve()) or digest(path.read_bytes()) != sha:
            raise ValueError("import evidence file changed")
    result = _decide(root, doc["records"], doc["manifest"])
    if encoded(result) != encoded(doc["result"]):
        raise ValueError("recomputed decisions differ")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(required=True)
    ingest = sub.add_parser("import")
    ingest.add_argument("records", type=Path)
    ingest.add_argument("source_root", type=Path)
    ingest.add_argument("destination", type=Path)
    ingest.add_argument("--manifest", type=Path)
    verify = sub.add_parser("replay")
    verify.add_argument("directory", type=Path)
    args = parser.parse_args()
    result = replay(args.directory) if hasattr(args, "directory") else pack(
        args.records, args.manifest, args.source_root, args.destination)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
