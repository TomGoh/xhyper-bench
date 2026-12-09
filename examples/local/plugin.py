"""Mechanism fixture: two labels for the same known bytes, on a logical local receiver."""
import hashlib
import os

from xhyper_bench.local import LocalAdapter

PAYLOAD = b"xhyper-bench fixture\n"


def register(registry, *, state_root):
    registry.adapters["local"] = LocalAdapter(state_root, __file__)
    registry.scenarios["fixture"] = {
        "roles": ["host"],
        "condition_policy": {"host.mode": "must_match", "host.machine": "must_match",
                             "host.io_smoke": "must_match"},
    }
    registry.profiles["fixture-linux"] = {
        "version": 1, "match": {"role": "host", "platform_family": "fixture", "os": "linux"},
        "settings": {"host.mode": {"type": "enum", "values": ["check"], "default": "check"}},
    }
    registry.cases["fixture.read", 1] = {
        "roles": ["host"], "scenarios": ["fixture"], "adapter": "local", "timeout_s": 10,
        "metrics": {"payload.bytes": {"unit": "B", "metric_version": 1, "direction": "neutral"}},
    }
    registry.suites["smoke", 1] = [{"case_id": "fixture.read", "case_version": 1}]


def probe(slot):
    return {"actual_target_id": "local-fixture", "artifact_sha256": hashlib.sha256(PAYLOAD).hexdigest(),
            "facts": {"host.mode": os.getenv("XHYPER_FIXTURE_MODE"), "host.machine": os.uname().nodename},
            "capabilities": []}


def prepare(slot):
    mode = slot["profiles"]["host"]["settings"]["host.mode"]["value"]
    os.environ["XHYPER_FIXTURE_MODE"] = mode


def calibrate(slot):
    # Positive probe of this receiver's private working directory.
    from pathlib import Path
    probe_file = Path("smoke.bin")
    probe_file.write_bytes(b"probe")
    value = probe_file.read_bytes() == b"probe"
    return [{"key": "host.io_smoke", "value": value, "status": "verified" if value else "mismatch"}]


def exercise(operation):
    size = len(PAYLOAD)
    print(f"received {size} bytes", flush=True)
    return {"completed": True, "metrics": [
        {"metric_id": "payload.bytes", "metric_version": 1, "unit": "B", "value": size,
         "lower": None, "upper": None, "observation_kind": "point", "coverage": "complete",
         "reason_code": "read_complete"}
    ]}
