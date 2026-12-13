"""由已验证的 direct Host 成品生成本地清单，运行前重新核对实际输入。"""
import argparse
import hashlib
import mmap
import os
from pathlib import Path
import platform
import shutil

from .. import isolation
from ..files import digest, encoded, publish, read_json
from ..planning.inventory import resolve_artifact
from .images import initrd_identity, kernel_identity
from .launch import PROGRAM, launch_identity, normalize


def sha256(path):
    hasher = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(part)
    return hasher.hexdigest()


def machine_id(config=None):
    """以本机独立身份作比较单元。避免向结果包写入机器标识原文。"""
    path = Path("/etc/machine-id")
    value = path.read_text().strip() if path.is_file() else ""
    if not value or value == "uninitialized":
        value = platform.node()
    if not value:
        raise ValueError("missing machine identity")
    name = "worker-" + digest(value.encode())[:24]
    if config and config.get("isolation") == "partitioned":
        name += "-partition-" + digest(encoded(sorted(config["cpus"])))[:12]
    return name


def bundle_identity(bundle, executable):
    """信任构建端打包回执的提交来源，重新验证成品及两个嵌入段的字节。"""
    packed = bundle / "xhyper.img"
    lock = read_json(bundle / "PACK-LOCK.json")
    image = sha256(packed)
    if lock["profile"] != "qemu" or image != lock["xhyper_image_sha256"]:
        raise ValueError("packed image mismatch")
    argv = normalize((bundle / "qemu.argv0").read_bytes())
    components = {"image": image,
                  "launch": launch_identity(argv), "qemu": sha256(executable)}
    with packed.open("rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as data:
        for name, filename, field in (("manager", "rootvm.gpkg", "rootvm_sha256"),
                                      ("host_kernel", "Image", "host_image_sha256")):
            payload = (bundle / filename).read_bytes()
            if not payload or digest(payload) != lock[field] or data.find(payload) < 0:
                raise ValueError(f"invalid embedded {name}")
            components[name] = digest(payload)
            if name == "host_kernel":
                release, components["host_config"] = kernel_identity(payload, lock["host_commit"])
    config = bundle / "host.config"
    if config.exists() and sha256(config) != components["host_config"]:
        raise ValueError("external kernel config differs from Image")
    receipt = bundle / "host-build-identity.json"
    if receipt.exists() or "host_build_identity_sha256" in lock:
        build = read_json(receipt)
        if (("host_build_identity_sha256" in lock and sha256(receipt) != lock["host_build_identity_sha256"])
                or build["head"] != lock["host_commit"] or build["source"]["head"] != build["head"]
                or build["source"]["tree"] != build["tree"] or lock.get("host_source_tree", build["tree"]) != build["tree"]
                or build["source"]["dirty"] is not False or build["rc"] != 0 or build["profile"] != "production"
                or build["artifacts"]["arch/arm64/boot/Image"]["sha256"] != components["host_kernel"]
                or build["artifacts"][".config"]["sha256"] != components["host_config"]):
            raise ValueError("Klinux build provenance mismatch")
    components.update(initrd_identity((bundle / "host-initrd.img").read_bytes(), components["host_kernel"]))
    commits = {"xhyper": lock["hyp_commit"], "host": lock["host_commit"]}
    if (bundle / "manager-result.json").exists():
        manager = read_json(bundle / "manager-result.json")
        if manager["files"]["rootvm.gpkg"] != components["manager"]:
            raise ValueError("Manager provenance mismatch")
        commits.update(manager=manager["manager_commit"], abi=manager["abi_commit"])
    identity = dict(sha256=digest(encoded(components)), components=components, commits=commits)
    resolve_artifact("bundle", identity)
    return identity, argv, release


def inventory(bundles, executable, *, cpus=None, mode="exclusive"):
    """仅保存本机路径到 inventory。冻结计划只携带工作机和产物身份。"""
    binary = Path(executable).resolve(strict=True)
    allocation = isolation.reservation(sorted(os.sched_getaffinity(0)) if cpus is None else cpus, mode)
    config = dict(runner="local", executable=str(binary), cpus=allocation["cpus"], isolation=mode)
    target = dict(stable_id=machine_id(config), platform=platform.machine(), os="linux",
                  roles={name: dict(os="linux", platform=arch)
                         for name, arch in (("worker", platform.machine()), ("host", "virt"), ("guest", "virt"))})
    artifacts = {}
    for name, source in bundles.items():
        root = Path(source).resolve(strict=True)
        info, _, _ = bundle_identity(root, binary)
        artifacts[name] = dict(info, directory=str(root))
    return {"targets": {"worker": target}, "artifact_sets": artifacts,
            "qemu": config}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qemu", default=shutil.which(PROGRAM))
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, help="omit to compare the reference against itself")
    parser.add_argument("--cpus", help="Linux CPU list, e.g. 0-3,8-11")
    parser.add_argument("--isolation", choices=["exclusive", "partitioned"], default="exclusive")
    parser.add_argument("--out", type=Path, required=True)
    opts = parser.parse_args()
    if not opts.qemu:
        parser.error("qemu-system-aarch64 missing, specify --qemu")
    try:
        bundles = {"reference": opts.reference, "candidate": opts.candidate or opts.reference}
        cpus = sorted(isolation.cpu_list(opts.cpus)) if opts.cpus else None
        publish(opts.out, encoded(inventory(bundles, opts.qemu, cpus=cpus, mode=opts.isolation)))
    except (KeyError, ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
