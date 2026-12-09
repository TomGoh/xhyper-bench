"""Submit an operation once and recover its durable receipt by operation ID."""

import subprocess
from pathlib import Path
from uuid import UUID

from ..extensions import load_extension
from ..files import digest, encoded, publish, read_json
from .protocol import child_command, child_environment


class LocalAdapter:
    """Run trusted probe, prepare, calibration and exercise hooks from one extension file."""
    def __init__(self, state_root, extension_path, *, prepare_timeout_s=60):
        if type(prepare_timeout_s) is not int or prepare_timeout_s <= 0:
            raise ValueError("prepare_timeout_s must be a positive integer")
        self.prepare_timeout_s = prepare_timeout_s
        self.root = Path(state_root).resolve() / "receivers"
        self.extension = Path(extension_path).resolve()
        self.sha = digest(self.extension.read_bytes())

    def probe(self, slot):
        module, _ = load_extension(self.extension, self.sha)
        return module.probe(slot)

    def _directory(self, operation):
        key = str(UUID(operation["operation_id"]))
        return self.root / key

    def inspect(self, operation):
        directory = self._directory(operation)
        if not (directory / "receipt.json").is_file():
            return None
        request = read_json(directory / "request.json")
        if request["operation"] != operation or request["extension_sha256"] != self.sha:
            raise ValueError("local receipt belongs to a different operation or extension")
        receipt = read_json(directory / "receipt.json")
        receipt["evidence"] = {name: (directory / name).read_bytes()
                               for name in ("stdout", "stderr", "receipt.json")}
        return receipt

    def apply(self, operation):
        directory = self._directory(operation)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        request = {"operation": operation, "extension": str(self.extension),
                   "extension_sha256": self.sha, "prepare_timeout_s": self.prepare_timeout_s}
        publish(directory / "request.json", encoded(request))
        receipt = self.inspect(operation)
        if receipt is None:
            # Multiple callers may contact this receiver; the supervisor claims
            # execution once before the first extension hook is invoked.
            with subprocess.Popen(child_command("supervise", directory), env=child_environment(),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, start_new_session=True) as supervisor:
                supervisor.wait()
            receipt = self.inspect(operation)
        if receipt is None:
            raise RuntimeError("local operation has no confirmed receipt")
        return receipt
