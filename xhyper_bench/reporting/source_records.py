"""Read field values from archived Android TSV, CASE and memory logs.

The frozen operation list is supplied independently of the rows being checked.
A matching line hash proves provenance, not agreement with an exported value.
"""
import re
from statistics import median

from ..files import encoded


def is_export(citations):
    return bool({"control_flow_row", "workload_row", "guest_mem_verify", "race_runner_case",
                 "gup_longterm_tap", "gup_test_tap"}.intersection(citations))


def _integer(text, key):
    match = re.search(r"(?:^|\s)" + re.escape(key) + r"[= ](-?\d+)(?:\s|$)", text)
    return int(match[1]) if match else None


def _parse(key, line, text, row, number):
    if key == "workload_row":
        fields = line.split("\t")
        if len(fields) != 15 or fields[0] != "WORKLOAD":
            raise ValueError("workload_format")
        rounds, rc, content, *numbers = map(int, fields[3:14])
        result = dict(case="workload."+fields[1], rounds=rounds, attempts=rounds, rc=rc,
                      content_ok=content == 1)
        if fields[2] == "PASS":
            result["succeeded"] = rounds
        keys = ("elapsed_ns", "cpu_ns", "p50_ns", "p95_ns", "p99_ns", "max_ns",
                "residual_pin_pages", "residual_vmlck_kb")
        result.update(zip(keys, numbers, strict=True))
        return result
    if key == "race_runner_case":
        tag, name, _, values = line.split("\t", 3)
        if tag != "CASE":
            raise ValueError("case_format")
        result = dict(case="kmod."+name)
        fields = {"ret": "rc", "succeeded": "succeeded", "putback": "left", "calls": "attempts",
                  "first_err": "rc", "pinnable": "succeeded"}
        for field, target in fields.items():
            value = _integer(values, field)
            if value is not None and row.get(target) is not None:
                result[target] = value
        if name.startswith("cma_10_"):
            samples = text.splitlines()[number-4:number-1]
            if len(samples) != 3 or any(not s.startswith(f"# CMA10_SAMPLE round={i} ")
                                        for i,s in enumerate(samples, 1)):
                raise ValueError("missing_cma_samples")
            result["elapsed_ns"] = 1000 * median(_integer(s, "pin_elapsed_us") for s in samples)
            result["rc"] = median(_integer(s, "pin_ret") for s in samples)
        count = re.search(r"\bok=(\d+)/(\d+)", values)
        if count:
            ok, total = map(int, count.groups())
            result.update(succeeded=ok, left=total-ok)
        for field in ("elapsed_us", "wall_us"):
            value = _integer(values, field)
            if value is not None:
                result["elapsed_ns"] = 1000 * value
                if row.get("raw_elapsed_us") is not None:
                    result["raw_elapsed_us"] = value
        return result
    if key in ("gup_test_tap", "gup_longterm_tap"):
        outcome = re.fullmatch(r"ok (\d+) (.+)", line)
        if not outcome or number < 2:
            raise ValueError("missing_tap_result")
        if key == "gup_longterm_tap":
            skipped = "# SKIP" in line
            return dict(case=f"gup_longterm.tap_{int(outcome[1]):02d}", attempts=0 if skipped else 1,
                        succeeded=None if skipped else 1, left=None if skipped else 0,
                        operation_outcome="SKIPPED" if skipped else "OPERATION_SUCCEEDED")
        prev = text.splitlines()[number-2]
        match = re.match(r"# (\w+): (?:Time: get:(\d+) put:(\d+) us|done)", prev)
        status = re.fullmatch(r"ioctl status (-?\d+)", outcome[2])
        if not match or not status:
            raise ValueError("missing_gup_timing")
        elapsed = 1000 * (int(match[2])+int(match[3])) if match[2] else None
        return dict(case="gup_test."+match[1].lower(), rc=int(status[1]), elapsed_ns=elapsed, attempts=1)
    if key == "control_flow_row":
        fields = dict(zip(text.splitlines()[0].split("\t"), line.split("\t"), strict=True))
        if "commit_sha" in fields:
            result = dict(kernel=fields["commit_sha"])
            for field in ("pages", "rc", "succeeded", "left"):
                result[field] = int(fields[field])
            result["attempts"] = int(fields[fields["path"] + "_calls"])
            return result
        return dict(rc=int(fields["gup_result"]), attempts=int(fields["gups"]))
    if key == "guest_mem_verify":
        records = text.splitlines()
        rounds = records[:-1]
        if not (rounds and records[-1].startswith("GUEST_MEM_SUSTAINED_ALL_OK ")):
            raise ValueError("missing_guest_tail")
        amounts = []
        for i, event in enumerate(rounds, 1):
            if not event.startswith(f"GUEST_MEM_ROUND_OK round={i}/{len(rounds)} "):
                raise ValueError("guest_round_order")
            amounts.append(_integer(event, "new_pages"))
        total = sum(amounts)
        if total != _integer(records[-1], "total_touched_pages"):
            raise ValueError("guest_total")
        return dict(touched_pages=total, touched_mib=total/256 if total % 256 else total//256,
                    pages=total, succeeded=total)
    if key == "exit_status":
        return {"rc": int(line)}
    if key == "serial_boot":
        return {"boot_events_ok": "All boot events are fired" in line}
    if key in ("pre_state", "post_state"):
        result = {}
        for field, pattern in (("boot_id", r"^boot_id=([\da-f-]+)$"),
                               ("boot_sha256", r"^([a-f0-9]{64})\s+/dev/block/by-name/boot_[ab]$")):
            values = set(re.findall(pattern, text, re.M))
            if len(values) > 1:
                raise ValueError("conflicting_identity")
            if values:
                result[field] = values.pop()
        return result
    return {}


def audit(root, row, expected, citations):
    from .admission import blob, lines

    problems, verified = [], {}
    refs = row.get("evidence_map") or {}
    if not isinstance(refs, dict):
        return dict(errors=["malformed_map"], verified={})
    if expected is None:
        problems.append("unplanned_operation")
        expected = {}
    for field, value in expected.get("identity", {}).items():
        if encoded(row.get(field)) != encoded(value):
            problems.append("identity:" + field)
    for field, ref in expected.get("origin", {}).items():
        if encoded(refs.get(field)) != encoded(ref):
            problems.append("foreign_source:" + field)
    counts = {}
    for key, ref in refs.items():
        if citations.get(key) != "verified_file_and_range":
            problems.append(key + ":" + citations.get(key, "missing"))
            continue
        try:
            text = blob(root, ref).decode()
            line = lines(root, ref)[0]
            if key in ("pre_mem", "post_mem"):
                counts[key] = [_integer(text, "nr_foll_pin_" + word) for word in ("acquired", "released")]
            values = _parse(key, line, text, row, ref.get("line_start", ref.get("line")))
            for field, value in values.items():
                if encoded(value) != encoded(row.get(field)):
                    problems.append("raw_mismatch:" + field)
                else:
                    verified[field] = value
        except (KeyError, TypeError, IndexError, OSError, ValueError, AttributeError):
            problems.append("unreadable_source:" + key)
    if counts:
        for i, field in enumerate(("pin_acquired_delta", "pin_released_delta")):
            try:
                value = counts["post_mem"][i] - counts["pre_mem"][i]
                if encoded(value) != encoded(row.get(field)):
                    problems.append("raw_mismatch:" + field)
                else:
                    verified[field] = value
            except (KeyError, TypeError):
                problems.append("missing_counter:" + field)
    for field, ref in (row.get("unverified_empty_artifacts") or {}).items():
        try:
            if field in refs or ref["bytes"] != 0 or blob(root, ref) != b"":
                problems.append("invalid_empty_artifact:" + field)
        except (KeyError, OSError, ValueError, TypeError):
            problems.append("missing_empty_artifact:" + field)
    for problem in problems:
        if problem.startswith("raw_mismatch:"):
            verified.pop(problem.split(":", 1)[1], None)
    return dict(errors=sorted(set(problems)), verified=verified)
