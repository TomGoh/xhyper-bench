"""Fixtures for the engine integration test and manual, hardware-free CLI reproductions."""
from pathlib import Path
import shutil
from uuid import uuid4

from xhyper_bench.android import design
from xhyper_bench.files import digest, encoded, read_json

REPO = Path(__file__).resolve().parents[2]


def setup(root, binary):
    inv = read_json(REPO/"examples/android/inventory.example.json")
    exe = root/"endpoint"
    shutil.copyfile(Path(__file__).with_name("endpoint.py"), exe)
    exe.chmod(0o755)
    shutil.copyfile(binary, root/"node")
    (root/"node").chmod(0o755)
    (root/"evidence").write_bytes(b"illustration")
    sha = digest(binary.read_bytes())
    for artifact in inv["artifact_sets"].values():
        artifact["components"].update(host_probe=sha, guest_probe=sha, vm_config=digest(encoded(dict(vcpus=4, ram_mib=2048, page_policy="ordinary"))), system=digest(b"build"))
        artifact["sha256"] = digest(encoded(artifact["components"]))
    inv["android"] = {"illustration-only":dict(
        adb=str(exe), serial="private-fixture", serial_sha256=digest(b"test-unit"),
        guest_shell=[str(exe),"guest"], host_probe="/fixture/node", guest_probe="/fixture/node",
        launch_record=str(root/"launch.json"), launch_evidence=str(root/"evidence"))}
    (root/"inventory.json").write_bytes(encoded(inv))
    return inv


def select(root, slot, **faults):
    role, _, mode = design.roles(slot)
    a = slot["artifact"]
    launch = dict(guest=None, target_id=slot["target_id"], host_boot_id=str(uuid4()), components=a["components"],
                  kernel_commit=a["commits"]["kernel"], ram_gib=8, evidence_sha256=digest(b"illustration"))
    if mode != "absent":
        launch["guest"] = dict(pid=123, start_ticks=5678, vcpus=4, configuration=dict(vcpus=4, ram_mib=2048, page_policy="ordinary"), boot_id=str(uuid4()))
    (root/"launch.json").write_bytes(encoded(launch))
    (root/"phone.json").write_bytes(encoded(faults))
