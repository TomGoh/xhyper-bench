"""Identity and scope for the installed EFI Android stack and a running Linux Guest.

Boot images are bound to an independently read FAT snapshot. Per-operation
checks observe the actual entry and kernel. A slot suffix alone is insufficient.
"""
from ..files import digest, encoded
from . import topology

EFI = """
test "$(readlink -f /dev/block/by-name/boot)" != "$(readlink -f /dev/block/by-name/boot_a)"
grep -qw 'BOOT_IMAGE=/xhyper.img' /proc/cmdline
grep -qw 'hypervisor.version=xhyper-1' /proc/cmdline
grep -qw 'kvm-arm.mode=none' /proc/cmdline
xhb_file_digest /proc/cmdline
"""

V10 = """
grep -qx 'VERSION_ID="v10"' /etc/os-release
grep -qx 'ID=kylin' /etc/os-release
uname -m
uname -r
xhb_file_digest /etc/os-release
xhb_file_digest /proc/cmdline
"""

OWNER = r"""
set -eu
test "$(awk '{print $22}' /proc/$owner/stat)" = "$birth"
tr '\000' '\n' < /proc/$owner/cmdline | awk '
    last=="--cid" {cid=$1}
    last=="--mem" {mib=$1}
    $1=="--hugepages" {huge=1}
    $1=="--no-balloon" {fixed=1}
    {last=$1}
    END {print cid,mib,huge+0,fixed+0}'
xhb_file_digest /proc/$owner/cmdline
xhb_file_digest /vmdata/kylinos/vm_config.json
ls -l /proc/$owner/fd | awk '$(NF-1)=="->" && $NF ~ /[.]qcow2$/ {print $(NF-2),$NF}' |
while read -r fd target; do
    disk=$(stat -Lc %d:%i "/proc/$owner/fd/${fd##*/}")
    test "$disk" = "$(stat -Lc %d:%i "$target")" || exit 1
    printf '%s ' "$disk"
    printf '%s' "$target" | sha256sum | cut -d' ' -f1
done | sort -u
"""


def layout(lines):
    cores, caches = {}, set()
    for line in lines:
        kind, *info = line.split()
        if kind == "core":
            n, implementer, part = (int(i,0) for i in info)
            if n in cores or implementer != 0x70 or part != 0x862:
                raise ValueError("unexpected PD2508 CPU")
            cores[n] = part
        elif kind == "cache":
            from .device import _cpus
            level, shared = info
            domain = tuple(sorted(_cpus(shared)))
            if not domain or not set(domain) <= set(range(8)):
                raise ValueError("cache domain")
            caches.add((int(level),domain))
        else:
            raise ValueError("unknown CPU record")
    if set(cores) != set(range(8)):
        raise ValueError("incomplete CPU set")
    return dict(implementer=0x70, parts=[cores[i] for i in range(8)],
                caches=[dict(level=n,cpus=list(group)) for n,group in sorted(caches)])


def host(device, launch, h, cmdline, parts):
    from .device import _cpus
    ticket = launch["efi"]
    if (h["page_bytes"] != 4096 or _cpus(h["online"]) != set(range(8))
            or cmdline != parts["host_cmdline"] or ticket["entry"] != "/xhyper.img"
            or any(ticket[k] != parts[k] for k in ("boot","kernel","kernel_notes","xhyper","manager","grub","fat"))):
        raise ValueError("unverified EFI boot")
    h["layout"] = layout(device.read("host", topology.CPU_INFO))
    h["efi"] = ticket


def check_guest(device, guest, data, config, parts):
    from .device import _HASH
    arch, release, system, cmdline = data
    if (arch != "aarch64" or release != config["release"] or system != parts["guest_os"]
            or cmdline != parts["guest_cmdline"]):
        raise ValueError("unconfirmed V10")
    script = f'owner={int(guest["pid"])}; birth={int(guest["start_ticks"])}\n'
    state, args, file, disk = device.read("host", _HASH + script + OWNER)
    cid, ram, huge, fixed = map(int, state.split())
    if (cid != config["cid"] or ram != config["ram_mib"] or not fixed or args != parts["vm_args"]
            or bool(huge) != (config["page_policy"] == "request_hugepages")
            or file != parts["vm_file"] or digest(disk.encode()) != parts["work_disk"]):
        raise ValueError("wrong instance, page request or working disk")
    runtime = dict(release=release, cid=cid, work_disk=parts["work_disk"], os=system,
                   cmdline=cmdline, notes=parts["guest_notes"])
    if digest(encoded(runtime)) != parts["guest"]:
        raise ValueError("guest runtime mismatch")
    return runtime
