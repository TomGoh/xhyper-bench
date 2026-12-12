"""按计划格与按尝试两种计数单位统计执行覆盖情况。

格级指标分别衡量授权首试完成数和授权重试后的完成数。尝试级指标计入全部
尝试，含额外或未经授权的记录。未决（pending）与中断（interrupted）结果均独立计数，
使 not_completed 仅反映目标侧真实失败、超时或前置不满足，并保留未启动格与预期指标。
"""
from collections import Counter, defaultdict


def _indexed(rows, field):
    """按一个字段把记录分组，保留组内的输入顺序。

    Args:
        rows: 要分组的记录序列。
        field: 用于查找组键的记录字段。

    Returns:
        键到记录列表的 defaultdict，缺失键可取得空列表。
    """
    groups = defaultdict(list)
    for row in rows:
        groups[row[field]].append(row)
    return groups


def _pending(attempt):
    """判断一次尝试的完成结果是否仍待确认。

    Args:
        attempt: 含 completed 与可选 observation_end 的尝试行。

    Returns:
        尝试尚未完成且观测末端缺失或为 observer_lost 时返回 True。
    """
    return attempt["completed"] is not True and attempt.get("observation_end") in (None, "observer_lost")


def _interrupted(attempt):
    """判断一次尝试是否因控制端中断或收集异常而未完成。

    Args:
        attempt: 含 completed 与可选 observation_end 的尝试行。

    Returns:
        尝试尚未完成且观测末端为 interrupted 时返回 True。
    """
    return attempt["completed"] is not True and attempt.get("observation_end") == "interrupted"


def _rate(successes, total, pending, interrupted=0):
    """按给定分母计算完成比例，并分别保留待定、中断与已知未完成数。

    Args:
        successes: 对应口径下的完成数。
        total: 同一口径下的总计数。
        pending: 仍待确认的计数，属于 total 中尚未完成的部分。
        interrupted: 因控制端中断或框架异常终止的计数，独立于目标侧失败。

    Returns:
        含 completed、denominator、fraction、pending、interrupted 和 not_completed 的字典；
        分母为零时 fraction 为 None。
    """
    return {
        "completed": successes,
        "denominator": total,
        "fraction": successes / total if total else None,
        "pending": pending,
        "interrupted": interrupted,
        "not_completed": total - successes - pending - interrupted,
    }


def _coverage(slots, attempts, attempts_by_slot):
    """计算同一组计划格的首试、所有尝试及重试后三种完成口径。

    Args:
        slots: 选定的计划格行，含其当前状态。
        attempts: 属于这些格的全部尝试，包含未授权尝试。
        attempts_by_slot: 从 slot_id 到尝试列表的索引，用于识别首试、重试和空格。

    Returns:
        三种完成比例、未授权数、没有尝试记录的格数、启动与观测末端分布，
        以及每个计划格的标识、状态、原因和关联尝试列表。
    """
    first_success = final_success = 0
    first_pending = final_pending = 0
    first_interrupted = final_interrupted = 0
    rows = []
    for slot in slots:
        slot_attempts = attempts_by_slot[slot["slot_id"]]
        authorized = [a for a in slot_attempts if a["authorized"]]
        first = next((a for a in authorized if a["attempt_no"] == 1), None)
        first_success += bool(first and first["completed"] is True)
        can_run = slot.get("state") not in ("cancelled", "completed", "exhausted", "skipped")
        first_pending += _pending(first) if first else (not slot_attempts and can_run)
        first_interrupted += bool(first and _interrupted(first))
        done = any(a["completed"] is True for a in authorized)
        final_success += done
        is_final_pending = (not done) and (can_run or any(_pending(a) for a in authorized))
        final_pending += is_final_pending
        if (not done) and (not is_final_pending) and authorized:
            latest_auth = max(authorized, key=lambda a: a["attempt_no"])
            if _interrupted(latest_auth):
                final_interrupted += 1
        instance_id = slot.get("instance_id") if slot.get("instance_id") is not None else slot.get("case_id")
        rows.append({**{key: slot.get(key) for key in
                        ("slot_id", "block_id", "variant_id", "case_id", "state", "reason")},
                     "instance_id": instance_id,
                     "attempt_ids": [a["attempt_id"] for a in slot_attempts]})
    return {
        "first_attempt": _rate(first_success, len(rows), first_pending, first_interrupted),
        "all_attempts": _rate(
            sum(a["completed"] is True for a in attempts),
            len(attempts),
            sum(_pending(a) for a in attempts),
            sum(_interrupted(a) for a in attempts),
        ),
        "after_retries": _rate(final_success, len(rows), final_pending, final_interrupted),
        "unauthorized_attempts": sum(not a["authorized"] for a in attempts),
        "unstarted_slots": sum(not row["attempt_ids"] for row in rows),
        "start_states": dict(Counter(a.get("start_state", "unknown") for a in attempts)),
        "observation_ends": dict(Counter(a.get("observation_end") or "ongoing" for a in attempts)),
        "slots": rows,
    }


def summarize_coverage(snapshot, observations):
    """为整个计划和每个变体计算覆盖率，并点数每个预期指标。

    Args:
        snapshot: 包含计划格、预期指标描述符和全部尝试的已验证快照。
        observations: 经过分类的观测行，每行拥有 slot_id、metric_id 和 exclusions。

    Returns:
        (计划覆盖率, 按变体的覆盖率) 二元组。计划级的每格列出每个预期指标的
        已记录行数和无排除原因的首试行数；变体级摘要省略逐格明细。
    """
    slots = snapshot["slots"]
    attempts = snapshot["attempts"]
    attempts_by_slot = _indexed(attempts, "slot_id")
    all_slots = _coverage(slots, attempts, attempts_by_slot)
    observations_by_slot = _indexed(observations, "slot_id")
    for slot, cell in zip(slots, all_slots["slots"]):
        observed = observations_by_slot[slot["slot_id"]]
        cell["expected_metrics"] = {
            key: {"recorded": sum(r["metric_id"] == key for r in observed),
                  "included_first_attempt": sum(r["metric_id"] == key and not r["exclusions"] for r in observed)}
            for key in slot.get("metrics", {})
        }

    by_variant = {}
    for variant, planned in _indexed(slots, "variant_id").items():
        variant_attempts = [a for slot in planned for a in attempts_by_slot[slot["slot_id"]]]
        summary = _coverage(planned, variant_attempts, attempts_by_slot)
        del summary["slots"]
        by_variant[variant] = summary
    return all_slots, by_variant
