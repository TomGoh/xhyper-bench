"""Issue or reconcile bounded operations and record their complete receipts."""
import json

from . import attempts, evidence, receipts, store


def exchange(db, run_dir, attempt, operation, adapter, budget):
    """After the issue commit only inspect may be retried, even if apply raised."""
    if adapter is None:
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "adapter_unavailable")
        return
    issuing = operation["state"] == "prepared"
    if issuing:
        attempts.issue(db, attempt, operation)
    # Isolate the durable intent from mutation by adapter code.
    request = json.loads(store.json_text(operation["payload"]))
    request["payload_sha256"] = operation["payload_sha256"]
    try:
        receipt = adapter.apply(request) if issuing else adapter.inspect(request)
    except Exception:
        # Transport exceptions may contain local URLs or credentials.
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "apply_error" if issuing else "inspect_error")
        return
    if receipt is None:
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "no_receipt")
        return
    try:
        data, raw = receipts.validate(request, receipt)
        _record(db, run_dir, attempt, operation, data, raw, budget)
    except (TypeError, KeyError, ValueError, OverflowError):
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")


def _record(db, run_dir, attempt, operation, data, raw, budget):
    base = {key: attempt[key] for key in ("plan_id", "slot_id", "block_id", "variant_id",
                                          "case_id", "case_version", "attempt_id")}
    base["operation_id"] = operation["operation_id"]
    event_ids = {key: base[key] for key in ("slot_id", "attempt_id", "operation_id")}
    pid, aid = base["plan_id"], base["attempt_id"]
    try:
        files = evidence.publish_raw(run_dir, base, raw)
    except evidence.EvidenceConflict as conflict:
        with store.transaction(db):
            if _index_evidence(db, aid, conflict.key, conflict.entry):
                store.append_event(db, pid, "evidence_conflict",
                                   **event_ids, evidence_refs=[conflict.entry["path"]])
            attempts.hold(db, attempt, operation, "raw_evidence_conflict")
        return

    # Cleanup may advance on reconnect, while original measurements and raw files
    # remain immutable. A replay of the exact receipt cannot increase the revision.
    previous = operation.get("receipt")
    receipt = {**data, "evidence": {key: entry["sha256"] for key, entry in files.items()}}
    if previous:
        if receipt == previous:
            return
        fixed = set(previous) - {"evidence", "cleanup_state"}
        if (any(previous[key] != receipt.get(key) for key in fixed)
                or any(receipt["evidence"].get(key) != sha for key, sha in previous["evidence"].items())):
            raise ValueError("conflicting receipt")

    with store.transaction(db):
        seq = store.append_event(db, pid, "receipt", **event_ids,
                                 evidence_refs=[entry["path"] for entry in files.values()])
        for key, entry in files.items():
            _index_evidence(db, aid, key, entry)
        if not previous:
            _index_observations(db, data, base, files, seq)
        attempts.finish(db, attempt, operation, receipt, budget)


def _index_evidence(db, aid, key, entry):
    return db.execute("INSERT OR IGNORE INTO observations VALUES(?,'evidence',?,?)",
                      (aid, key, store.json_text(entry))).rowcount


def _index_observations(db, data, base, files, seq):
    for kind in ("checks", "metrics"):
        for index, row in enumerate(data[kind]):
            refs = [files[key]["path"] for key in row.get("evidence_refs", files)]
            entry = {**row, **base, "evidence_refs": refs, "event_refs": [seq]}
            db.execute("INSERT INTO observations VALUES(?,?,?,?)",
                       (base["attempt_id"], kind, str(index), store.json_text(entry)))
