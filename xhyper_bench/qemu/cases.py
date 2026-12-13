"""把 Linux 工作量投影为可冻结的 Primary 实验。每格独立冷启动。"""
from copy import deepcopy
from pathlib import Path

from ..files import digest, encoded
from ..planning.validation import PlanError
from ..workloads import probes, tools
from .profiles import HOST, INTERFERENCE, VM, MATCH


def _duration(start, end, role="host"):
    return dict(metric_version=1, role=role, unit="ns", direction="lower", ratio_scale=True,
                start_event=start, end_event=end)


BUILTIN = {
    "host.boot": dict(timeout_s=30, metrics={
        "host.boot.exec_to_response_ns": _duration("exec_confirmed", "host_ready", "worker")}),
    "host.resources": dict(timeout_s=30, metrics={
        key: dict(metric_version=1, unit="count" if key.endswith("count") else "B", direction="neutral")
        for key in ("host.memory.total_bytes", "host.memory.available_bytes", "host.cpu.online_count")}),
    "host.vm.lifecycle": dict(timeout_s=600, parameters={
        "guest_mem_mib": dict(type="integer", minimum=128, maximum=1024, default=256),
        "touch_mib": dict(type="integer", minimum=0, maximum=128, default=64),
        "vcpus": dict(type="integer", values=[2], default=2),
        "shutdown_mode": dict(type="enum", values=["guest-poweroff-force"], default="guest-poweroff-force")
    }, metrics={
        "host.vm.create_to_ready_ns": _duration("create", "ready"),
        "host.vm.poweroff_to_exit_ns": _duration("poweroff", "vmm_exit"),
        "host.vm.turnaround_ns": _duration("poweroff", "next_ready")}),
}
PROVIDERS = {name: provider for provider in (tools, probes) for name in provider.CASES}
CASES = {**BUILTIN, **tools.CASES, **probes.CASES}


def descriptor(name):
    case = deepcopy(CASES[name])
    if name in PROVIDERS:
        case["provider_sha256"] = digest(Path(PROVIDERS[name].__file__).read_bytes())
    if name == "host.vm.lifecycle":
        scenarios = [VM]
    elif name in BUILTIN or name.startswith("host.vm."):
        scenarios = [HOST]
    else:
        scenarios = [HOST, INTERFERENCE]
    for metric in case["metrics"].values():
        metric.setdefault("role", "host")
        metric["allowed_observation_kinds"] = ["point"]
    return dict(case, adapter="qemu", scenarios=scenarios, roles=["worker", "host"],
                stage_timeouts=dict(boot_s=240, stop_s=5, collect_s=60, cleanup_s=30, queue_s=600))


def register(registry):
    for name in CASES:
        registry.cases[name, 1] = descriptor(name)
    for suite, cases in {
        "qemu.smoke": ["host.boot", "host.resources", "host.cpu.fixed"],
        "qemu.cpu": ["host.cpu.fixed", "host.cpu.integer", "host.cpu.float", "host.syscall",
                     "host.process", "host.pipe", "host.context-switch"],
        "qemu.memory": sorted(x for x in CASES if x.startswith("host.memory.")),
        "qemu.scheduling": sorted(x for x in CASES if x.startswith(("host.scheduler.", "host.ipc.", "host.timer."))),
        "qemu.vm-api": sorted(x for x in probes.CASES if x.startswith("host.vm.")),
    }.items():
        registry.suites[suite, 1] = [dict(case_id=name, case_version=1) for name in cases]


def command(slot):
    name, params = slot["case_id"], slot["parameters"]
    if name in PROVIDERS:
        return PROVIDERS[name].invocation(name, params)
    if name not in BUILTIN:
        raise ValueError("unknown QEMU workload")
    return None


def validate_plan(plan):
    """在规划阶段拒绝同时变更 Host 输入和干扰负载的对照。"""
    from .experiment import validate_design
    slots = plan["slots"]
    if any(plan["condition_policy"].get(k) != "must_match" for k in MATCH):
        raise PlanError("missing QEMU controls")
    controls = set()
    for slot in slots:
        components = slot["artifact"].get("components", {})
        required = {"image", "host_kernel", "host_config", "manager", "host_initrd", "launch", "qemu"}
        if plan["scenario"] != HOST:
            required.update(("guest_kernel", "guest_initrd", "crosvm", "control"))
        if slot["case_id"] == "host.cpu.integer":
            required.add("control")
        if PROVIDERS.get(slot["case_id"]) is probes:
            required.add("probe")
        if PROVIDERS.get(slot["case_id"]) is tools:
            required.add("tool_manifest")
        if (not required <= components.keys()
                or components.get("guest_kernel", components.get("host_kernel")) != components.get("host_kernel")):
            raise PlanError("expected QEMU bundle component digests")
        if digest(encoded(components)) != slot["artifact"]["sha256"]:
            raise PlanError("invalid QEMU bundle digest")
        controls.add(tuple(sorted((k, v) for k, v in components.items() if k != "image")))
        params = slot["parameters"]
        if any(params.get(k, 0) not in (0, 1) for k in ("cpu", "peer_cpu")):
            raise PlanError("QEMU profile requires CPU 0 or 1")
        if slot["case_id"] == "host.vm.lifecycle" and params["touch_mib"] >= params["guest_mem_mib"]:
            raise PlanError("touch_mib must be below guest_mem_mib")
        command(slot)
    if len(controls) != 1:
        raise PlanError("keep QEMU, Manager, Host kernel and initrd fixed")
    validate_design(plan)
