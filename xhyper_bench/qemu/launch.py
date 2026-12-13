"""核对 xkmake 导出的 NUL 参数流。仅允许首版无盘、无网络的 AArch64 Host 配置。"""
from pathlib import Path

from ..files import digest, encoded

PROGRAM = "qemu-system-aarch64"
BOOT = "xhyper.mode=host console=ttyAMA0 rdinit=/sbin/init random.trust_bootloader=on"
MACHINE = "virt,virtualization=on,gic-version=3,dtb-randomness=on"


def normalize(data):
    """保持参数边界并验证布局，消除构建端的绝对路径，显式固定 TCG。"""
    if not data.endswith(b"\0"):
        raise ValueError("expected NUL-terminated --qemu-argv0")
    args = data[:-1].decode().split("\0")
    if not all(args) or Path(args[0]).name != PROGRAM:
        raise ValueError("expected qemu-system-aarch64")
    for key, relative in (("-kernel", "xhyper.img"), ("-initrd", "host-initrd.img")):
        if args.count(key) != 1 or args[-1] == key:
            raise ValueError(f"missing or duplicate {key}")
        i = args.index(key) + 1
        if Path(args[i]).name != relative:
            raise ValueError(f"unexpected {key} input")
        args[i] = relative
    args[0] = PROGRAM
    expected = [PROGRAM, "-m", "2g", "-smp", "2", "-cpu", "cortex-a76", "-machine", MACHINE,
                "-kernel", "xhyper.img", "-initrd", "host-initrd.img", "-append", BOOT,
                "-nic", "none", "-nographic"]
    if args[1:3] == ["-m", "2048"]:
        args[2] = "2g"
    if args == expected:
        args.extend(["-accel", "tcg,thread=multi"])
    if args != expected + ["-accel", "tcg,thread=multi"]:
        raise ValueError("unsupported machine, device or accelerator in Host launch")
    return args


def relocate(argv, bundle, executable):
    result = list(argv)
    result[0] = str(executable)
    for option in ("-kernel", "-initrd"):
        i = result.index(option) + 1
        result[i] = str(bundle / result[i])
    return result


def launch_identity(argv):
    return digest(encoded(argv))
