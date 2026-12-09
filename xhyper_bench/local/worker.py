"""Apply process-local settings, check them, then measure the extension callback."""

import os
import time

from ..extensions import load_extension
from ..files import encoded, publish, read_json
from .protocol import receipt


def _prepare(module, slot, before):
    if hasattr(module, "prepare"):
        module.prepare(slot)
    after = module.probe(slot)
    facts = after["facts"]
    settings = {key: meta["value"] for role in slot["profiles"].values()
                for key, meta in role["settings"].items()}
    mismatch = [key for key, value in settings.items()
                if key not in facts or encoded(facts[key]) != encoded(value)]
    required = set(slot.get("capabilities", []))
    missing = sorted((required - set(after.get("capabilities", []))) | set(slot["missing_capabilities"]))
    identity_matches = (after["actual_target_id"] == slot["target_id"]
                        and after.get("artifact_sha256") == slot["artifact"]["sha256"])
    context = {
        "actual_target_id": after["actual_target_id"],
        "actual_artifact_sha256": after.get("artifact_sha256"),
        "checks": [{"key": key, "value": value} for key, value in sorted(facts.items())],
        "preflight": {"before": before, "after": after, "mismatch": mismatch, "missing": missing},
    }
    return identity_matches and not (mismatch or missing), context


def _calibrate(module, slot, checks):
    if not hasattr(module, "calibrate"):
        return
    smoke = module.calibrate(slot)
    if not isinstance(smoke, list):
        raise ValueError("calibrate must return a list of checks")
    keys = {check["key"] for check in checks}
    for check in smoke:
        if (not isinstance(check, dict) or not isinstance(check.get("key"), str)
                or not check["key"] or check["key"] in keys or "value" not in check
                or check.get("status") not in {"verified", "mismatch", "unknown"}):
            raise ValueError("invalid or duplicate calibration check")
        keys.add(check["key"])
    checks.extend(smoke)


def _measure(module, operation, context, directory, sender):
    start = {key: context[key] for key in ("actual_target_id", "actual_artifact_sha256", "checks")}
    start["start_ns"] = time.monotonic_ns()
    publish(directory / "started.json", encoded(start))
    os.write(sender, b"1")
    outcome = module.exercise(operation)
    finished_ns = time.monotonic_ns()
    if type(outcome.get("completed")) is not bool:
        raise ValueError("exercise must return a boolean completed")
    result = receipt("endpoint", True, outcome["completed"], 0)
    result.update(finished_ns=finished_ns, metrics=outcome["metrics"])
    if "reason_code" in outcome:
        result["reason_code"] = outcome["reason_code"]
    return result


def execute(directory, sender):
    request = read_json(directory / "request.json")
    operation = request["operation"]
    slot = operation["slot"]
    module, _ = load_extension(request["extension"], request["extension_sha256"])

    before = module.probe(slot)
    if before["actual_target_id"] != slot["target_id"]:
        result = receipt("prerequisite", False, False, None, reason_code="target_identity_mismatch",
                         actual_target_id=before["actual_target_id"])
    else:
        ready, context = _prepare(module, slot, before)
        if ready:
            _calibrate(module, slot, context["checks"])
            result = _measure(module, operation, context, directory, sender)
        else:
            result = receipt("prerequisite", False, False, None, reason_code="preflight_mismatch")
        result.update(context)
    publish(directory / "outcome.json", encoded(result))
