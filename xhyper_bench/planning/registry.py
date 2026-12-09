"""Named and versioned descriptors supplied by local extensions."""
from collections.abc import MutableMapping

from .validation import PlanError


class _Entries(MutableMapping):
    def __init__(self, kind):
        self.kind = kind
        self.entries = {}

    def __setitem__(self, key, value):
        if key in self.entries:
            raise PlanError(f"duplicate {self.kind} registration {key!r}")
        self.entries[key] = value

    def __getitem__(self, key):
        return self.entries[key]

    def __delitem__(self, key):
        del self.entries[key]

    def __iter__(self):
        return iter(self.entries)

    def __len__(self):
        return len(self.entries)


class Registry:
    """Local extensions register descriptors by key and adapters by name."""
    def __init__(self):
        for kind in ('scenarios', 'profiles', 'cases', 'suites', 'adapters', 'observers'):
            setattr(self, kind, _Entries(kind))
