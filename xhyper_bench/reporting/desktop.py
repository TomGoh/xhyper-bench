"""Validate complete Android desktop transitions independently of memory and shutdown."""
from math import isfinite
import re

PACKAGES = {"standalone_ohviewer": {"lab.kylin.ohviewer", "lab.kylin.ohviewer.trial"},
            "system_vmlauncher": {"com.android.virtualization.vmlauncher"}}
STEPS = ("unlock", "enter_settings", "visible_scroll", "return_desktop")
CONTENT = ("lock", "desktop_home", "settings_title", "settings_scrolled", "desktop_after_back")
SYSTEM_STEPS = (*STEPS[:2], "apps", "app_list", *STEPS[2:])
SYSTEM_CONTENT = (*CONTENT[:3], "app_submenu", "app_list", *CONTENT[3:])
SOURCES = {"human_touch", "host_input_inject", "guest_uinput_inject"}


def focused(window, package):
    """Accept the exact package or the component field from Android's mCurrentFocus."""
    if not isinstance(window, str) or not package:
        return False
    match = re.fullmatch(r"mCurrentFocus=Window\{\S+ u\d+ ([^ }]+)\}.*", window.strip())
    value = match[1] if match else window.strip()
    return value == package or re.fullmatch(re.escape(package) + r"/[.\w$]+", value) is not None


def _number(value):
    return type(value) in (int, float) and isfinite(value) and value >= 0


def _counter(value):
    return type(value) is int and value >= 0


def sequence(bundle, *, captured=False):
    """Return a structural verdict. Only independently corroborated assisted logs may fill gaps.

    A screenshot transition alone never stands in for per-frame counters or Guest
    foreground evidence on a natural run. Captured logs are a separate, audit-only path.
    """
    missing, wrong = "INSUFFICIENT_EVIDENCE", "CORRELATION_FAILED"
    instance = bundle.get("instance") or {}
    ident = instance.get("vm_instance_id")
    display = bundle.get("display_binding") or {}
    frames = bundle.get("frames") or []
    actions = bundle.get("actions") or []
    group = bundle.get("frontend_group")
    package = (bundle.get("components") or {}).get("frontend_package")
    if not ident or not bundle.get("boot_id") or not bundle.get("operation_id"):
        return missing, "missing_identity"
    if instance.get("vm_fd_verified") is not True or not all(
            _counter(instance.get(k)) and instance[k] > 0 for k in ("crosvm_pid", "crosvm_starttime_ticks")):
        return missing, "unverified_instance"
    if display.get("reused_prior_instance_window") or bundle.get("mixed_instance_logs"):
        return wrong, "stale_window"
    for event in [*actions, *frames]:
        for key, value in (("boot_id", bundle["boot_id"]), ("instance_id", ident),
                           ("operation_id", bundle["operation_id"]), ("round_id", bundle.get("round_id")),
                           ("crosvm_pid", instance["crosvm_pid"]), ("cid", instance.get("cid")),
                           ("crosvm_starttime_ticks", instance["crosvm_starttime_ticks"])):
            if key in event and event[key] != value:
                return wrong, "foreign_" + key
    if any(f.get("instance_id") != ident for f in frames):
        return wrong, "foreign_frame"
    if display.get("disconnected_text_seen") or any(
            f.get("classification") in ("black", "disconnected_page", "waiting", "bars_only", "system_overlay")
            for f in frames):
        return "FAILED", "no_guest_content"
    if (bundle.get("log_truncated") or display.get("disconnected_text_seen") is not False
            or not all(display.get(k) is True for k in
                       ("display_service_registered", "viewer_or_surface_attached", "surface_bound_to_instance"))):
        return missing, "display_binding"
    if package not in PACKAGES.get(group, set()) or not focused(display.get("focused_window"), package):
        return wrong, "frontend_focus"
    launch = display.get("window_launch_state")
    if launch == "RECONNECTED_SAME_INSTANCE" and group == "system_vmlauncher":
        start, end = (display.get("surfaceflinger_frame_"+k) for k in ("start","end"))
        if not (_counter(start) and _counter(end)):
            return missing, "reconnect_no_counters"
        if end <= start:
            return wrong, "reconnect_no_progress"
        if (display.get("reused_prior_instance_window") is not False or not frames
                or not all(_counter(f.get("sf_frame_number")) and start < f["sf_frame_number"] <= end for f in frames)):
            return wrong, "reconnect_stale_frames"
    elif launch != "COLD":
        return wrong, "window_generation"
    processes = (bundle.get("guest_processes") or {}).get("exact_names")
    if not isinstance(processes, list) or "com.ohos.launcher" not in processes:
        return missing, "guest_launcher"
    if not isinstance(bundle.get("assistance_records"), list):
        return missing, "assistance_unknown"
    assisted = bool(bundle["assistance_records"])
    steps = tuple(a.get("step") for a in actions)
    if steps == STEPS:
        states = CONTENT
    elif group == "system_vmlauncher" and steps == SYSTEM_STEPS:
        states = SYSTEM_CONTENT
    else:
        return missing, "action_sequence"
    if len(frames) != len(states):
        return missing, "frame_count"
    if any(not f.get("frame_id") for f in frames) or len({f["frame_id"] for f in frames}) != len(states):
        return wrong, "duplicate_frame"
    if tuple(f.get("semantic_state") for f in frames) != states:
        return "NEEDS_MANUAL_REVIEW", "frame_content"
    if any(f.get("new") is not True or f.get("unchanged_from_previous") for f in frames):
        return "FAILED", "stale_frame"
    sources = {a.get("input_source") for a in actions}
    if not sources <= SOURCES:
        return missing, "unknown_input"
    if len(sources) != 1:
        return "MIXED_INPUT", "mixed_input"
    allow_logs = captured and assisted and group == "system_vmlauncher" and steps == SYSTEM_STEPS
    if allow_logs and not all(_counter(f.get("sf_frame_number")) for f in frames):
        start, end = (display.get("surfaceflinger_frame_"+k) for k in ("start", "end"))
        if not (_counter(start) and _counter(end) and end > start):
            return missing, "missing_window_progress"
    for i, action in enumerate(actions):
        before, after = frames[i:i+2]
        if action.get("input_source") != "human_touch" and type(action.get("rc")) is not int:
            return missing, "input_rc_missing"
        if action.get("rc") not in (0, None):
            return "FAILED", "input_failed"
        if (action.get("before_frame") != before["frame_id"] or action.get("after_frame") != after["frame_id"]
                or not focused(action.get("focused_window_before"), package)):
            return wrong, "action_binding"
        stamps = [before.get("host_monotonic_s"), action.get("host_monotonic_start_s"),
                  action.get("host_monotonic_end_s"), after.get("host_monotonic_s")]
        if not all(map(_number, stamps)):
            return missing, "missing_monotonic_time"
        if stamps != sorted(stamps) or stamps[0] >= stamps[3]:
            return wrong, "action_time_order"
        if not allow_logs or "sf_frame_number" in before or "sf_frame_number" in after:
            if not all(_counter(f.get("sf_frame_number")) for f in (before, after)):
                return missing, "missing_frame_counter"
            if before["sf_frame_number"] >= after["sf_frame_number"]:
                return wrong, "frame_not_advanced"
        if before.get("sha256") and before["sha256"] == after.get("sha256"):
            return "FAILED", "same_pixels"
        if not allow_logs or "roi_content_changed" in after:
            if after.get("roi_content_changed") is not True:
                return "FAILED", "no_roi_change"
        app = "launcher" if action["step"] in ("unlock", "return_desktop") else "settings"
        if not allow_logs or "foreground_ability_after" in action:
            if not (action.get("foreground_ability_after") or "").lower().startswith("com.ohos."+app+"."):
                return "NEEDS_MANUAL_REVIEW", "guest_foreground"
        if action["step"] == "visible_scroll" and action.get("cmd"):
            if not re.search(r"\b(swipe|scroll)\b", action["cmd"]):
                return missing, "not_a_scroll"
    if sources == {"guest_uinput_inject"}:
        return "CONFIRMED_GUEST_INJECT_ONLY", "guest_injection"
    return ("CONFIRMED_ASSISTED", "assisted") if assisted else ("CONFIRMED_NATURAL", "complete_sequence")


def check(bundle):
    """Sequence validation alone never grants a device score."""
    try:
        return sequence(bundle)[0]
    except (KeyError, TypeError, AttributeError, OverflowError, ValueError):
        return "INSUFFICIENT_EVIDENCE"
