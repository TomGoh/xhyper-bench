"""Import independent experiment records without promoting assertions to measurements.

The sealed index is a separate, pre-agreed list of operations and identities.
Only independently sourced, unit-bound facts may enter scores. Input paths
are relative to the evidence root. Raw records are never modified.
"""
from collections import defaultdict
from pathlib import Path
import re
from uuid import UUID

from ..files import digest, encoded
from ..workloads.coexistence import object_json
from . import desktop

SOURCES = {"offline_model", "diagnostic_kmod", "clean_boot"}
RESIDUALS = ("residual_pin_pages", "residual_isolated_anon_pages",
             "residual_isolated_file_pages", "residual_vmlck_kb")
FRONTENDS = {"host_only", "headless_minimal_linux", "standalone_ohviewer", "system_vmlauncher"}


def sha(value):
    return isinstance(value, str) and bool(re.fullmatch("[a-f0-9]{64}", value))


def integer(value):
    return type(value) is int and value >= 0


def commit_matches(release, commit):
    if not isinstance(release, str) or not isinstance(commit, str) or not re.fullmatch("[a-f0-9]{40}", commit):
        return False
    match = re.search(r"-g([0-9a-f]{7,40})$", release)
    return bool(match and commit.startswith(match[1]))


def semantic_errors(row):
    """Field-level diagnostics. This check alone never authorizes a score."""
    errors = {}
    if (row.get("schema") != 2 or row.get("interface_version") != "1.0.0"
            or row.get("source") not in SOURCES):
        errors["unsupported_contract"] = 2
    if not row.get("operation_id") or not row.get("case"):
        errors["missing_operation"] = 2
    if row.get("uname_release") and not commit_matches(row["uname_release"], row.get("kernel")):
        errors["wrong_kernel"] = 3
    seq = row.get("boot_load_seq")
    taint = row.get("tainted_pre")
    if (integer(seq) and seq > 1 or integer(taint) and taint & 0x3000) and row.get("same_boot_retry") is not True:
        errors["false_cold_boot"] = 3
    if row.get("source") == "offline_model" and any(row.get(k) is not None for k in
            ("boot_id", "elapsed_ns", "cpu_ns", "content_ok", "residual_clean", *RESIDUALS)):
        errors["simulation_as_device"] = 4
    provenance = row.get("provenance")
    if (provenance not in ("device_measured", "fresh_clean_boot", "archived_recomputed",
                           "offline_simulation", "synthetic_sample")
            and not re.fullmatch(r"archived_[0-9]{8}", str(provenance))):
        errors["unknown_provenance"] = 2
    if row.get("content_ok") is not None and (type(row["content_ok"]) is not bool
            or str(row.get("case", "")).startswith("kmod.mig_")):
        errors["unmeasured_content"] = 4
    if row.get("drains") is not None and (not integer(row["drains"])
            or row.get("drains_source") not in ("per_request", "trace", "per_request_trace")):
        errors["unbound_drains"] = 4
    if row.get("residual_clean") is True and any(row.get(k) not in (0, None) for k in RESIDUALS):
        errors["residual_conflict"] = 4
    if row.get("residual") is not None:
        errors["mixed_residual_units"] = 4
    for key in ("elapsed_ns", "cpu_ns", "pages_succeeded", "configured_capacity_pages",
                "touched_pages", "call_attempts", "call_succeeded", *RESIDUALS):
        if row.get(key) is not None and not integer(row[key]):
            errors["invalid_" + key] = 4
    if row.get("raw_elapsed_us") is not None and (not integer(row["raw_elapsed_us"])
            or row.get("elapsed_ns") != row["raw_elapsed_us"] * 1000):
        errors["wrong_unit"] = 4
    if row.get("elapsed_ns") is not None and row.get("elapsed_unit", "ns") != "ns":
        errors["wrong_unit"] = 4
    if row.get("triggered") is True and (row.get("rc") == -38 or "ENOSYS" in str(row.get("detail"))
            or "mlock" in str(row.get("case")) or row.get("evidence_tier") == "global_counter_only"
            or row.get("nodes_supplied") is False):
        errors["unproven_trigger"] = 4
    if row.get("source") == "clean_boot" and row.get("scenario") not in ("android.host-only", "openharmony.vm"):
        errors["unknown_scenario"] = 2
    if row.get("triggered") is True and row.get("case") == "workload.ordinary_move_pages_madvise_1m":
        if row.get("nodes_supplied") is not True or row.get("evidence_tier") != "per_request_migration":
            errors["unproven_trigger"] = 4
    if (integer(row.get("call_succeeded")) and integer(row.get("call_attempts"))
            and row["call_succeeded"] > row["call_attempts"]):
        errors["call_accounting"] = 4
    if row.get("operation_outcome") in ("SUCCEEDED", "OPERATION_SUCCEEDED") and row.get("rc") not in (None, 0):
        # A successful GUP diagnostic returns its page count. Other operations use zero.
        if not (row.get("source") == "diagnostic_kmod" and str(row.get("case")).startswith("kmod.cma_")
                and integer(row["rc"]) and row["rc"] == row.get("pages")):
            errors["contradictory_return"] = 4
    if row.get("operation_outcome") == "EXPECTED_FAIL" and not row.get("rc"):
        errors["missing_expected_failure"] = 4
    if row.get("source") == "clean_boot":
        if row.get("kmod_loaded") is True or (integer(row.get("pre_tainted")) and row["pre_tainted"] & 0x3000):
            errors["modules_or_taint"] = 3
        if row.get("scenario") == "android.host-only":
            rounds = row.get("rounds") or row.get("call_attempts")
            if integer(rounds) and rounds > 1:
                tail = [row.get(k) for k in ("p50_ns", "p95_ns", "p99_ns", "max_ns")]
                if not all(integer(t) and t > 0 for t in tail):
                    errors["missing_latency_tail"] = 2
                elif tail != sorted(tail):
                    errors["quantile_order"] = 4
    if row.get("scenario") == "openharmony.vm":
        touched = row.get("touched_pages")
        if any(row.get(k) is not None and row[k] != touched for k in ("pages_succeeded", "succeeded", "pages")):
            errors["capacity_not_touched"] = 4
        if integer(touched) and row.get("touched_mib") is not None and (
                not integer(row["touched_mib"]) or row["touched_mib"] * 256 != touched):
            errors["wrong_page_unit"] = 4
        poll = row.get("boot_events_sec", row.get("boot_observed_poll_host_s"))
        if integer(poll) and row.get("elapsed_ns") == poll * 10**9:
            errors["poll_as_latency"] = 4
        if row.get("desktop_interaction_ok") is True and row.get("desktop_interaction_verdict") != "CONFIRMED_NATURAL":
            errors["unsupported_desktop"] = 4
    if row.get("schema") == 1:
        if row.get("source") == "diagnostic_kmod" and row.get("drains") is not None:
            errors["legacy_drain_flag"] = 4
        if row.get("scenario") == "openharmony.vm" and row.get("triggered") is True:
            errors["global_counter_as_trigger"] = 4
        if row.get("source") == "clean_boot" and row.get("attempts") and row.get("retries") == 0:
            errors["iteration_not_request"] = 4
    return errors


def blob(root, ref):
    """A proof file must remain below the frozen evidence root."""
    root = Path(root).resolve(strict=True)
    path = Path(ref["file"])
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError("invalid evidence path")
    file = root / path
    if file.resolve(strict=True) != file or not file.is_file():
        raise ValueError("nonregular evidence")
    data = file.read_bytes()
    if not sha(ref.get("sha256")) or digest(data) != ref["sha256"]:
        raise ValueError("evidence_digest")
    return data


def lines(root, ref):
    """Check file digest and one-based range, including the last line."""
    data = blob(root, ref)
    first = ref.get("line_start", ref.get("line"))
    last = ref.get("line_end", first)
    content = data.decode().splitlines()
    if not (integer(first) and integer(last) and 1 <= first <= last <= len(content)):
        raise ValueError("evidence_range")
    selected = content[first-1:last]
    if not selected or any(not s.strip() for s in selected):
        raise ValueError("empty_evidence")
    return selected


def references(root, row):
    """Audit named citations independently. A missing desktop line cannot invalidate another aspect."""
    refs = row.get("evidence_map") or {}
    if not isinstance(refs, dict):
        return {"record": "malformed_map"}
    refs = dict(refs)
    if row.get("evidence") is not None:
        refs["$record"] = row["evidence"]
    tokens = set(re.findall(r"run_r[0-9]+_\w+", str(row.get("operation_id"))))
    status = {}
    for key, ref in refs.items():
        try:
            lines(root, ref)
            cited = set(re.findall(r"run_r[0-9]+_\w+", ref["file"]))
            status[key] = "foreign_round" if tokens and cited - tokens else "verified_file_and_range"
        except (KeyError, OSError, TypeError, ValueError, AttributeError) as exc:
            status[key] = str(exc) if isinstance(exc, ValueError) else "missing_evidence"
    return status


def fixture(rows, raw, kernel, count):
    """Validate a legacy CASE table against the complete log, before any interpretation."""
    if len(rows) != count:
        return "REJECT_row_count"
    if len({r["operation_id"] for r in rows}) != len(rows) or len({r["case"] for r in rows}) != len(rows):
        return "REJECT_duplicate"
    for r in rows:
        if r["kernel"] != kernel:
            return "REJECT_wrong_kernel"
        match = raw.get(r["case"].removeprefix("kmod."))
        if not match or r["evidence"]["line"] != match["line"]:
            return "REJECT_evidence_line"
        if "elapsed_us" in match and r["elapsed_ns"] != int(match["elapsed_us"]) * 1000:
            return "REJECT_unit"
    if not rows or rows[-1]["evidence"]["line"] != max(v["line"] for v in raw.values()):
        return "REJECT_missing_tail"
    return "ACCEPT" if len(raw) == count else "REJECT_row_count"


def environment(expected, observed):
    """Strict controls for scores. Unknown controls are never wildcard matches."""
    errors = []
    for key in ("device", "frontend_group", "components", "system", "topology", "online",
                "effective_cpus", "thp", "pressure", "power", "screen", "stay_on"):
        if expected.get(key) in (None, "", {}, "unknown") or encoded(expected[key]) != encoded(observed.get(key)):
            errors.append("condition:" + key)
    components = expected.get("components")
    required = {"xhyper", "manager", "host_probe", "toolchain", "config", "system"}
    if expected.get("frontend_group") != "host_only":
        required.update(("crosvm", "vm_config", "guest", "guest_probe"))
    if expected.get("frontend_group") in ("standalone_ohviewer", "system_vmlauncher"):
        required.add("frontend_apk")
    if (not isinstance(components, dict) or not required <= components.keys()
            or not all(sha(v) for v in components.values()) or not sha(expected.get("topology"))):
        errors.append("missing_components")
    if not expected.get("effective_cpus") or not expected.get("thp"):
        errors.append("missing_cpu_or_page_policy")
    if expected.get("frontend_group") not in FRONTENDS:
        errors.append("unknown_frontend")
    for key in ("temperature_mc", "uptime_s"):
        bounds = expected.get(key)
        if (not isinstance(bounds, list) or len(bounds) != 2 or not all(map(integer, bounds))
                or not integer(observed.get(key)) or not bounds[0] <= observed[key] <= bounds[1]):
            errors.append("condition:" + key)
    if observed.get("modules") != [] or not integer(observed.get("taint")) or observed["taint"] & 0x3000:
        errors.append("modules_or_taint")
    if observed.get("cold_boot") is not True or observed.get("runtime_load_verified") is not True:
        errors.append("cold_or_load_unproven")
    return errors


def _fact(root, row, key):
    """An evidence map names the exact JSON event for each independently scored quantity."""
    ref = row["evidence_map"][key]
    line, = lines(root, ref)
    fact = object_json(line)
    for field in ("operation_id", "batch_id", "round_id", "attempt_index", "boot_id", "kernel",
                  "boot_sha256", "frontend_group", "instance", "case", "source", "provenance"):
        if field not in fact or field not in row or encoded(fact[field]) != encoded(row[field]):
            raise ValueError("foreign_event:" + field)
    if fact["field"] != key or encoded(fact["value"]) != encoded(row[key]):
        raise ValueError("claim_mismatch:" + key)
    return fact


def _eligible(root, row, expected):
    if row["source"] != "clean_boot" or row.get("provenance") != "device_measured":
        return ["non_scoring_source"]
    if not expected:
        return ["missing_independent_manifest"]
    if any(row.get(k) is not None and (not integer(row[k]) or row[k] & 0x3000)
           for k in ("tainted_pre", "tainted_post")):
        return ["modules_or_taint"]
    if row.get("scenario") == "openharmony.vm" and row.get("frontend_group") not in (
            "standalone_ohviewer", "system_vmlauncher"):
        return ["wrong_frontend"]
    if not all(isinstance(row.get(k), str) and row[k] for k in ("batch_id", "round_id", "operation_id")):
        return ["missing_correlation"]
    if str(UUID(row["boot_id"])) != row["boot_id"] or row["boot_id"] != row["boot_id_end"]:
        return ["boot_identity"]
    if (not commit_matches(row["uname_release"], row["kernel"]) or row["kernel"] != expected["kernel"]
            or row["boot_sha256"] != expected["boot_sha256"] or not sha(row["boot_sha256"])
            or row["kernel_sha256"] != expected["kernel_sha256"] or not sha(row["kernel_sha256"])
            or row["condition_sha256"] != digest(encoded(expected["conditions"]))):
        return ["wrong_identity"]
    if (row.get("attempt_index") != 1 or type(row["attempt_index"]) is not int
            or type(row.get("boot_load_seq")) is not int or row.get("boot_load_seq") != 1 or row.get("same_boot_retry") is not False):
        return ["retry_not_first"]
    if any(row.get(k) != expected[k] for k in ("batch_id", "case", "round_id", "instance", "boot_id")):
        return ["manifest_binding"]
    if row.get("parent_attempt_id") is not None:
        return ["retry_not_first"]
    if row["frontend_group"] != expected["conditions"]["frontend_group"] or (
            (row["scenario"] == "android.host-only") != (row["frontend_group"] == "host_only")):
        return ["wrong_frontend"]
    if row["frontend_group"] != "host_only":
        instance = row["instance"]
        if (not instance or not instance.get("vm_instance_id") or instance.get("vm_fd_verified") is not True
                or not all(integer(instance.get(k)) and instance[k] > 0 for k in ("crosvm_pid","crosvm_starttime_ticks"))):
            return ["unbound_instance"]
    elif row["instance"] is not None:
        return ["unexpected_instance"]
    for key in ("before", "after", "cleanup_confirmed", "residual_clean", *RESIDUALS):
        _fact(root, row, key)
    if (row["cleanup_confirmed"] is not True or row["residual_clean"] is not True
            or any(type(row[k]) is not int or row[k] != 0 for k in RESIDUALS)):
        return ["unconfirmed_cleanup"]
    errors = []
    controls = expected["conditions"]
    for key in ("before", "after"):
        env = row[key]
        if (env["boot_id"] != row["boot_id"] or env["boot_sha256"] != row["boot_sha256"]
                or env["release"] != row["uname_release"] or env["kernel_sha256"] != row["kernel_sha256"]):
            return ["changed_boot"]
        errors.extend(environment(controls, env))
    return sorted(set(errors))


def _display(root, fact, row, binding):
    """Require an independent verdict over the same sequence and all original frame bytes."""
    bundle = fact["bundle"]
    judge = fact["judge"]
    if (not sha(binding.get("desktop_judge_sha256"))
            or binding["desktop_judge_sha256"] != digest(encoded(judge))
            or judge["desktop_interaction_verdict"] != "CONFIRMED_NATURAL"
            or judge["display_connection_verdict"] != "CONNECTED"
            or judge["correlation_verdict"] != "OK" or judge["input_verdict"] != "OK"
            or judge["frames_verdict"] != "NEW_VALID" or judge["surface_bound"] is not True
            or judge["assisted"] is not False or judge["frame_count_valid_new"] < 5
            or any(judge[k] != row[k] or bundle[k] != row[k] for k in
                   ("operation_id", "round_id", "boot_id", "frontend_group", "provenance"))):
        return False
    if (bundle["instance"] != row["instance"] or desktop.check(bundle) != "CONFIRMED_NATURAL"
            or bundle["components"]["crosvm_sha256"] != row["before"]["components"]["crosvm"]
            or bundle["components"]["frontend_apk_sha256"] != row["before"]["components"]["frontend_apk"]):
        return False
    frames = bundle["frames"]
    details = judge["frames_detail"]
    return (len(frames) == len(details)
            and all(d["frame_id"] == f["frame_id"] and d["pixel_metrics"]["sha256"] == f["sha256"]
                    and d["own_new"] is True and not d["unchanged"] and not d["clock_only"]
                    and d["pixel_metrics"]["non_black_ratio"] > 0
                    for d, f in zip(details, frames))
            and len({f["sha256"] for f in frames}) == len(frames)
            and all(blob(root, f).startswith(b"\x89PNG\r\n\x1a\n") for f in frames))


def path_evidence(root, row):
    """Return positive evidence only for device events tied to this request, never a batch counter."""
    if (row.get("source") not in ("clean_boot", "diagnostic_kmod")
            or row.get("provenance") != "device_measured" or row.get("triggered") is not True):
        return None
    try:
        fact = _fact(root, row, "triggered")
        req = fact["request_id"]
        if not isinstance(req, str) or not req or fact["scope"] != "per_request" or row["request_id"] != req:
            return None
        tier = row["evidence_tier"]
        counts = {"interface_only": "calls", "per_request_migration": "migrated_pages",
                  "per_request_retry": "retries"}
        count = fact[counts[tier]]
        if not integer(count) or not count or fact["evidence_tier"] != tier:
            return None
        return dict(request_id=req, tier=tier, quantity=counts[tier], value=count)
    except (ValueError, KeyError, TypeError, OSError, AttributeError, IndexError):
        return None


def admit(rows, root, manifest=None):
    """Separate rows, per-field exclusions and eligible values. No implicit zero filling."""
    expected = (manifest or {}).get("operations", [])
    ids = [r.get("operation_id") if isinstance(r.get("operation_id"), str) else None for r in rows]
    reasons = []
    if not rows:
        raise ValueError("empty export")
    if not all(isinstance(v, str) and v for v in ids):
        reasons.append("missing_operation")
    if len(set(ids)) != len(ids):
        reasons.append("duplicate")
    if manifest and (ids != expected or not ids or ids[-1] != manifest.get("tail")):
        reasons.append("missing_extra_or_reordered")
    decisions = []
    previous = defaultdict(set)
    for item in rows:
        if isinstance(item.get("boot_id"), str) and item.get("source") == "clean_boot":
            previous[item["boot_id"]].add(encoded([item.get("batch_id"),item.get("round_id"),item.get("kernel")]))
    for i, row in enumerate(rows):
        problems = semantic_errors(row)
        path = path_evidence(root, row)
        if row.get("triggered") is True and row.get("provenance") == "device_measured" and not path:
            problems["unproven_trigger"] = 4
        blocked = list(reasons)
        local = {"unsupported_desktop", "wrong_unit", "capacity_not_touched", "unmeasured_content",
                 "wrong_page_unit", "poll_as_latency", "unproven_trigger", "unbound_drains"}
        blocked.extend(sorted(set(problems) - local))
        citations = references(root, row)
        if not citations:
            blocked.append("missing_evidence")
        if "$record" in citations and citations["$record"] != "verified_file_and_range":
            blocked.append(citations["$record"])
        if "foreign_round" in citations.values():
            blocked.append("foreign_round")
        try:
            if not blocked:
                blocked.extend(_eligible(root, row, (manifest or {}).get("bindings", {}).get(ids[i])))
        except (ValueError, TypeError, KeyError, OSError, AttributeError, IndexError) as e:
            blocked.append(str(e) if isinstance(e, ValueError) else "missing_evidence")
        boot = row.get("boot_id")
        if isinstance(boot, str) and len(previous[boot]) > 1:
            blocked.append("repeated_boot")
        if row.get("source") != "clean_boot" or row.get("provenance") != "device_measured":
            if "non_scoring_source" not in blocked:
                blocked.append("non_scoring_source")
        if "unproven_trigger" in problems or any(r != "non_scoring_source" for r in blocked):
            path = None
        metrics = {}
        for field, unit in (("elapsed_ns", "ns"), ("cpu_ns", "ns"), ("touched_pages", "pages"),
                            ("boot_events_ok", "bool"), ("crosvm_exit_code", "exit_code"),
                            ("desktop_interaction_verdict", "verdict")):
            if field not in row or row[field] is None:
                continue
            issue = None
            try:
                fact = _fact(root, row, field)
                if unit == "verdict":
                    if (fact["unit"] != unit or "unsupported_desktop" in problems
                            or row[field] != "CONFIRMED_NATURAL"
                            or not _display(root, fact, row, manifest["bindings"][ids[i]])):
                        issue = "unverified_desktop"
                elif fact["unit"] != unit or not (type(row[field]) is bool if unit == "bool" else integer(row[field])):
                    issue = "wrong_unit_or_value"
                if field in ("elapsed_ns", "cpu_ns", "touched_pages"):
                    _fact(root, row, "content_ok")
                    _fact(root, row, "operation_outcome")
                    if field != "touched_pages":
                        _fact(root, row, "elapsed_scope")
                        if row["elapsed_scope"] not in ("single_call","whole_case_wall","batch_loop_with_settle"):
                            issue = "unverified_scope"
                    conflicts = {"unmeasured_content", "unproven_trigger", "unbound_drains"}
                    if field == "elapsed_ns":
                        conflicts.update(("wrong_unit", "poll_as_latency"))
                    if field == "touched_pages":
                        conflicts.update(("capacity_not_touched", "wrong_page_unit"))
                    if set(problems) & conflicts:
                        issue = "semantic_conflict"
                    if row.get("content_ok") is not True or row.get("operation_outcome") != "SUCCEEDED":
                        issue = "unverified_content_or_outcome"
                    if field == "touched_pages":
                        _fact(root, row, "bytes_checked_per_page")
                        _fact(root, row, "bytes_written_total")
                        if (not row[field] or not integer(row["bytes_written_total"])
                                or not integer(row["bytes_checked_per_page"]) or not 0 < row["bytes_checked_per_page"] <= 4096
                                or row["bytes_written_total"] != row[field] * row["bytes_checked_per_page"]):
                            issue = "unverified_touch"
                    elif (not row[field] or fact.get("clock") != ("monotonic" if field=="elapsed_ns" else "process_cpu")):
                        issue = "unknown_clock"
            except (ValueError, KeyError, TypeError, OSError, AttributeError, IndexError):
                issue = "unbound_field"
            metrics[field] = dict(unit=unit, reason=issue, value=row[field] if not issue else None,
                                  eligible=not issue and not blocked)
        decisions.append(dict(line=i+1, source=row.get("source"), operation_id=ids[i],
                              reasons=blocked, metrics=metrics, errors=problems, references=citations,
                              outcome=row.get("operation_outcome"), claimed_tier=row.get("evidence_tier"), path=path))
    return decisions
