"""注册 Primary VM 实验，默认在当前 Linux 计算机上运行。"""
from xhyper_bench.qemu import cases, profiles
from xhyper_bench.qemu.adapter import QemuAdapter

EXTENSION_NAME = "xhyper-bench-qemu"
EXTENSION_VERSION = "2.0.0"


def register(registry, *, state_root, inventory=None):
    profiles.register(registry, (inventory or {}).get("qemu", {}))
    cases.register(registry)
    registry.adapters["qemu"] = QemuAdapter(state_root, inventory)
