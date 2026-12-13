"""Primary 实验的公共条件。工作机和模拟 Host 的 CPU 属于不同层次。"""

from ..files import encoded, digest

MODES = ["absent", "idle", "cpu", "memory", "cycle"]
HOST = "qemu.host-only"
VM = "qemu.secondary-linux"
INTERFERENCE = "qemu.host-interference"
MATCH = ("worker.placement", "worker.qemu.accel", "worker.qemu.sha256", "worker.launch", "worker.environment",
         "worker.cpus", "worker.isolation", "worker.executor", "host.driver.xhyper", "host.kernel.release", "host.cpu.online_count",
         "host.kernel.identity", "host.initrd.sha256", "manager.sha256")


def placement(config):
    """冻结资源分配意图，排除运行目录和连接凭据。"""
    return digest(encoded(dict(runner=config.get("runner", "local"),
                               isolation=config.get("isolation", "exclusive"),
                               cpus=sorted(config["cpus"]) if "cpus" in config else "all")))


def register(registry, config):
    for role in ("host", "guest", "worker"):
        name = "qemu-virt.linux" if role == "host" else f"qemu.{role}"
        registry.profiles[name] = {"version": 1, "match": {"role": role, "os": "linux"}, "settings": {}}
    registry.profiles["qemu.worker"]["settings"]["worker.placement"] = dict(
        type="string", default=placement(config))
    for name in (HOST, VM, INTERFERENCE):
        policy = dict.fromkeys(MATCH, "must_match")
        policy["xhyper.image.sha256"] = "allowed_to_vary"
        scene = dict(roles=["worker", "host"] + ([] if name == HOST else ["guest"]),
                     independent_unit="block", condition_policy=policy)
        if name == INTERFERENCE:
            policy["guest.mode"] = "allowed_to_vary"
            scene["variant_conditions"] = {"guest.mode": {"type": "enum", "values": MODES}}
        else:
            policy["guest.mode"] = "must_match"
        registry.scenarios[name] = scene
