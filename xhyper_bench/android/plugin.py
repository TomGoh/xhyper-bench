"""内建 Android 实机入口。规划过程中不解析私有启动记录，不访问设备。"""
from xhyper_bench.android import design
from xhyper_bench.android.adapter import AndroidAdapter

EXTENSION_NAME = "xhyper-bench-android"
EXTENSION_VERSION = "1.0.0"


def register(registry, *, state_root, inventory=None):
    design.register(registry)
    registry.adapters["android"] = AndroidAdapter((inventory or {}).get("android", {}))
