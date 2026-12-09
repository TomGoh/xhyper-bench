"""用一个确定的字节串演示本地适配器的完整扩展接口。

两个变体共用逻辑目标、Profile 和产物，正式指标是 PAYLOAD 的字节数。
独立的校准钩子在工作目录中写回文件，可用于验证测量前的条件记录。
"""
import hashlib
import os

from xhyper_bench.local import LocalAdapter

PAYLOAD = b"xhyper-bench fixture\n"


def register(registry, *, state_root):
    """在调用方注册表中登记执行本地 A/A 示例所需的五类条目。

    Args:
        registry: 插件加载器传入的注册表，接收适配器、场景、Profile、用例和套件。
        state_root: 控制端状态目录，传给 LocalAdapter 保存接收端操作状态。

    Raises:
        PlanError: 注册表对应类别已含同名条目。
    """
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
    """回读逻辑目标身份、示例产物摘要及当前进程的环境事实。

    Args:
        slot: 本次检查对应的计划格。此示例服务同一逻辑目标，无须根据格内容切换目标。

    Returns:
        包含 actual_target_id、按 PAYLOAD 字节计算的 artifact_sha256、模式与主机名 facts，以及空能力列表的字典。
    """
    return {"actual_target_id": "local-fixture", "artifact_sha256": hashlib.sha256(PAYLOAD).hexdigest(),
            "facts": {"host.mode": os.getenv("XHYPER_FIXTURE_MODE"), "host.machine": os.uname().nodename},
            "capabilities": []}


def prepare(slot):
    """把 host.mode 的有效设置应用到当前工作进程的环境中，供随后 probe 回读。

    Args:
        slot: 已绑定 Profile 的计划格，host 角色的 settings 中必须包含 host.mode 的 value。

    Raises:
        KeyError: 计划格缺少该角色或设置。
    """
    mode = slot["profiles"]["host"]["settings"]["host.mode"]["value"]
    os.environ["XHYPER_FIXTURE_MODE"] = mode


def calibrate(slot):
    """在工作进程的当前目录写入 smoke.bin 并读回，以检查本次运行的读写条件。

    Args:
        slot: 当前计划格。该检查固定使用当前工作目录，各格使用相同的操作。

    Returns:
        含 host.io_smoke 的单项检查列表。value 为读回比较结果，status 标明 verified 或 mismatch。

    Raises:
        OSError: 无法写入或读回检查文件。
    """
    # Positive probe of this receiver's private working directory.
    from pathlib import Path
    probe_file = Path("smoke.bin")
    probe_file.write_bytes(b"probe")
    value = probe_file.read_bytes() == b"probe"
    return [{"key": "host.io_smoke", "value": value, "status": "verified" if value else "mismatch"}]


def exercise(operation):
    """记录内置字节串的长度并将同一数值写到标准输出，供 A/A 对照。

    Args:
        operation: 含 slot 等执行上下文的操作请求。此用例的负载固定，因此各变体报告相同的值。

    Returns:
        已完成的操作结果与一个 payload.bytes 点观测。单位为 B，有效载荷含末尾换行，共 21 字节。
    """
    size = len(PAYLOAD)
    print(f"received {size} bytes", flush=True)
    return {"completed": True, "metrics": [
        {"metric_id": "payload.bytes", "metric_version": 1, "unit": "B", "value": size,
         "lower": None, "upper": None, "observation_kind": "point", "coverage": "complete",
         "reason_code": "read_complete"}
    ]}
