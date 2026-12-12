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
import hashlib
import json
from pathlib import Path
import sqlite3

from ..adapters import call_with_timeout, is_staged_adapter, pause_stage_timeout
from ..files import digest, encoded
from . import attempts, evidence, receipts, store


def _first_not_none(*values):
    """返回首个非 None 值，全部为 None 时返回 None。"""
    for value in values:
        if value is not None:
            return value
    return None


def _json_safe_preset(preset):
    """剥离原始字节与路径证据，生成可持久化到 SQLite 账本的预设状态快照。"""
    if not isinstance(preset, dict):
        return {}
    return {k: v for k, v in preset.items() if k != "evidence"}


def _merge_preset_state(base, patch):
    """非破坏式合并预设状态，保留恢复句柄以及 applied 中首次记录的 previous 前值。"""
    merged = dict(base) if isinstance(base, dict) else {}
    clean = _json_safe_preset(patch)
    for key, value in clean.items():
        if key == "applied":
            if not isinstance(value, dict):
                if key not in merged:
                    merged[key] = value
                continue
            existing_applied = dict(merged["applied"]) if isinstance(merged.get("applied"), dict) else {}
            for ak, av in value.items():
                if ak in existing_applied:
                    prev_entry = existing_applied[ak]
                    if isinstance(prev_entry, dict) and isinstance(av, dict):
                        updated = {**prev_entry, **av}
                        if "previous" in prev_entry:
                            updated["previous"] = prev_entry["previous"]
                        existing_applied[ak] = updated
                else:
                    existing_applied[ak] = dict(av) if isinstance(av, dict) else av
            merged["applied"] = existing_applied
        elif key in ("prepare_entered", "prepare_completed") and merged.get(key) is True:
            continue
        elif value is None and key in merged and merged[key] is not None:
            continue
        else:
            merged[key] = value
    return merged


def _check_stage_bindings(request, stage_result):
    """校验阶段返回若携带操作绑定字段，必须与当前已发出请求完全一致。"""
    if not isinstance(stage_result, dict):
        return True
    for key in ("plan_id", "attempt_id", "operation_id", "payload_sha256"):
        if key in stage_result and stage_result[key] != request[key]:
            return False
    return True


class _IdentityTracker:
    """跨阶段不可逆追踪目标与产物身份，任何失配或跨阶段分歧均永久保留。"""

    def __init__(self, expected_target_id):
        self.expected_target_id = expected_target_id
        self.target_id = None
        self.artifact_sha256 = None
        self.artifact_components = None
        self.issues = []

    def _add_issue(self, issue):
        if issue not in self.issues:
            self.issues.append(issue)

    def observe(self, payload):
        if not isinstance(payload, dict):
            return
        if "actual_target_id" in payload and payload["actual_target_id"] is not None:
            val = payload["actual_target_id"]
            if val != self.expected_target_id:
                self._add_issue("target_identity_mismatch")
            if self.target_id is None:
                self.target_id = val
            elif self.target_id != val:
                self._add_issue("cross_stage_target_identity_mismatch")
                if self.target_id == self.expected_target_id:
                    self.target_id = val

        sha = _first_not_none(payload.get("actual_artifact_sha256"), payload.get("artifact_sha256"))
        if sha is not None:
            if self.artifact_sha256 is None:
                self.artifact_sha256 = sha
            elif self.artifact_sha256 != sha:
                self._add_issue("cross_stage_artifact_sha256_mismatch")

        if "actual_artifact_components" in payload and payload["actual_artifact_components"] is not None:
            comps = payload["actual_artifact_components"]
            if self.artifact_components is None:
                self.artifact_components = comps
            elif self.artifact_components != comps:
                self._add_issue("cross_stage_artifact_components_mismatch")


def _has_side_effects(preset_state, *, entered_run_case=False, preset_failed=False):
    """判断本次尝试是否已产生需要显式清理确认的副作用。"""
    if entered_run_case or preset_failed:
        return True
    if isinstance(preset_state, dict):
        if preset_state.get("prepare_entered"):
            return True
        applied = preset_state.get("applied")
        if isinstance(applied, dict) and bool(applied):
            return True
    return False


def _normalize_cleanup(raw_cleanup, *, side_effects, preset_failed=False):
    """规范化清理阶段回执，禁止在已产生副作用或还原检查失败时放行 verified。"""
    if not isinstance(raw_cleanup, dict) or not raw_cleanup:
        return {
            "cleanup_state": "held_unknown" if (side_effects or preset_failed) else "not_needed",
            "checks": [],
            "evidence": {},
        }
    cleanup = dict(raw_cleanup)
    state = cleanup.get("cleanup_state")
    if state is None:
        state = "held_unknown" if (side_effects or preset_failed) else "not_needed"
    elif preset_failed and state == "not_needed":
        state = "held_unknown"
    checks = cleanup.get("checks") or []
    if state == "verified" and any(
        isinstance(c, dict) and c.get("status") in ("mismatch", "fail")
        for c in checks
    ):
        state = "held_unknown"
    cleanup["cleanup_state"] = state
    return cleanup


def _stage_timeouts(adapter, slot):
    """合并适配器默认与计划格声明的可选分阶段超时配置。"""
    merged = {}
    adapter_defaults = getattr(adapter, "stage_timeouts", None)
    if isinstance(adapter_defaults, dict):
        merged.update(adapter_defaults)
    slot_timeouts = slot.get("stage_timeouts") if isinstance(slot, dict) else None
    if isinstance(slot_timeouts, dict):
        merged.update(slot_timeouts)
    return merged


def _merge_measurement_checks(*stage_groups):
    """合并测量阶段检查行；跨阶段出现同键碰撞时补充阶段标识与窗口避免吞掉漂移。"""
    key_stages = {}
    for rows, stage_window in stage_groups:
        for row in rows or ():
            if not isinstance(row, dict):
                continue
            kr = (row.get("key"), row.get("role"), row.get("window"), row.get("metric_id"))
            key_stages.setdefault(kr, set()).add(stage_window)
    colliding = {kr for kr, stages in key_stages.items() if len(stages) > 1}

    merged = []
    seen = set()
    for rows, stage_window in stage_groups:
        for row in rows or ():
            if not isinstance(row, dict):
                merged.append(row)
                continue
            item = dict(row)
            kr = (item.get("key"), item.get("role"), item.get("window"), item.get("metric_id"))
            if kr in colliding:
                if item.get("window") is None:
                    item["window"] = stage_window
                if item.get("stage") is None:
                    item["stage"] = stage_window
            key = (item.get("key"), item.get("role"), item.get("window"), item.get("stage"), item.get("metric_id"))
            if key not in seen:
                seen.add(key)
                merged.append(item)
    return merged


def _check_replay_signature(row):
    """构造 restore 检查行内容签名，用于幂等重放去重。"""
    refs = row.get("evidence_refs")
    refs_key = tuple(refs) if isinstance(refs, list) else None
    try:
        val_key = json.dumps(row.get("value"), sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):
        val_key = repr(row.get("value"))
    return (row.get("key"), row.get("role"), val_key, row.get("status"), refs_key)


def _merge_restore_checks(existing_checks, restore_rows):
    """追加清理还原阶段检查行，幂等去重后赋予 restore 窗口并避免覆盖已有测量检查。"""
    merged = [dict(row) for row in existing_checks or ()]
    seen = {(row.get("key"), row.get("role"), row.get("window"), row.get("stage"), row.get("metric_id")) for row in merged}
    existing_restore_sigs = {
        _check_replay_signature(row)
        for row in merged
        if isinstance(row.get("window"), str) and row["window"].startswith("restore")
    }
    for row in restore_rows or ():
        item = dict(row)
        sig = _check_replay_signature(item)
        if sig in existing_restore_sigs:
            continue
        w = item.get("window")
        if not w:
            item["window"] = "restore"
        elif not isinstance(w, str) or not w.startswith("restore"):
            item["window"] = f"restore.{w}"
        key = (item.get("key"), item.get("role"), item.get("window"), item.get("stage"), item.get("metric_id"))
        if key in seen:
            base_window = item["window"]
            if not base_window.startswith("restore"):
                base_window = "restore"
            suffix = 1
            while True:
                candidate = f"{base_window}.recovery" if suffix == 1 else f"{base_window}.recovery.{suffix}"
                ck = (item.get("key"), item.get("role"), candidate, item.get("stage"), item.get("metric_id"))
                if ck not in seen:
                    item["window"] = candidate
                    key = ck
                    break
                suffix += 1
        seen.add(key)
        existing_restore_sigs.add(sig)
        merged.append(item)
    return merged


def _evidence_digest(payload):
    """计算 bytes 或可读本地文件 Path 的 SHA-256 摘要，无法读取时返回 None。"""
    if isinstance(payload, bytes):
        return digest(payload)
    if isinstance(payload, Path) and payload.is_file():
        hasher = hashlib.sha256()
        with payload.open("rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()
    return None


def _evidence_path_collides(candidate, existing_keys):
    """检查候选逻辑证据键是否与已有键存在同名或文件/目录前缀碰撞。"""
    if candidate in existing_keys:
        return True
    prefix = candidate + "/"
    return any(k.startswith(prefix) or candidate.startswith(k + "/") for k in existing_keys)


def _merge_stage_evidence(stage_entries, *, initial=None, initial_digests=None):
    """按阶段顺序合并证据字典；同名异文不覆盖，自动重命名为 <stage>/<key> 并返回重写映射。"""
    merged = dict(initial) if initial else {}
    digests = dict(initial_digests) if initial_digests else {}
    if initial and not initial_digests:
        for k, v in merged.items():
            digests[k] = _evidence_digest(v)
    rename_maps = {}
    for stage_name, mapping in stage_entries:
        renames = {}
        if isinstance(mapping, dict):
            for name, payload in mapping.items():
                if not isinstance(payload, (bytes, Path)):
                    continue
                sha = _evidence_digest(payload)
                if name not in merged:
                    if _evidence_path_collides(name, merged):
                        candidate = f"{stage_name}/{name}"
                        suffix = 2
                        while _evidence_path_collides(candidate, merged):
                            candidate = f"{stage_name}_{suffix}/{name}"
                            suffix += 1
                        merged[candidate] = payload
                        digests[candidate] = sha
                        renames[name] = candidate
                    else:
                        merged[name] = payload
                        digests[name] = sha
                elif sha is not None and digests.get(name) == sha:
                    continue
                else:
                    candidate = f"{stage_name}/{name}"
                    suffix = 2
                    while _evidence_path_collides(candidate, merged):
                        candidate = f"{stage_name}_{suffix}/{name}"
                        suffix += 1
                    merged[candidate] = payload
                    digests[candidate] = sha
                    renames[name] = candidate
        rename_maps[stage_name] = renames
    return merged, digests, rename_maps


def _rewrite_evidence_refs(rows, renames):
    """按证据重命名映射重写单阶段 checks/metrics 的 evidence_refs。"""
    if not rows:
        return []
    if not renames:
        return [dict(row) if isinstance(row, dict) else row for row in rows]
    rewritten = []
    for row in rows:
        if not isinstance(row, dict):
            rewritten.append(row)
            continue
        item = dict(row)
        if isinstance(item.get("evidence_refs"), list):
            item["evidence_refs"] = [renames.get(ref, ref) for ref in item["evidence_refs"]]
        rewritten.append(item)
    return rewritten


def _attempt_base(attempt, operation):
    """构造证据与观测共用的尝试归属字段字典。"""
    base = {key: attempt[key] for key in ("plan_id", "slot_id", "block_id", "variant_id",
                                          "case_id", "case_version", "attempt_id")}
    base["instance_id"] = attempt.get("instance_id", attempt["case_id"])
    base["operation_id"] = operation["operation_id"]
    return base


def _stage_path_evidence(run_dir, attempt, operation, raw_map):
    """在清理阶段执行前将本地 Path 证据复制到尝试 raw 目录，避免临时目录被清理后丢失。"""
    path_items = {}
    all_keys = set(raw_map)
    for key, value in raw_map.items():
        if not isinstance(value, Path) or not value.is_file():
            continue
        if not receipts.is_valid_evidence_key(key):
            continue
        if any("/".join(key.split("/")[:i]) in all_keys for i in range(1, len(key.split("/")))):
            continue
        prefix = key + "/"
        if any(other.startswith(prefix) for other in all_keys):
            continue
        path_items[key] = value
    if not path_items:
        return raw_map
    base = _attempt_base(attempt, operation)
    staged_files = evidence.publish_raw(run_dir, base, path_items)
    updated = dict(raw_map)
    for key, entry in staged_files.items():
        updated[key] = run_dir / entry["path"]
    return updated


def _merge_evidence(*maps):
    """合并多个逻辑证据字典，支持 bytes 与本地文件 Path。"""
    merged = {}
    for mapping in maps:
        if isinstance(mapping, dict):
            for name, payload in mapping.items():
                if isinstance(payload, (bytes, Path)):
                    merged[name] = payload
    return merged


def _execute_staged(db, run_dir, attempt, operation, adapter, budget, request, before, timeouts, *, keep_claims=False):
    """按五阶段契约执行一次全新尝试（probe 已完成），并在 finally 中强制执行清理与预设还原。"""
    slot = request["slot"]
    preset_state = None
    preset_checks = []
    preset_evidence = {}
    run_result = None
    collected = {}
    entered_preset = False
    entered_run_case = False
    preset_failed = False
    checkpointed = False
    contract_error = False

    identity = _IdentityTracker(slot["target_id"])
    identity.observe(before)

    if identity.target_id != slot["target_id"]:
        built = {
            "operation_id": request["operation_id"],
            "completed": False,
            "observation_end": "prerequisite",
            "start_state": "not_started",
            "target_state": "not_started",
            "target_exit": None,
            "cleanup_state": "not_needed",
            "reason_code": "target_identity_mismatch",
            "actual_target_id": identity.target_id,
            "actual_artifact_sha256": identity.artifact_sha256,
            "checks": [],
            "metrics": [],
            "evidence": {"preflight.json": encoded({"before": before, "reason": "target_identity_mismatch"})},
        }
        if identity.artifact_components is not None:
            built["actual_artifact_components"] = identity.artifact_components
        if identity.issues:
            built["identity_issues"] = list(identity.issues)
        _validate_and_record(db, run_dir, attempt, operation, request, built, budget, keep_claims=keep_claims)
        return

    def _checkpoint(patch):
        nonlocal preset_state, checkpointed
        if not isinstance(patch, dict):
            return
        with pause_stage_timeout():
            preset_state = _merge_preset_state(preset_state, patch)
            attempts.save_preset_state(db, attempt, operation, preset_state)
            checkpointed = True

    set_cp = getattr(adapter, "set_checkpoint", None)
    if callable(set_cp):
        set_cp(_checkpoint)

    cleanup = None
    measurement_evidence = {}
    measurement_digests = {}
    measurement_renames = {}
    staged_conflict = None
    stage_os_error = None
    try:
        entered_preset = True
        try:
            preset = call_with_timeout(timeouts.get("preset_s"), adapter.apply_preset, request, before)
            if not isinstance(preset, dict):
                raise TypeError("apply_preset must return a dict")
        except sqlite3.Error:
            raise
        except Exception:
            preset_failed = True
            run_result = {
                "completed": False,
                "observation_end": "prerequisite",
                "start_state": "not_started",
                "target_state": "not_started",
                "target_exit": None,
                "reason_code": "apply_preset_error",
            }
        else:
            if not _check_stage_bindings(request, preset):
                contract_error = True
            elif "ready" in preset and type(preset["ready"]) is not bool:
                contract_error = True
            final_preset = _merge_preset_state(preset_state, preset)
            if not checkpointed or preset_state != final_preset:
                with pause_stage_timeout():
                    preset_state = final_preset
                    attempts.save_preset_state(db, attempt, operation, preset_state)
            else:
                preset_state = final_preset
            preset_checks = list(preset.get("checks", []))
            preset_evidence = dict(preset.get("evidence", {}))
            identity.observe(preset)

            if contract_error:
                pass
            elif not preset.get("ready", True):
                run_result = {
                    "completed": False,
                    "observation_end": "prerequisite",
                    "start_state": "not_started",
                    "target_state": "not_started",
                    "target_exit": None,
                    "reason_code": _first_not_none(preset.get("reason_code"), "preflight_mismatch"),
                }
            else:
                entered_run_case = True
                try:
                    raw_run = adapter.run_case(request, preset_state)
                    if not isinstance(raw_run, dict):
                        raise TypeError("run_case must return a dict")
                    if not _check_stage_bindings(request, raw_run):
                        contract_error = True
                    elif "completed" in raw_run and type(raw_run["completed"]) is not bool:
                        contract_error = True
                    run_result = raw_run
                except sqlite3.Error:
                    raise
                except Exception:
                    run_result = {
                        "completed": False,
                        "observation_end": "interrupted",
                        "start_state": "unknown",
                        "target_state": "unknown",
                        "target_exit": None,
                        "reason_code": "run_case_error",
                    }
                identity.observe(run_result)
                if not contract_error:
                    try:
                        raw_collected = call_with_timeout(
                            timeouts.get("collect_s"),
                            adapter.collect, request, run_result, preset_state,
                        )
                        if raw_collected is not None and not isinstance(raw_collected, dict):
                            raise TypeError("collect must return a dict")
                        collected = raw_collected or {}
                        if not _check_stage_bindings(request, collected):
                            contract_error = True
                    except sqlite3.Error:
                        raise
                    except Exception:
                        collected = {"metrics": [], "checks": [], "evidence": {}}
                        run_result = {
                            **run_result,
                            "completed": False,
                            "observation_end": "interrupted",
                            "reason_code": "collect_error",
                        }
                    identity.observe(collected)
    finally:
        try:
            if callable(set_cp):
                set_cp(None)
        except Exception:
            pass
        measurement_evidence, measurement_digests, measurement_renames = _merge_stage_evidence([
            ("preflight", preset_evidence),
            ("run_case", (run_result or {}).get("evidence")),
            ("collect", collected.get("evidence")),
        ])
        if not contract_error:
            try:
                measurement_evidence = _stage_path_evidence(run_dir, attempt, operation, measurement_evidence)
            except evidence.EvidenceConflict as conflict:
                staged_conflict = conflict
            except OSError as exc:
                stage_os_error = exc
        if entered_preset:
            side_effects = _has_side_effects(
                preset_state, entered_run_case=entered_run_case, preset_failed=preset_failed,
            )
            try:
                raw_cleanup = call_with_timeout(
                    timeouts.get("cleanup_s"),
                    adapter.cleanup_and_restore, request, preset_state, run_result,
                )
            except Exception:
                raw_cleanup = None
            if isinstance(raw_cleanup, dict) and not _check_stage_bindings(request, raw_cleanup):
                contract_error = True
            cleanup = _normalize_cleanup(raw_cleanup, side_effects=side_effects, preset_failed=preset_failed)

    if stage_os_error is not None:
        raise stage_os_error
    if staged_conflict is not None:
        base = _attempt_base(attempt, operation)
        event_ids = {key: base[key] for key in ("slot_id", "attempt_id", "operation_id")}
        with store.transaction(db):
            if _index_evidence(db, base["attempt_id"], staged_conflict.key, staged_conflict.entry):
                store.append_event(db, base["plan_id"], "evidence_conflict",
                                   **event_ids, evidence_refs=[staged_conflict.entry["path"]])
            attempts.hold(db, attempt, operation, "raw_evidence_conflict")
        return
    if contract_error:
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")
        return

    cleanup = cleanup or {"cleanup_state": "not_needed", "checks": [], "evidence": {}}
    raw, _, cleanup_renames = _merge_stage_evidence(
        [("cleanup", cleanup.get("evidence"))],
        initial=measurement_evidence,
        initial_digests=measurement_digests,
    )
    measurement_evidence_keys = [
        key for key in measurement_evidence
        if key != "lifecycle.json" and not key.startswith("cleanup/") and not key.startswith("recovery/")
    ]
    checks = _merge_measurement_checks(
        (_rewrite_evidence_refs(preset_checks, measurement_renames.get("preflight")), "preflight"),
        (_rewrite_evidence_refs((run_result or {}).get("checks"), measurement_renames.get("run_case")), "runtime"),
        (_rewrite_evidence_refs(collected.get("checks"), measurement_renames.get("collect")), "collect"),
    )
    checks = _merge_restore_checks(
        checks,
        _rewrite_evidence_refs(cleanup.get("checks"), cleanup_renames.get("cleanup")),
    )
    if not raw:
        raw = {"lifecycle.json": encoded({"preset_state": preset_state, "run_result": run_result,
                                          "cleanup_state": cleanup.get("cleanup_state")})}
    if "metrics" in collected:
        metrics = _rewrite_evidence_refs(collected.get("metrics"), measurement_renames.get("collect"))
    else:
        metrics = _rewrite_evidence_refs((run_result or {}).get("metrics"), measurement_renames.get("run_case"))
    for metric in metrics:
        if isinstance(metric, dict) and "evidence_refs" not in metric:
            metric["evidence_refs"] = list(measurement_evidence_keys)
    built = {
        "operation_id": request["operation_id"],
        "completed": (run_result or {}).get("completed", False),
        "observation_end": (run_result or {}).get("observation_end", "interrupted"),
        "start_state": (run_result or {}).get("start_state", "unknown"),
        "target_state": (run_result or {}).get("target_state", "unknown"),
        "target_exit": (run_result or {}).get("target_exit"),
        "cleanup_state": cleanup["cleanup_state"],
        "actual_target_id": identity.target_id,
        "actual_artifact_sha256": identity.artifact_sha256,
        "checks": checks,
        "metrics": metrics,
        "evidence": raw,
    }
    if (run_result or {}).get("reason_code") is not None:
        built["reason_code"] = run_result["reason_code"]
    if identity.artifact_components is not None:
        built["actual_artifact_components"] = identity.artifact_components
    if identity.issues:
        built["identity_issues"] = list(identity.issues)
    for unit_key in ("host_boot_id", "guest_instance_id"):
        value = _first_not_none(
            collected.get(unit_key),
            (run_result or {}).get(unit_key),
            (preset_state or {}).get(unit_key),
            before.get(unit_key) if isinstance(before, dict) else None,
        )
        if value is not None:
            built[unit_key] = value
    _validate_and_record(db, run_dir, attempt, operation, request, built, budget, keep_claims=keep_claims)


def _recover_staged(db, run_dir, attempt, operation, adapter, budget, request, *, keep_claims=False):
    """在 Slot 边界恢复中断的五阶段尝试：清理残留、还原预设、不计分并推进后续调度。"""
    preset_state = operation.get("preset_state")
    timeouts = _stage_timeouts(adapter, request["slot"])
    try:
        raw_cleanup = call_with_timeout(
            timeouts.get("cleanup_s"),
            adapter.cleanup_and_restore, request, preset_state, None,
        )
        if raw_cleanup is not None and not isinstance(raw_cleanup, dict):
            raise TypeError("cleanup_and_restore must return a dict")
    except sqlite3.Error:
        raise
    except Exception:
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "cleanup_error")
        return

    if isinstance(raw_cleanup, dict) and not _check_stage_bindings(request, raw_cleanup):
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")
        return

    previous = operation.get("receipt")
    cleanup = _normalize_cleanup(
        raw_cleanup,
        side_effects=True,
        preset_failed=bool(previous and previous.get("reason_code") == "apply_preset_error"),
    )
    if previous:
        # Measurements were already captured; recovery only completes pending cleanup.
        prev_evidence = previous.get("evidence") or {}
        prev_checks = list(previous.get("checks", []))
        combined_checks = _merge_restore_checks(prev_checks, cleanup.get("checks"))
        raw = _merge_evidence(cleanup.get("evidence"))
        cleanup_state = cleanup["cleanup_state"]
        built = {
            **previous,
            "operation_id": request["operation_id"],
            "cleanup_state": cleanup_state,
            "checks": combined_checks,
            "evidence": raw,
        }
        # Preserve already published evidence hashes and identity_issues alongside new cleanup files.
        try:
            data, new_raw = receipts.validate(
                request, built, previous_evidence_keys=set(prev_evidence),
            )
            if "identity_issues" in previous and "identity_issues" not in data:
                data["identity_issues"] = list(previous["identity_issues"])
            _record(
                db, run_dir, attempt, operation, data, new_raw, budget,
                preserve_previous_evidence=True, keep_claims=keep_claims,
            )
        except (TypeError, KeyError, ValueError, OverflowError):
            with store.transaction(db):
                attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")
        return

    target_state = cleanup.get("target_state", "unknown")
    target_exit = cleanup.get("target_exit") if target_state == "exited" else None
    raw = _merge_evidence(cleanup.get("evidence"))
    if not raw:
        fallback = encoded({
            "reason": "controller_interrupted",
            "cleanup_state": cleanup["cleanup_state"],
            "preset_applied": sorted((preset_state or {}).get("applied", {}).keys()),
        })
        raw = {f"recovery/{digest(fallback)[:12]}.json": fallback}
    reason_code = _first_not_none(cleanup.get("reason_code"), "controller_interrupted")
    built = {
        "operation_id": request["operation_id"],
        "completed": False,
        "observation_end": "interrupted",
        "start_state": cleanup.get("start_state", "unknown"),
        "target_state": target_state,
        "target_exit": target_exit,
        "cleanup_state": cleanup["cleanup_state"],
        "reason_code": reason_code,
        "actual_target_id": _first_not_none(
            cleanup.get("actual_target_id"),
            (preset_state or {}).get("actual_target_id"),
        ),
        "actual_artifact_sha256": _first_not_none(
            cleanup.get("actual_artifact_sha256"),
            (preset_state or {}).get("actual_artifact_sha256"),
        ),
        "checks": _merge_restore_checks([], cleanup.get("checks")),
        "metrics": [],
        "evidence": raw,
    }
    actual_components = _first_not_none(
        cleanup.get("actual_artifact_components"),
        (preset_state or {}).get("actual_artifact_components"),
    )
    if actual_components is not None:
        built["actual_artifact_components"] = actual_components
    for unit_key in ("host_boot_id", "guest_instance_id"):
        value = _first_not_none(cleanup.get(unit_key), (preset_state or {}).get(unit_key))
        if value is not None:
            built[unit_key] = value
    _validate_and_record(db, run_dir, attempt, operation, request, built, budget, keep_claims=keep_claims)


def _validate_and_record(db, run_dir, attempt, operation, request, receipt, budget, *, keep_claims=False):
    """校验回执并将证据与状态原子入账；回执非法时保留资源待查。"""
    try:
        data, raw = receipts.validate(request, receipt)
        _record(db, run_dir, attempt, operation, data, raw, budget, keep_claims=keep_claims)
    except (TypeError, KeyError, ValueError, OverflowError):
        with store.transaction(db):
            attempts.hold(db, attempt, operation, "invalid_or_conflicting_receipt")


def exchange(db, run_dir, attempt, operation, adapter, budget, *, keep_claims=False):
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
    request = json.loads(store.json_text(operation["payload"]))
    request["payload_sha256"] = operation["payload_sha256"]

    if current_protocol == "staged":
        if issuing:
            slot = request["slot"]
            timeouts = _stage_timeouts(adapter, slot)
            try:
                before = call_with_timeout(timeouts.get("probe_s"), adapter.probe, slot)
            except sqlite3.Error:
                raise
            except Exception:
                with store.transaction(db):
                    store.set_slot_state(db, attempt["plan_id"], attempt["slot_id"], "waiting", "probe_error")
                return
            operation["adapter_protocol"] = "staged"
            attempts.issue(db, attempt, operation)
            _execute_staged(
                db, run_dir, attempt, operation, adapter, budget, request, before, timeouts,
                keep_claims=keep_claims,
            )
        else:
            _recover_staged(
                db, run_dir, attempt, operation, adapter, budget, request,
                keep_claims=keep_claims,
            )
        return

    if issuing:
        operation["adapter_protocol"] = "legacy"
        attempts.issue(db, attempt, operation)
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
    _validate_and_record(db, run_dir, attempt, operation, request, receipt, budget, keep_claims=keep_claims)


def _record(db, run_dir, attempt, operation, data, raw, budget, *, preserve_previous_evidence=False, keep_claims=False):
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
    base = {key: attempt[key] for key in ("plan_id", "slot_id", "block_id", "variant_id",
                                          "case_id", "case_version", "attempt_id")}
    base["instance_id"] = attempt.get("instance_id", attempt["case_id"])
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
        attempts.finish(db, attempt, operation, receipt, budget, keep_claims=keep_claims)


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
