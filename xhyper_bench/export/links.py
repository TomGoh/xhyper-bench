"""在文件摘要校验之后核对快照的冻结字段、操作意图、观测与引用归属。"""

from ..files import digest, encoded
from ..measurements import observation_key, valid_components, validate_slot_owner
from .format import TABLES


def _name(value):
    return isinstance(value, str) and bool(value.strip())


def _event_number(value):
    return type(value) is int and value > 0


def _index(rows, key):
    """在构造字典之前检查主键类型，避免布尔值与整数混用或容器参与哈希。"""
    result = {}
    valid = _event_number if key == "event_seq" else _name
    if not isinstance(rows, list):
        raise ValueError(f"expected a list of rows with {key}")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"invalid row with {key}")
        value = row.get(key)
        if not valid(value) or value in result:
            raise ValueError(f"invalid or duplicate {key}: {value}")
        result[value] = row
    return result


def _frozen_slots(plan, slots):
    """校验运行时计划格，仅允许状态和归属等运行时字段由账本补充。"""
    if "slots" not in plan:
        # 历史快照可能只保留运行时格表。
        return {sid: {k: v for k, v in row.items() if k not in ("plan_id", "state", "reason")}
                for sid, row in slots.items()}
    planned = _index(plan["slots"], "slot_id")
    if planned.keys() != slots.keys():
        raise ValueError("exported slots do not cover the frozen plan")
    for sid, frozen in planned.items():
        runtime = slots[sid]
        if any(k not in runtime or encoded(runtime[k]) != encoded(v) for k, v in frozen.items()):
            raise ValueError(f"slot differs from frozen plan: {sid}")
        if runtime.keys() - frozen.keys() - {"plan_id", "state", "reason"}:
            raise ValueError(f"unexpected slot fields outside frozen plan: {sid}")
    return planned


def _validate_attempts(attempts, slots):
    numbers = set()
    for attempt in attempts.values():
        sid, number = attempt.get("slot_id"), attempt.get("attempt_no")
        if (not _name(sid) or sid not in slots or type(number) is not int or number < 1
                or (sid, number) in numbers):
            raise ValueError(f"invalid slot or attempt number: {sid}, {number}")
        numbers.add((sid, number))
        aid = attempt["attempt_id"]
        if type(attempt.get("authorized")) is not bool or type(attempt.get("completed")) is not bool:
            raise ValueError(f"invalid authorization or completion flag: {aid}")
        for field in ("host_boot_id", "guest_instance_id"):
            if attempt.get(field) is not None and not _name(attempt[field]):
                raise ValueError(f"invalid {field} for {aid}")
        components = attempt.get("actual_artifact_components")
        if components is not None and not valid_components(components):
            raise ValueError(f"invalid actual_artifact_components for {aid}")
        parent = attempt.get("retry_of")
        if number == 1:
            if parent is not None:
                raise ValueError(f"first attempt has a retry parent: {aid}")
        elif not _name(parent) or parent not in attempts:
            raise ValueError(f"invalid retry parent for {aid}")
    # 先验证所有序号的类型，再比较父子记录，不依赖文件行序。
    for attempt in attempts.values():
        if attempt["attempt_no"] > 1:
            previous = attempts[attempt["retry_of"]]
            if previous["slot_id"] != attempt["slot_id"] or previous["attempt_no"] >= attempt["attempt_no"]:
                raise ValueError(f"invalid retry parent for {attempt['attempt_id']}")


def _validate_payload(operation, slot, plan_id):
    """从操作内层载荷校验摘要与所有者，并与独立保存的冻结格逐字节核对。"""
    oid = operation["operation_id"]
    payload = operation.get("payload")
    if not isinstance(payload, dict) or operation.get("payload_sha256") != digest(encoded(payload)):
        raise ValueError(f"invalid payload_sha256 for operation {oid}")
    if operation.get("plan_id") != plan_id or operation.get("slot_id") != slot["slot_id"]:
        raise ValueError(f"operation owner mismatch: {oid}")
    for field in ("plan_id", "operation_id", "attempt_id"):
        if payload.get(field) != operation[field]:
            raise ValueError(f"operation payload {field} mismatch: {oid}")
    if encoded(payload.get("slot")) != encoded(slot):
        raise ValueError(f"operation payload differs from frozen slot: {oid}")
    if encoded(payload.get("timeout_s")) != encoded(slot.get("timeout_s")):
        raise ValueError(f"operation payload timeout_s mismatch: {oid}")


def _validate_refs(row, field, index, valid):
    refs = row.get(field, [])
    if not isinstance(refs, list):
        raise ValueError(f"invalid {field}")
    if any(not valid(ref) for ref in refs) or len(refs) != len(set(refs)):
        raise ValueError(f"invalid or duplicate {field}")
    if field == "operation_refs" and row.get("operation_id") is not None:
        if not _name(row["operation_id"]):
            raise ValueError("invalid operation_id")
        refs = [*refs, row["operation_id"]]
    aid = row.get("attempt_id")
    for ref in refs:
        check_attempt = aid is not None or field == "operation_refs"
        if ref not in index or (check_attempt and index[ref].get("attempt_id") != aid):
            raise ValueError(f"unresolved or misattributed {field}: {ref}")


def validate_links(snap):
    """核对一次账本修订。格式或关联有误时抛出 ValueError。"""
    plan = snap["plan"]
    slots = _frozen_slots(plan, _index(snap["slots"], "slot_id"))
    attempts = _index(snap["attempts"], "attempt_id")
    operations = _index(snap["operations"], "operation_id")
    evidence = _index(snap["evidence"], "path")
    events = _index(snap["events"], "event_seq")
    _validate_attempts(attempts, slots)
    for table in TABLES:
        seen = set()
        for row in snap[table]:
            aid = row.get("attempt_id")
            if row.get("plan_id", plan["plan_id"]) != plan["plan_id"]:
                raise ValueError("row belongs to another plan")
            if aid is not None and (not _name(aid) or aid not in attempts):
                raise ValueError(f"unknown attempt {aid}")
            if table in ("checks", "metrics", "operations", "evidence") and aid is None:
                raise ValueError(f"missing owner for {table} row")
            if aid is not None:
                slot = slots[attempts[aid]["slot_id"]]
                validate_slot_owner(row, slot)
                if table == "operations":
                    _validate_payload(row, slot, plan["plan_id"])
            if table in ("checks", "metrics"):
                try:
                    key = aid, observation_key(table, row, historical=True)
                except ValueError as exc:
                    raise ValueError(f"{table} plan={plan['plan_id']} attempt={aid}: {exc}") from exc
                if key in seen:
                    raise ValueError(f"duplicate {table} observation {key}")
                seen.add(key)
            _validate_refs(row, "event_refs", events, _event_number)
            _validate_refs(row, "evidence_refs", evidence, _name)
            _validate_refs(row, "operation_refs", operations, _name)
