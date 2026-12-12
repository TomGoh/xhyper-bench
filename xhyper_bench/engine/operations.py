"""管理操作交付与对账，协调五阶段生命周期执行、原始证据落盘和 Slot 边界恢复。

五阶段适配器（StagedAdapter）在一次尝试内依次执行：
  probe -> apply_preset -> run_case -> collect -> cleanup_and_restore
只读 probe 在提交 issued 前运行，探测异常保持 prepared/waiting 而不消耗重试预算；
apply_preset 可通过 set_checkpoint 增量持久化前值快照，无论正常完成、超时还是异常，
cleanup_and_restore 都在 finally 中强制执行。若控制端在尝试中途崩溃，resume 只在
Slot 边界调用 cleanup_and_restore 清理残留进程并还原预设，把该次受污染的尝试记为
interrupted（不计分），释放资源后按预算重试或推进下一格。
同时保留对传统 OperationAdapter（apply / inspect）的兼容。
"""
from copy import deepcopy
import json
import sqlite3

from ..adapters import call_with_timeout, is_staged_adapter, stage_timeouts
from ..files import digest, encoded
from . import attempts, evidence, receipts, stages, store
from .stage_evidence import StageEvidence, attempt_base, recover_files, restore_checks
from .stages import first


def _failure(reason, *, started=False):
    return dict(completed=False, observation_end="interrupted" if started else "prerequisite",
                start_state="unknown" if started else "not_started",
                target_state="unknown" if started else "not_started",
                target_exit=None, reason_code=reason)


def _invoke(fn, timeout, *args):
    """隔离可变参数和返回值。后端异常与账本错误分开处理。"""
    try:
        return deepcopy(call_with_timeout(timeout, fn, *deepcopy(args)))
    except sqlite3.Error:
        raise
    except TimeoutError:
        return _TIMEOUT
    except Exception:
        return _FAILED


_FAILED = object()
_TIMEOUT = object()


class _Delivery:
    """一次已发出操作。只有经过核验的阶段结果才进入最终回执。"""

    def __init__(self, adapter, request, before, timeouts, db, attempt, operation):
        self.adapter = adapter
        self.request = request
        self.before = before
        self.timeouts = timeouts
        self.checkpoint = stages.Checkpoint(db, attempt, operation, self._observe)
        self.identity = stages.Identity(request["slot"]["target_id"])
        self.evidence = StageEvidence()
        self.preset = {}
        self.result = {}
        self.collected = {}
        self.preset_failed = False

    def _observe(self, payload, *, measurement=False):
        stages.check_bindings(self.request, payload)
        self.identity.observe(payload, measurement=measurement)

    def measure(self):
        preset = _invoke(self.adapter.apply_preset, self.timeouts.get("preset_s"), self.request, self.before)
        if preset is _FAILED or preset is _TIMEOUT:
            self.preset_failed = True
            self.result = _failure("apply_preset_error")
            return
        self.preset = preset
        self.checkpoint(preset)
        if self.checkpoint.rejected:
            raise ValueError("invalid checkpoint binding")
        if "target_identity_mismatch" in self.identity.issues:
            self.result = _failure("target_identity_mismatch")
            return
        if not preset.get("ready", True):
            self.result = _failure(preset.get("reason_code") or "preflight_mismatch")
            return

        supervised = getattr(self.adapter, "manages_case_timeout", False) is True
        timeout = None if supervised else self.request["timeout_s"]
        result = _invoke(self.adapter.run_case, timeout, self.request, self.checkpoint.state)
        if result is _TIMEOUT:
            result = {**_failure("timeout", started=True), "observation_end": "deadline"}
        elif result is _FAILED:
            result = _failure("run_case_error", started=True)
        self._observe(result, measurement=True)
        self.result = result
        collected = _invoke(self.adapter.collect, self.timeouts.get("collect_s"),
                            self.request, result, self.checkpoint.state)
        if collected is _FAILED or collected is _TIMEOUT:
            self.result = {**result, "completed": False, "observation_end": "interrupted",
                           "reason_code": "collect_error"}
            self.collected = {"metrics": []}
        elif collected is not None:
            self._observe(collected, measurement=True)
            self.collected = collected

    def deliver(self, db, run_dir, base):
        self._observe(self.before)
        if self.identity.values.get("actual_target_id") != self.identity.expected:
            return {**_failure("target_identity_mismatch"), **self.identity.fields(),
                    "cleanup_state": "not_needed", "metrics": [], "checks": [],
                    "evidence": {"preflight.json": encoded({"reason": "target_identity_mismatch"})}}

        bind = getattr(self.adapter, "set_checkpoint", None)
        try:
            if callable(bind):
                try:
                    bind(self.checkpoint)
                except Exception as exc:
                    raise ValueError("cannot bind checkpoint") from exc
            self.measure()
            if self.checkpoint.rejected:
                raise ValueError("invalid checkpoint binding")
            self.evidence.capture(db, run_dir, base, self.preset, self.result, self.collected)
        finally:
            self.checkpoint.active = False
            try:
                if callable(bind):
                    bind(None)
            except Exception:
                # 已失效的回调不能继续写入，解绑异常不改变外部资源的清理责任。
                pass
            finally:
                cleanup = stages.cleanup(self.adapter, self.request, self.checkpoint.state, self.result,
                                         self.timeouts, preset_failed=self.preset_failed)
        self.identity.observe(cleanup)
        checks, metrics = self.evidence.observations(
            self.preset, self.result, self.collected, cleanup, self.checkpoint.operation)
        raw = self.evidence.raw or {"lifecycle.json": encoded({"cleanup_state": cleanup["cleanup_state"]})}
        built = {
            **self.identity.fields(), "operation_id": self.request["operation_id"],
            "completed": self.result.get("completed", False),
            "observation_end": self.result.get("observation_end", "interrupted"),
            "start_state": self.result.get("start_state", "unknown"),
            "target_state": self.result.get("target_state", "unknown"),
            "target_exit": self.result.get("target_exit"),
            "cleanup_state": cleanup["cleanup_state"],
            "checks": checks, "metrics": metrics, "evidence": raw,
        }
        if self.result.get("reason_code") is not None:
            built["reason_code"] = self.result["reason_code"]
        for key in ("host_boot_id", "guest_instance_id"):
            value = first(built.get(key), self.preset.get(key), self.before.get(key))
            if value is not None:
                built[key] = value
        return built


def _recover_evidence(db, run_dir, base):
    files, missing = recover_files(db, run_dir, base)
    if not files and not missing:
        return
    aid = base["attempt_id"]
    with store.transaction(db):
        for key, entry in files.items():
            _index_evidence(db, aid, key, entry)
        store.append_event(db, base["plan_id"], "evidence_recovered", attempt_id=aid,
                           slot_id=base["slot_id"], operation_id=base["operation_id"],
                           evidence_refs=[f["path"] for f in files.values()], missing=missing)
        db.execute("DELETE FROM pending_evidence WHERE attempt=?", (aid,))


def _recover_staged(db, run_dir, attempt, operation, adapter, budget, request):
    """恢复只运行清理。已入账的观测保持不变，未入账的尝试只保留证据。"""
    preset_state = operation.get("preset_state")
    previous = operation.get("receipt")
    try:
        cleanup = stages.cleanup(adapter, request, preset_state, None, stage_timeouts(adapter, request["slot"]),
                                 preset_failed=bool(previous and previous.get("reason_code") == "apply_preset_error"))
    finally:
        _recover_evidence(db, run_dir, attempt_base(attempt, operation))
    identity = stages.Identity(request["slot"]["target_id"])
    identity.observe(previous or preset_state or {})
    prior_issues = set(identity.issues)
    identity.observe(cleanup)
    if set(identity.issues) - prior_issues:
        raise ValueError("conflicting recovery identity")
    known = {row["id"]: json.loads(row["data"])["sha256"] for row in db.execute(
        "SELECT id,data FROM observations WHERE attempt=? AND kind='evidence'", (attempt["attempt_id"],))}
    staged = StageEvidence(known)
    restored = staged.restore(operation, cleanup)
    raw = staged.raw
    if previous:
        built = {
            **previous,
            "operation_id": request["operation_id"],
            "cleanup_state": cleanup["cleanup_state"],
            "checks": restore_checks(previous["checks"], restored),
            "evidence": raw,
        }
        data, files = receipts.validate(request, built, previous_evidence_keys=set(previous["evidence"]))
        _record(db, run_dir, attempt, operation, data, files, budget, preserve_previous_evidence=True)
        return

    target_state = cleanup.get("target_state", "unknown")
    target_exit = cleanup.get("target_exit") if target_state == "exited" else None
    if not raw:
        fallback = encoded({
            "reason": "controller_interrupted",
            "cleanup_state": cleanup["cleanup_state"],
            "preset_applied": sorted((preset_state or {}).get("applied", {}).keys()),
        })
        raw = {f"recovery/{digest(fallback)[:12]}.json": fallback}
    reason_code = first(cleanup.get("reason_code"), "controller_interrupted")
    built = {
        "operation_id": request["operation_id"],
        "completed": False,
        "observation_end": "interrupted",
        "start_state": cleanup.get("start_state", "unknown"),
        "target_state": target_state,
        "target_exit": target_exit,
        "cleanup_state": cleanup["cleanup_state"],
        "reason_code": reason_code,
        **identity.fields(),
        "checks": restore_checks([], restored),
        "metrics": [],
        "evidence": raw,
    }
    for unit_key in ("host_boot_id", "guest_instance_id"):
        value = first(cleanup.get(unit_key), (preset_state or {}).get(unit_key))
        if value is not None:
            built[unit_key] = value
    _validate_and_record(db, run_dir, attempt, operation, request, built, budget)


def _validate_and_record(db, run_dir, attempt, operation, request, receipt, budget):
    """校验回执并将证据与状态原子入账；回执非法时保留资源待查。"""
    try:
        data, raw = receipts.validate(request, receipt)
        _record(db, run_dir, attempt, operation, data, raw, budget)
    except (TypeError, KeyError, ValueError, OverflowError):
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")


def exchange(db, run_dir, attempt, operation, adapter, budget):
    """根据适配器类型与操作状态执行首次交付或恢复对账，并处理回执。

    五阶段适配器在首次交付前先运行只读 probe（失败时保持 prepared/waiting 不耗预算），
    再提交 issued 并依次运行 apply_preset、run_case、collect 与 cleanup_and_restore；
    控制端异常中断后的恢复只在 Slot 边界执行 cleanup_and_restore，确保旧进程与预设还原后再释放资源。
    传统 OperationAdapter 沿用 apply / inspect 语义。

    Args:
        db: 当前控制器的账本连接，在适配器执行期间不持有 SQLite 写事务。
        run_dir: 本计划原始文件根目录。
        attempt: 本次操作的尝试记录。
        operation: 持久化操作，保存受保护的载荷、摘要和状态。
        adapter: 提供五阶段钩子或 apply / inspect 的接收方接口。可以暂时为 None。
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
    current_protocol = "staged" if is_staged_adapter(adapter) else "legacy"
    if not issuing:
        recorded_protocol = operation.get("adapter_protocol")
        if recorded_protocol is not None and recorded_protocol != current_protocol:
            with store.transaction(db):
                attempts.hold(db, attempt, operation, "protocol_mismatch")
            return
    # Isolate the durable intent from mutation by adapter code.
    request = deepcopy(operation["payload"])
    request["payload_sha256"] = operation["payload_sha256"]

    if current_protocol == "staged":
        if issuing:
            slot = request["slot"]
            timeouts = stage_timeouts(adapter, slot)
            try:
                before = deepcopy(call_with_timeout(timeouts.get("probe_s"), adapter.probe, deepcopy(slot)))
            except sqlite3.Error:
                raise
            except Exception:
                with store.transaction(db):
                    store.set_slot_state(db, attempt["plan_id"], attempt["slot_id"], "waiting", "probe_error")
                return
            operation["adapter_protocol"] = "staged"
            attempts.issue(db, attempt, operation)
        try:
            if issuing:
                delivery = _Delivery(adapter, request, before, timeouts, db, attempt, operation)
                built = delivery.deliver(db, run_dir, attempt_base(attempt, operation))
                _validate_and_record(db, run_dir, attempt, operation, request, built, budget)
            else:
                _recover_staged(db, run_dir, attempt, operation, adapter, budget, request)
        except evidence.EvidenceConflict as conflict:
            _hold_conflict(db, attempt, operation, conflict)
        except (TypeError, KeyError, ValueError, OverflowError, AttributeError):
            with store.transaction(db):
                attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")
        return

    if issuing:
        operation["adapter_protocol"] = "legacy"
        attempts.issue(db, attempt, operation)
    try:
        receipt = adapter.apply(deepcopy(request)) if issuing else adapter.inspect(deepcopy(request))
    except Exception:
        # Transport exceptions may contain local URLs or credentials.
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "apply_error" if issuing else "inspect_error")
        return
    if receipt is None:
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "no_receipt")
        return
    _validate_and_record(db, run_dir, attempt, operation, request, receipt, budget)


def _hold_conflict(db, attempt, operation, conflict):
    base = attempt_base(attempt, operation)
    with store.transaction(db):
        if _index_evidence(db, base["attempt_id"], conflict.key, conflict.entry):
            store.append_event(db, base["plan_id"], "evidence_conflict",
                               slot_id=base["slot_id"], attempt_id=base["attempt_id"],
                               operation_id=base["operation_id"], evidence_refs=[conflict.entry["path"]])
        attempts.hold(db, attempt, operation, "raw_evidence_conflict")


def _record(db, run_dir, attempt, operation, data, raw, budget, *, preserve_previous_evidence=False):
    """发布校验过的原始文件，并将回执与观测关联到本次尝试。

    相同回执可重放。补充回执须保留已有字段的原值及原有证据散列，允许更新清理状态、
    追加证据与 restore 窗口检查行。首次回执写入观测。出现同名异文时单独记录冲突并继续占用资源。

    Args:
        db: 当前账本连接。文件发布发生在回执写事务之前。
        run_dir: 本计划的证据根目录。
        attempt: 提供变体、计划格和尝试等归属字段的尝试记录。
        operation: 含操作标识及可能已保存的回执。
        data: receipts.validate 返回的可序列化回执字段。
        raw: 已校验的逻辑证据名到原始 bytes 或 Path 的映射。
        budget: 本格最大尝试次数，用于更新计划格状态。
        preserve_previous_evidence: 补充清理回执时保留先前已发布的证据散列映射。

    Raises:
        ValueError: 补充回执与已保存字段或证据散列矛盾。
        OSError: 原始文件无法持久化。
    """
    base = attempt_base(attempt, operation)
    event_ids = {key: base[key] for key in ("slot_id", "attempt_id", "operation_id")}
    pid, aid = base["plan_id"], base["attempt_id"]
    try:
        files = evidence.publish_raw(run_dir, base, raw)
    except evidence.EvidenceConflict as conflict:
        _hold_conflict(db, attempt, operation, conflict)
        return

    # Cleanup may advance on reconnect, while original measurements and raw files
    # remain immutable. A replay of the exact receipt cannot increase the revision.
    previous = operation.get("receipt")
    evidence_hashes = {key: entry["sha256"] for key, entry in files.items()}
    if previous and preserve_previous_evidence:
        evidence_hashes = {**previous.get("evidence", {}), **evidence_hashes}
    receipt = {**data, "evidence": evidence_hashes}
    if previous:
        if receipt == previous:
            return
        fixed = set(previous) - {"evidence", "cleanup_state", "checks"}
        prev_checks = previous.get("checks", [])
        cur_checks = receipt.get("checks", [])
        checks_valid = (
            isinstance(cur_checks, list)
            and len(cur_checks) >= len(prev_checks)
            and cur_checks[:len(prev_checks)] == prev_checks
            and all(
                isinstance(c.get("window"), str) and c["window"].startswith("restore")
                for c in cur_checks[len(prev_checks):]
            )
        )
        if (not checks_valid
                or any(previous[key] != receipt.get(key) for key in fixed)
                or any(receipt["evidence"].get(key) != sha for key, sha in previous["evidence"].items())):
            raise ValueError("conflicting receipt")

    with store.transaction(db):
        for name, sha in db.execute("SELECT name,sha FROM pending_evidence WHERE attempt=?", (aid,)):
            if evidence_hashes.get(name) != sha:
                raise ValueError("staged file changed before receipt")
        db.execute("DELETE FROM pending_evidence WHERE attempt=?", (aid,))
        seq = store.append_event(db, pid, "receipt", **event_ids,
                                 evidence_refs=[entry["path"] for entry in files.values()])
        for key, entry in files.items():
            _index_evidence(db, aid, key, entry)
        if not previous:
            _index_observations(db, data, base, files, seq)
        else:
            prev_len = len(previous.get("checks", []))
            extra_checks = data["checks"][prev_len:]
            if extra_checks:
                all_paths = _known_evidence_paths(db, aid, files)
                _index_extra_checks(db, extra_checks, prev_len, base, all_paths, files, seq)
        attempts.finish(db, attempt, operation, receipt, budget)


def _known_evidence_paths(db, aid, files):
    """合并账本已登记证据与本次发布证据的逻辑键到路径映射。"""
    paths = {}
    for row in db.execute("SELECT id, data FROM observations WHERE attempt=? AND kind='evidence'", (aid,)):
        paths[row["id"]] = json.loads(row["data"])["path"]
    for key, entry in files.items():
        paths[key] = entry["path"]
    return paths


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


def _index_extra_checks(db, extra_checks, start_index, base, all_paths, new_files, seq):
    """在延迟清理恢复事务中追加索引新产生的 restore 检查行。"""
    default_refs = [entry["path"] for entry in new_files.values()]
    for offset, row in enumerate(extra_checks):
        refs = [all_paths[key] for key in row["evidence_refs"]] if "evidence_refs" in row else default_refs
        entry = {**row, **base, "evidence_refs": refs, "event_refs": [seq]}
        db.execute("INSERT INTO observations VALUES(?,?,?,?)",
                   (base["attempt_id"], "checks", str(start_index + offset), store.json_text(entry)))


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
