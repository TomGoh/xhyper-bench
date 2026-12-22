"""Load with --plugin builtin:suite alone. Includes all pinned installed cases."""

from xhyper_bench import resident_tools
from xhyper_bench.suite import adapter

EXTENSION_NAME = "xhyper-bench-resident-suite"
EXTENSION_VERSION = "1.0.0"


def register(registry, *, state_root, inventory=None):
    resident_tools.register(registry, state_root=state_root, inventory=inventory)
    adapter.register(registry, inventory)
    from xhyper_bench.suite.catalog import catalog, compose

    for name in catalog():
        registry.suites["resident." + name, 1] = compose([name])["cases"]
