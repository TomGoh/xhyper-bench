"""Verify serialized desktop verdicts against a separate, pinned launch and capture record.

The producer owns pixel classification. Its output never replaces the original
PNG, per-action evidence, recovery receipt or the experiment's scoring policy.
"""
import re
from uuid import UUID

from ..files import digest, encoded
from ..workloads.coexistence import object_json
from . import desktop, frame_content

VERSIONS = ("1.0.0", "1.1.0")
LEGACY = {"YES": True, "NO": False, "UNVERIFIED": None}
KNOWN_RECOVERY = {"CLEAN", "LOCKED_BY_UI", "RESIDUAL_LEAK", "UNVERIFIED"}


def normalize(data, expected):
    """Check the original, including whitespace, before decoding a versioned value."""
    if digest(data) != expected:
        raise ValueError("verdict_digest")
    doc = object_json(data)
    if not isinstance(doc, dict) or doc.get("schema") != 2 or doc.get("interface_version") not in VERSIONS:
        raise ValueError("unknown_verdict_version")
    if "surface_bound" not in doc:
        raise ValueError("surface_missing")
    value = doc["surface_bound"]
    if doc["interface_version"] == VERSIONS[0]:
        if not isinstance(value, str) or value not in LEGACY:
            raise ValueError("legacy_surface_type")
        return dict(doc, interface_version=VERSIONS[1], surface_bound=LEGACY[value],
                    adapted_from=dict(interface_version=VERSIONS[0], sha256=expected, old_surface_bound=value),
                    is_synthetic_sample=doc.get("provenance") == "synthetic_sample",
                    natural_scoring_eligible=False)
    if value is not None and type(value) is not bool:
        raise ValueError("surface_type")
    return doc


def _capture(bundle, refs, read):
    """Check the Android command logs when used as supplementary assisted evidence."""
    pid = bundle["instance"]["crosvm_pid"]
    package = bundle["components"]["frontend_package"]

    def log(name):
        lines = [line.strip() for line in read(refs[name]).decode().splitlines()]
        boot = bundle["boot_id"]
        if (not any(line.split()[-1:] == [boot] for line in lines)
                or not any(re.match(r"^\S+\s+%d\s+.*\bcrosvm\w*$" % pid, line) for line in lines)):
            raise ValueError("foreign_capture_log")
        return lines

    for frame in bundle["frames"]:
        lines = log(frame["frame_id"] + ".log")
        matches = [i for i, s in enumerate(lines) if s.startswith(frame["sha256"] + " ")]
        if len(matches) != 1:
            raise ValueError("frame_log_digest")
        i = matches[0]
        if (float(lines[i+1].split()[0]) != frame["host_monotonic_s"]
                or not any(desktop.focused(s, package) for s in lines if s.startswith("mCurrentFocus="))):
            raise ValueError("frame_log_mismatch")
    for action in bundle["actions"]:
        lines = log(action["evidence"])
        matches = [i for i, s in enumerate(lines) if s == action["cmd"].strip()]
        if len(matches) != 1:
            raise ValueError("action_log_command")
        i = matches[0]
        if (action["input_source"] != "host_input_inject" or not action["cmd"].startswith("input ")
                or lines[i+1] != "action_rc=" + str(action["rc"])
                or action["focused_window_before"] not in lines[:i]
                or float(lines[i+2].split()[0]) != action["host_monotonic_end_s"]
                or float(lines[2].split()[0]) != action["host_monotonic_start_s"]):
            raise ValueError("action_log_mismatch")


def _pixels(bundle, judge, read):
    frames = bundle["frames"]
    details = judge["frames_detail"]
    if (len(frames) not in (5, 7) or len(details) != len(frames)
            or judge.get("frame_count_total") != len(frames)
            or judge.get("frame_count_valid_new") != len(frames)):
        raise ValueError("frame_count")
    seen = set()
    changes = []
    previous = None
    for index, (frame, detail) in enumerate(zip(frames, details)):
        if not frame.get("file") or not frame.get("sha256"):
            raise ValueError("frame_reference")
        data = read(frame)
        if frame["sha256"] in seen:
            raise ValueError("duplicate_pixels")
        seen.add(frame["sha256"])
        metrics = detail.get("pixel_metrics") or {}
        if (detail["frame_id"] != frame["frame_id"] or metrics.get("sha256") != frame["sha256"]
                or detail.get("semantic_state") != frame["semantic_state"]
                or detail.get("kind") in ("black", "android_overlay_on_black", "disconnected_page", "bars_only")
                or metrics.get("auto_classification") != "valid_content"
                or type(metrics.get("non_black_ratio")) not in (float, int)
                or not 0.005 <= metrics["non_black_ratio"] <= 1):
            raise ValueError("unverified_guest_content")
        if "adapted_from" not in judge and (
                detail.get("host_monotonic_s") != frame["host_monotonic_s"]
                or detail.get("sf_frame_number") != frame.get("sf_frame_number")):
            raise ValueError("foreign_frame_time_or_counter")
        if (detail.get("own_new") is not True or detail.get("unchanged") is not False
                or detail.get("clock_only") is not False):
            raise ValueError("stale_pixels")
        current = frame_content.body(data)
        if index:
            if any(obj.get("roi_content_changed", True) is not True for obj in (detail, frame)):
                raise ValueError("unverified_roi_change")
            transition = frame_content.transition(previous, current)
            action = bundle["actions"][index-1]
            if action["step"] == "visible_scroll":
                if transition["matched_rows"] < 3:
                    raise ValueError("unverified_vertical_scroll")
                swipe = re.search(r"\bswipe\s+-?\d+\s+(-?\d+)\s+-?\d+\s+(-?\d+)", action.get("cmd", ""))
                if swipe and (int(swipe[2])-int(swipe[1])) * transition["vertical_offset"] <= 0:
                    raise ValueError("scroll_direction")
            changes.append(dict(step=action["step"], **transition))
        previous = current
    return changes


def _identity(bundle, judge, row):
    if bundle.get("schema") != 2 or bundle.get("interface_version") not in VERSIONS:
        raise ValueError("unknown_bundle_version")
    if not isinstance(bundle.get("boot_id"), str) or str(UUID(bundle["boot_id"])) != bundle["boot_id"]:
        raise ValueError("boot_uuid")
    for key in ("operation_id", "boot_id", "round_id", "frontend_group", "provenance"):
        if not row[key] or judge.get(key) != row[key] or bundle.get(key) != row[key]:
            raise ValueError("foreign_" + key)
    for key in ("batch_id", "attempt_index", "instance"):
        if (not row[key] or encoded(bundle.get(key)) != encoded(row[key])
                or key in judge and encoded(judge[key]) != encoded(row[key])):
            raise ValueError("foreign_" + key)
    if bundle["display_binding"].get("reused_prior_instance_window") is not False:
        raise ValueError("window_reuse_unknown_or_stale")
    cid = row["instance"].get("cid")
    if row["frontend_group"] == "system_vmlauncher" and (type(cid) is not int or cid <= 0):
        raise ValueError("missing_cid")
    for key, component in (("kernel", "kernel_commit"), ("boot_sha256", "boot_sha256"),
                           ("kernel_sha256", "kernel_sha256")):
        if key in row and row[key] != bundle["components"].get(component):
            raise ValueError("foreign_" + key)
    for key in ("crosvm", "frontend_apk"):
        value = bundle["components"].get(key+"_sha256")
        if (not isinstance(value, str) or not re.fullmatch("[a-f0-9]{64}", value)
                or value != row["before"]["components"].get(key)):
            raise ValueError("foreign_" + key)


def inspect(root, row, binding, fact):
    """Return auditable sequence, pixel, recovery and scoring decisions, including on exclusions."""
    from .admission import blob

    def read(ref):
        return blob(root, ref)

    result = dict(verified=False, natural=False, recovery="UNVERIFIED",
                  verdict="INSUFFICIENT_EVIDENCE", reasons=[])
    reasons = result["reasons"]
    try:
        expected = binding["desktop"]
        # The independent manifest pins both documents. Never re-serialize for their hash.
        try:
            raw = read(expected["judge"])
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError("verdict_missing_or_changed") from exc
        try:
            original = read(expected["bundle"])
        except (KeyError, ValueError, OSError) as exc:
            raise ValueError("bundle_missing_or_changed") from exc
        if (fact["judge_sha256"] != digest(raw) or fact["bundle_sha256"] != digest(original)):
            raise ValueError("foreign_verdict_or_bundle")
        judge = normalize(raw, expected["judge"]["sha256"])
        if "adapted_from" in judge and object_json(raw)["interface_version"] == VERSIONS[1]:
            # A producer-side conversion is an audit artifact. Replay it from
            # the pinned legacy bytes before accepting even the mapped value.
            source = expected.get("legacy_verdict")
            if not isinstance(source, dict):
                raise ValueError("missing_legacy_original")
            adapted = normalize(read(source), source["sha256"])
            comparable = dict(judge, adapted_from={k:v for k,v in judge["adapted_from"].items() if k != "file"})
            if (adapted["adapted_from"]["interface_version"] != VERSIONS[0]
                    or encoded(adapted) != encoded(comparable)):
                raise ValueError("legacy_conversion_mismatch")
        bundle = object_json(original)
        result.update(normalized=judge, judge_sha256=digest(raw), bundle_sha256=digest(original))
        if judge.get("desktop_interaction_verdict") != fact["value"]:
            raise ValueError("verdict_mismatch")
        if judge["surface_bound"] is not True:
            reasons.append("surface_unknown" if judge["surface_bound"] is None else "surface_not_bound")
        if "adapted_from" in judge or bundle.get("interface_version") == VERSIONS[0]:
            reasons.append("legacy_audit_only")
        if "adapted_from" not in judge:
            if judge.get("source_bundle_sha256") != digest(original):
                raise ValueError("producer_bundle_digest")
            if judge.get("bundle_interface_version") != bundle.get("interface_version"):
                raise ValueError("producer_bundle_version")
            result["degradations"] = judge.get("evidence_degradations", [])
            if result["degradations"]:
                reasons.append("degraded_capture")
            for key in ("batch_id", "attempt_index", "instance"):
                if key not in judge:
                    raise ValueError("missing_" + key)
        _identity(bundle, judge, row)
        independent = bundle.get("independent") or {}
        kept = judge.get("kept_independent_verdicts") or {}
        recovery = kept.get("resource_recovery_verdict", "UNVERIFIED")
        captured = independent.get("resource_recovery_verdict", "UNVERIFIED")
        if captured in KNOWN_RECOVERY and captured != "CLEAN":
            recovery = captured
        result["recovery"] = recovery if recovery in KNOWN_RECOVERY else "UNVERIFIED"
        result["independent"] = {k: v for k, v in independent.items()
                                 if k in kept and encoded(kept[k]) == encoded(v) and v is not None}
        if (recovery != "CLEAN" or captured != "CLEAN" or kept.get("resource_recovery_clean") is not True
                or independent.get("resource_recovery_clean", True) is not True
                or any(type(kept.get(k)) is not int or kept[k] != 0 or independent.get(k) != 0
                       for k in ("crosvm_exit_code", "pin_net_after", "isolated_pages_after"))):
            reasons.append("resource_recovery_unconfirmed")
        if "resource_recovery_verdict" in independent and kept.get("resource_recovery_verdict") != captured:
            reasons.append("recovery_disagreement")
        if row["provenance"] != "device_measured":
            reasons.append("non_device_provenance")
        assisted = bool(bundle.get("assistance_records"))
        logs = expected.get("logs") or {}
        verdict, reason = desktop.sequence(bundle, captured=assisted and bool(logs))
        result.update(sequence=verdict, sequence_reason=reason)
        if verdict != "CONFIRMED_NATURAL":
            reasons.append(reason)
        if not verdict.startswith("CONFIRMED_"):
            result["verdict"] = verdict
            raise ValueError("sequence_not_confirmed")
        if any(f.get("kind") in ("black", "android_overlay_on_black", "bars_only", "disconnected_page")
               or (f.get("pixel_metrics") or {}).get("auto_classification") in
               ("black", "android_overlay_on_black", "bars_only", "disconnected_page")
               for f in judge.get("frames_detail", [])):
            raise ValueError("no_guest_content")
        for frame in bundle["frames"]:
            if not frame.get("file") or not frame.get("sha256"):
                raise ValueError("frame_reference")
            capture = expected.get("captures", {}).get(frame["frame_id"])
            if capture is not None and any(capture.get(k) != frame[k] for k in ("file", "sha256")):
                raise ValueError("frame_digest_or_path")
            try:
                read(frame)
            except ValueError as exc:
                raise ValueError("frame_digest_or_path") from exc
            except (OSError, KeyError) as exc:
                raise ValueError("frame_missing") from exc
        if logs:
            _capture(bundle, logs, read)
        if verdict != fact["value"]:
            raise ValueError("producer_disagreement")
        if type(judge.get("assistance_count")) is not int or judge["assistance_count"] != len(bundle["assistance_records"]):
            raise ValueError("assistance_mismatch")
        if (judge.get("correlation_verdict") != "OK" or judge.get("display_connection_verdict") != "CONNECTED"
                or judge.get("input_verdict") != "OK" or judge.get("frames_verdict") != "NEW_VALID"
                or judge.get("assisted") is not assisted or judge.get("surface_bound") is not True
                or set(judge["input_sources"]) != {a["input_source"] for a in bundle["actions"]}):
            raise ValueError("producer_not_confirmed")
        if "adapted_from" not in judge:
            topology = "direct_settings_4step" if len(bundle["actions"]) == 4 else "settings_apps_list_6step"
            if (judge.get("matched_topology") != topology or judge.get("scroll_verified") is not True
                    or judge.get("exact_launcher_verified") is not True
                    or judge.get("render_service_verified") is not True):
                raise ValueError("unverified_topology_or_scroll")
        result["transitions"] = _pixels(bundle, judge, read)
        result.update(verified=True, verdict=verdict)
        if (type(bundle.get("boot_load_seq")) is not int or bundle.get("boot_load_seq") != 1
                or bundle.get("same_boot_retry") is not False
                or bundle.get("parent_attempt_id") is not None or bundle.get("attempt_index") != 1):
            reasons.append("not_first_attempt")
        if (judge.get("natural_scoring_eligible") is not True or judge.get("is_synthetic_sample") is not False
                or judge.get("per_frame_sf_number_present") is not True
                or judge.get("guest_foreground_credential_present") is not True
                or expected.get("strict_exit") != 0 or type(expected["strict_exit"]) is not int):
            reasons.append("producer_not_natural")
        result["natural"] = not reasons
    except (KeyError, ValueError, TypeError, OSError, AttributeError, IndexError, OverflowError) as exc:
        issue = str(exc) if isinstance(exc, ValueError) else "incomplete_display_evidence"
        reasons.append(issue)
        if issue in ("black_body", "narrow_overlay", "unchanged_body", "no_guest_content", "stale_pixels"):
            result["verdict"] = "FAILED"
        elif (issue.startswith(("foreign_", "producer_bundle_")) or issue in
              ("window_reuse_unknown_or_stale", "verdict_mismatch", "frame_log_mismatch",
               "action_log_mismatch", "frame_log_digest", "frame_digest_or_path", "assistance_mismatch")):
            result["verdict"] = "CORRELATION_FAILED"
    return result
