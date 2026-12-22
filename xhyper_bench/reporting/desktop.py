"""Verify frontend, instance, action and frame evidence separately from VM outcomes."""
from math import isfinite

PACKAGES = {"standalone_ohviewer": {"lab.kylin.ohviewer", "lab.kylin.ohviewer.trial"},
            "system_vmlauncher": {"com.android.virtualization.vmlauncher"}}
STEPS = ("unlock", "enter_settings", "visible_scroll", "return_desktop")
CONTENT = ("lock", "desktop_home", "settings_title", "settings_scrolled", "desktop_after_back")


def check(bundle):
    """Assess an action sequence, never the existence of launcher text or a marker."""
    instance = bundle.get("instance") or {}
    ident = instance.get("vm_instance_id")
    display = bundle.get("display_binding") or {}
    frames = bundle.get("frames") or []
    actions = bundle.get("actions") or []
    package = (bundle.get("components") or {}).get("frontend_package")
    if (display.get("reused_prior_instance_window") or bundle.get("mixed_instance_logs")
            or any(f.get("instance_id") != ident for f in frames)
            or any(k in event and event[k] != expected for event in [*actions, *frames]
                   for k, expected in (("boot_id",bundle.get("boot_id")), ("instance_id",ident),
                                       ("crosvm_pid",instance.get("crosvm_pid"))))):
        return "CORRELATION_FAILED"
    if display.get("disconnected_text_seen") or any(
            f.get("classification") in ("black", "disconnected_page") for f in frames):
        return "FAILED"
    if (not ident or instance.get("vm_fd_verified") is not True or bundle.get("log_truncated")
            or not all(display.get(k) is True for k in
                       ("display_service_registered", "viewer_or_surface_attached", "surface_bound_to_instance"))):
        return "INSUFFICIENT_EVIDENCE"
    if (not all(type(instance.get(k)) is int and instance[k]>0 for k in ("crosvm_pid","crosvm_starttime_ticks"))
            or not bundle.get("boot_id") or not bundle.get("operation_id")):
        return "INSUFFICIENT_EVIDENCE"
    if display.get("disconnected_text_seen") is not False:
        return "INSUFFICIENT_EVIDENCE"
    if (display.get("focused_window") or "").split("/")[0] != package:
        return "CORRELATION_FAILED"
    if package not in PACKAGES.get(bundle.get("frontend_group"), set()):
        return "CORRELATION_FAILED"
    if "com.ohos.launcher" not in (bundle.get("guest_processes") or {}).get("exact_names", []):
        return "INSUFFICIENT_EVIDENCE"
    if bundle.get("frontend_group") == "standalone_ohviewer" and display.get("window_launch_state") != "COLD":
        return "CORRELATION_FAILED"
    if not isinstance(bundle.get("assistance_records"), list):
        return "INSUFFICIENT_EVIDENCE"
    assisted = bool(bundle["assistance_records"])
    if len(actions) != 4 or len(frames) != 5:
        return "INSUFFICIENT_EVIDENCE"
    if any(a.get("sha256") and a.get("sha256") == b.get("sha256") for a,b in zip(frames, frames[1:])):
        return "FAILED"
    if any(f.get("new") is not True or f.get("unchanged_from_previous") for f in frames):
        return "FAILED"
    if any(not f.get("frame_id") for f in frames) or len({f["frame_id"] for f in frames}) != 5:
        return "CORRELATION_FAILED"
    if tuple(f.get("semantic_state") for f in frames) != CONTENT:
        return "NEEDS_MANUAL_REVIEW"
    guest_only = False
    for i, action in enumerate(actions):
        before, after = frames[i:i+2]
        source = action.get("input_source")
        if source not in ("human_touch", "host_input_inject", "guest_uinput_inject"):
            return "INSUFFICIENT_EVIDENCE"
        guest_only |= source == "guest_uinput_inject"
        if source != "human_touch" and type(action.get("rc")) is not int:
            return "INSUFFICIENT_EVIDENCE"
        if action.get("rc") not in (0, None) or after.get("roi_content_changed") is not True:
            return "FAILED"
        if (action.get("step") != STEPS[i] or action.get("before_frame") != before["frame_id"]
                or action.get("after_frame") != after["frame_id"]
                or (action.get("focused_window_before") or "").split("/")[0] != package):
            return "CORRELATION_FAILED"
        stamps = [before.get("host_monotonic_s"), action.get("host_monotonic_start_s"),
                  action.get("host_monotonic_end_s"), after.get("host_monotonic_s")]
        if not all(type(t) in (float, int) and isfinite(t) and t >= 0 for t in stamps):
            return "INSUFFICIENT_EVIDENCE"
        if (stamps != sorted(stamps) or stamps[0] >= stamps[-1]
                or not all(type(f.get("sf_frame_number")) is int for f in (before, after))
                or before["sf_frame_number"] >= after["sf_frame_number"]):
            return "CORRELATION_FAILED"
        app = "launcher" if i in (0, 3) else "settings"
        if not (action.get("foreground_ability_after") or "").lower().startswith("com.ohos."+app+"."):
            return "NEEDS_MANUAL_REVIEW"
    if guest_only:
        return "CONFIRMED_GUEST_INJECT_ONLY"
    return "CONFIRMED_ASSISTED" if assisted else "CONFIRMED_NATURAL"
