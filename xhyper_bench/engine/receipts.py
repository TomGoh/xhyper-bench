"""Validate and normalize an adapter receipt before any measurements are committed."""
import json
import re

from ..measurements import validate_values


def validate(request, receipt):
    """Validate the entire batch before publishing any of its bytes."""
    if not isinstance(receipt, dict):
        raise ValueError("receipt must be an object")
    for key in ("plan_id", "attempt_id", "operation_id", "payload_sha256"):
        if key in receipt and receipt[key] != request[key]:
            raise ValueError("receipt does not identify the issued operation")
    raw = receipt["evidence"]
    _validate_raw(raw)
    data = _outcome(receipt)
    _validate_observations(data, raw)
    # Reject non-finite values and non-portable metadata.
    json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return data, raw


def _validate_raw(raw):
    if not isinstance(raw, dict):
        raise ValueError("invalid evidence mapping")
    for key, value in raw.items():
        if (not isinstance(key, str) or not key or "\\" in key or any(ord(ch) < 32 for ch in key)
                or key.split("/", 1)[0] == ".conflicts"
                or any(p in (".", "..", "") for p in key.split("/"))
                or not isinstance(value, bytes)):
            raise ValueError("invalid raw evidence name or bytes")
        if any("/".join(key.split("/")[:i]) in raw for i in range(1, len(key.split("/")))):
            raise ValueError("evidence file/directory collision")


def _outcome(receipt):
    # Copy only public protocol fields. Exceptions and connection configs stay local.
    keys = ("completed", "observation_end", "start_state", "target_state", "target_exit",
            "cleanup_state", "metrics", "checks")
    data = {k: receipt[k] for k in keys}
    if "reason_code" in receipt:
        if not isinstance(receipt["reason_code"], str):
            raise ValueError("invalid reason_code")
        data["reason_code"] = receipt["reason_code"]
    if "actual_target_id" in receipt:
        target = receipt["actual_target_id"]
        if target is not None and not (isinstance(target, str) and target):
            data.setdefault("identity_issues", []).append("invalid_actual_target_id")
            target = None
        data["actual_target_id"] = target
    if "actual_artifact_sha256" in receipt:
        sha = receipt["actual_artifact_sha256"]
        if sha is not None and not (isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)):
            data.setdefault("identity_issues", []).append("invalid_actual_artifact_sha256")
            sha = None
        data["actual_artifact_sha256"] = sha
    if (type(data["completed"]) is not bool
            or data["observation_end"] not in ("endpoint", "target_exit", "deadline", "prerequisite")
            or data["start_state"] not in ("confirmed", "not_started")
            or data["cleanup_state"] not in ("verified", "held_unknown", "not_needed")
            or data["target_state"] not in ("running", "exited", "absent", "unknown", "not_started")
            or data["target_exit"] is not None and type(data["target_exit"]) is not int):
        raise ValueError("invalid outcome")
    if (data["completed"] and (data["start_state"] != "confirmed" or
                               data["observation_end"] not in ("endpoint", "target_exit"))
            or data["target_exit"] is not None and data["target_state"] != "exited"
            or data["observation_end"] == "prerequisite" and data["start_state"] != "not_started"):
        raise ValueError("inconsistent outcome")
    return data


def _validate_observations(data, raw):
    for collection in ("metrics", "checks"):
        items = data[collection]
        if not isinstance(items, list):
            raise ValueError("expected observation list")
        seen = set()
        for row in items:
            if not isinstance(row, dict):
                raise ValueError("expected observation object")
            refs = row.get("evidence_refs", list(raw))
            if (not isinstance(refs, list) or len(set(refs)) != len(refs)
                    or any(r not in raw for r in refs)):
                raise ValueError("observation refers to missing evidence")
            if collection == "checks":
                if not isinstance(row["key"], str) or not row["key"] or "value" not in row:
                    raise ValueError("invalid check")
                key = (row["key"], row.get("role"), row.get("window"))
            else:
                key = _metric_key(row)
            if key in seen:
                raise ValueError("duplicate observation")
            seen.add(key)


def _metric_key(row):
    if (not isinstance(row["metric_id"], str) or not row["metric_id"]
            or type(row["metric_version"]) is not int or row["metric_version"] < 1
            or not isinstance(row["unit"], str) or not row["unit"]
            or row["coverage"] not in ("none", "partial", "complete")
            or not isinstance(row["reason_code"], str)):
        raise ValueError("invalid metric descriptor")
    validate_values(row["observation_kind"], row["value"], row["lower"], row["upper"], row["metric_id"])
    index = row.get("observation_index", 0)
    if type(index) is not int or index < 0:
        raise ValueError("invalid observation_index")
    return row["metric_id"], row["metric_version"], row.get("window"), index
