"""用一个确定的字节串演示本地五阶段适配器的完整扩展接口。

两个变体共用逻辑目标、Profile 和产物，正式指标是 PAYLOAD 的字节数。
Profile 同时演示硬约束（required）与软约束（best_effort），并提供 prepare 与 restore
闭环，确保测试结束后环境变量与状态文件被还原。
"""
import hashlib
import os

from xhyper_bench.local import LocalAdapter

EXTENSION_NAME = "xhyper-bench-local-fixture"
EXTENSION_VERSION = "1.0.0"

PAYLOAD = b"xhyper-bench fixture\n"


def register(registry, *, state_root):
    """在调用方注册表中登记执行本地 A/A 示例所需的五类条目。"""
    registry.adapters["local"] = LocalAdapter(state_root, __file__)
    registry.scenarios["fixture"] = {
        "roles": ["host"],
        "independent_unit": "block",
        "condition_policy": {
            "host.mode": "must_match",
            "host.machine": "must_match",
            "host.io_smoke": "must_match",
        },
    }
    registry.profiles["fixture-linux"] = {
        "version": 1,
        "match": {"role": "host", "platform_family": "fixture", "os": "linux"},
        "settings": {
            "host.mode": {
                "type": "enum",
                "values": ["check"],
                "default": "check",
                "enforcement": "required",
            },
            "host.tuning": {
                "type": "enum",
                "values": ["optimal", "fallback"],
                "default": "optimal",
                "enforcement": "best_effort",
            },
        },
    }
    registry.cases["fixture.read", 1] = {
        "roles": ["host"],
        "scenarios": ["fixture"],
        "adapter": "local",
        "timeout_s": 10,
        "parameters": {
            "repeat": {"type": "integer", "minimum": 1, "default": 1},
        },
        "metrics": {
            "payload.bytes": {
                "unit": "B",
                "metric_version": 1,
                "direction": "neutral",
                "ratio_scale": True,
            },
        },
    }
    registry.suites["smoke", 1] = [{"case_id": "fixture.read", "case_version": 1}]


def probe(slot):
    """回读逻辑目标身份、示例产物摘要及当前进程的环境事实。"""
    mode = os.getenv("XHYPER_FIXTURE_MODE")
    tuning = os.getenv("XHYPER_FIXTURE_TUNING", "optimal")
    return {
        "actual_target_id": "local-fixture",
        "artifact_sha256": hashlib.sha256(PAYLOAD).hexdigest(),
        "facts": {
            "host.mode": mode if mode == "check" else None,
            "host.tuning": tuning if tuning in ("optimal", "fallback") else None,
            "host.machine": os.uname().nodename,
        },
        "capabilities": [],
    }


def prepare(slot):
    """进程环境由本地适配器自动还原。示例只登记该设置的归属。"""
    settings = slot["profiles"]["host"]["settings"]
    mode = settings["host.mode"]["value"]
    os.environ["XHYPER_FIXTURE_MODE"] = mode
    return {"host.mode": {"owner": "environment"}}


def restore(slot, applied):
    """环境由适配器核验。遇到其他设置时要求对应插件提供专门的恢复器。"""
    verified = applied == {"host.mode": {"owner": "environment"}}
    return {"cleanup_state": "verified" if verified else "held_unknown", "checks": []}


def calibrate(slot):
    """在工作目录写入 smoke.bin 并读回，检查读写条件并清理临时文件。"""
    from pathlib import Path
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        probe_file = Path(tmp) / "smoke.bin"
        probe_file.write_bytes(b"probe")
        value = probe_file.read_bytes() == b"probe"
    return [{"key": "host.io_smoke", "value": value, "status": "verified" if value else "mismatch"}]


def exercise(operation):
    """记录内置字节串的长度（按参数 repeat 乘以次数）并写到标准输出。"""
    repeat = operation["slot"].get("parameters", {}).get("repeat", 1)
    size = len(PAYLOAD) * repeat
    print(f"received {size} bytes", flush=True)
    return {
        "completed": True,
        "metrics": [{
            "metric_id": "payload.bytes",
            "metric_version": 1,
            "unit": "B",
            "value": size,
            "lower": None,
            "upper": None,
            "observation_kind": "point",
            "coverage": "complete",
            "reason_code": "read_complete",
        }],
    }
