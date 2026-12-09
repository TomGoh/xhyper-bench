"""管理操作交付与对账，协调原始证据落盘和回执入账。

交付只发生在 issued 事务提交之后。接收方状态不明时保留资源以备查询。收齐有效回执后，
先发布只写一次的原始文件，再在一个事务内关联事件、观测、证据索引和最终状态。
"""
import json

from . import attempts, evidence, receipts, store


def exchange(db, run_dir, attempt, operation, adapter, budget):
    """根据操作状态选择首次交付或只读核对，并处理回执。

    仅 prepared 操作会经过 issue 并调用 apply。其他状态沿用相同操作标识和载荷向 inspect
    查询。缺少后端、调用异常、没有回执或回执不合法都会记录稳定的待确认原因。

    Args:
        db: 当前控制器的账本连接，在适配器执行期间不持有 SQLite 写事务。
        run_dir: 本计划原始文件根目录。
        attempt: 本次操作的尝试记录。
        operation: 持久化操作，保存受保护的载荷、摘要和状态。
        adapter: 提供 apply 和 inspect 的接收方接口。可以暂时为 None。
        budget: 本格最大尝试次数，传给入账流程。

    Raises:
        OSError: 本地证据存储的读写失败，调用方可以再次对账。
        sqlite3.Error: 账本事务失败。
    """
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
    """发布校验过的原始文件，并将回执与观测关联到本次尝试。

    相同回执可重放。补充回执须保留已有字段的原值及原有证据散列，允许更新清理状态、
    追加证据。首次回执写入观测。出现同名异文时单独记录冲突并继续占用资源。

    Args:
        db: 当前账本连接。文件发布发生在回执写事务之前。
        run_dir: 本计划的证据根目录。
        attempt: 提供变体、计划格和尝试等归属字段的尝试记录。
        operation: 含操作标识及可能已保存的回执。
        data: receipts.validate 返回的可序列化回执字段。
        raw: 已校验的逻辑证据名到原始 bytes 的映射。
        budget: 本格最大尝试次数，用于更新计划格状态。

    Raises:
        ValueError: 补充回执与已保存字段或证据散列矛盾。
        OSError: 原始文件无法持久化。
    """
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
    """按尝试及证据键写入单条证据索引，允许重放相同键。

    Args:
        db: 调用方写事务内的连接。
        aid: 证据所属尝试的标识。
        key: 尝试内唯一的证据名，冲突副本使用专门的路径键。
        entry: 包含相对路径、散列、大小和归属的 JSON 字典。

    Returns:
        SQLite 的受影响行数。首次写入为 1，键已存在为 0，调用方据此避免重复冲突事件。
    """
    return db.execute("INSERT OR IGNORE INTO observations VALUES(?,'evidence',?,?)",
                      (aid, key, store.json_text(entry))).rowcount


def _index_observations(db, data, base, files, seq):
    """在首次回执事务中保存检查和指标，将逻辑证据名换成可导出的相对路径。

    Args:
        db: 记录该回执事件的写事务连接。
        data: 含有序 checks 和 metrics 列表的已校验回执。
        base: 计划、区组、变体、用例、尝试和操作等关联标识。
        files: 逻辑证据名到已发布文件索引的映射。省略 evidence_refs 的行引用全部文件。
        seq: 回执事件在计划内的序号，写入每一行的 event_refs。
    """
    for kind in ("checks", "metrics"):
        for index, row in enumerate(data[kind]):
            refs = [files[key]["path"] for key in row.get("evidence_refs", files)]
            entry = {**row, **base, "evidence_refs": refs, "event_refs": [seq]}
            db.execute("INSERT INTO observations VALUES(?,?,?,?)",
                       (base["attempt_id"], kind, str(index), store.json_text(entry)))
