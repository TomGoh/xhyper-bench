"""对已解码的快照进行跨表一致性校验。

模块在内存中索引计划格、尝试、操作、事件和证据。校验覆盖冻结计划中的格、
重试父记录、观测唯一性，以及每条引用指向的记录与所属尝试。它由快照读取器
在完成文件摘要和行数检查后调用。
"""
from ..files import encoded
from ..measurements import is_sha256_hex, validate_clock_domain
from .format import TABLES


def _index(rows, key):
    """使用指定字段把记录列表索引为单值映射。

    Args:
        rows: 已解码的表记录序列。
        key: 每行中可用于建立索引的主键字段。

    Returns:
        从主键值到原始行的字典，便于在其余表中解析引用。

    Raises:
        ValueError: 主键为 None 或重复。
        KeyError: 行缺少主键字段。
    """
    result = {}
    for row in rows:
        value = row[key]
        if value is None or value in result:
            raise ValueError(f"empty or duplicate {key}: {value}")
        result[value] = row
    return result


def validate_links(snap):
    """核对计划成员、重试链以及事件、证据与操作的归属。

    Args:
        snap: 已通过文件层校验的快照字典，含计划与全部记录表。

    Raises:
        ValueError: 主键、观测键或格内尝试序号重复；冻结字段不一致；重试
            引用同格以外或序号不更早的尝试；行所指的计划、格或引用归属不符。
        KeyError: 行缺少用于连接或校验的必填字段。
    """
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
        for unit_field in ("host_boot_id", "guest_instance_id"):
            val = attempt.get(unit_field)
            if val is not None and (not isinstance(val, str) or not val.strip()):
                raise ValueError(f"invalid {unit_field} for {key}")
        components = attempt.get("actual_artifact_components")
        if components is not None and (
            not isinstance(components, dict)
            or any(not isinstance(k, str) or not k or not is_sha256_hex(v)
                   for k, v in components.items())
        ):
            raise ValueError(f"invalid actual_artifact_components for {key}")
        if key[1] == 1 and attempt.get("retry_of") is not None:
            raise ValueError(f"first attempt has a retry parent: {key}")
        previous = attempts.get(attempt.get("retry_of"))
        if key[1] > 1 and (not previous or previous["slot_id"] != key[0]
                            or previous["attempt_no"] >= key[1]):
            raise ValueError(f"invalid retry parent for {key}")
    measurements = set()
    plan_id = snap["plan"].get("plan_id")
    for row in snap["metrics"]:
        validate_clock_domain(
            row.get("clock_domain"),
            plan_id=plan_id,
            attempt_id=row.get("attempt_id"),
            metric_id=row.get("metric_id"),
        )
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
