#!/bin/sh
# Keep cpio metadata (including device nodes) without extracting the initrd as root.
set -eu
export LC_ALL=C
exec python3 -B - "$@" <<'PY'
import argparse
import gzip
import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess
import tempfile

parser = argparse.ArgumentParser(prog="prepare-initrd.sh",
    description="Install static AArch64 tools into a gzipped newc Host initrd")
parser.add_argument("--base", required=True, type=Path, help="original Host initrd")
parser.add_argument("--probe", required=True, type=Path, help="static xhb-probe")
parser.add_argument("--out", required=True, type=Path, help="new file, must not exist")
parser.add_argument("--tools", type=Path, help="output root from tools/benchmarks/build.sh")
parser.add_argument("--guest-control", type=Path, help="install this helper into both initrds")
args = parser.parse_args()


def check(ok, message):
    if not ok:
        parser.error(message)


def executable(data, name):
    """Use binutils for architecture and dynamic dependency inspection."""
    with tempfile.NamedTemporaryFile() as temp:
        temp.write(data)
        temp.flush()
        read = subprocess.run(["readelf", "-Whld", temp.name], capture_output=True, text=True)
    check(read.returncode == 0 and not read.stderr
          and re.search(r"Class:\s+ELF64", read.stdout)
          and re.search(r"Machine:\s+AArch64", read.stdout)
          and "little endian" in read.stdout
          and re.search(r"Type:\s+EXEC\b", read.stdout)
          and "INTERP" not in read.stdout and "(NEEDED)" not in read.stdout,
          f"{name} must be a static AArch64 ELF executable")
    print(hashlib.sha256(data).hexdigest(), name)
    return data


def split_archive(data):
    """Return original record spans, allowing in-place replacement in the stream."""
    entries = {}
    start = 0
    while True:
        head = data[start:start+110]
        check(len(head) == 110 and head[:6] == b"070701", "expected a newc archive")
        fields = [int(head[i:i+8], 16) for i in range(6, 110, 8)]
        end_name = start + 110 + fields[11]
        body = (end_name + 3) & ~3
        end = body + fields[6]
        stop = (end + 3) & ~3
        check(stop <= len(data) and fields[11] > 1 and data[end_name-1] == 0,
              "truncated cpio entry")
        name = data[start+110:end_name-1].decode()
        if name == "TRAILER!!!":
            check(not any(data[stop:]), "expected a single cpio archive")
            return entries
        path = PurePosixPath(name)
        check(not path.is_absolute() and ".." not in path.parts and path not in entries,
              f"invalid or duplicate archive member {name}")
        entries[path] = (start, stop, fields, memoryview(data)[body:end])
        start = stop


def entry(path, mode, payload, ino):
    name = str(path).encode() + b"\0"
    fields = (ino, mode, 0, 0, 2 if stat.S_ISDIR(mode) else 1, 0, len(payload),
              0, 0, 0, 0, len(name), 0)
    header = b"070701" + b"".join(b"%08x" % i for i in fields) + name
    return header + bytes(-len(header) % 4) + payload + bytes(-len(payload) % 4)


def pack(data, additions, control=None):
    entries = split_archive(data)
    if control:
        for member in ("sbin/crosvm", "guest/Image", "guest/initrd-shell.img"):
            item = entries.get(PurePosixPath(member))
            check(item and stat.S_ISREG(item[2][1]) and item[3], f"missing {member}")
        vm = entries[PurePosixPath("sbin/crosvm")]
        check(vm[2][1] & 0o111, "crosvm is not executable")
        executable(vm[3], "/sbin/crosvm")
        guest = entries[PurePosixPath("guest/initrd-shell.img")]
        check(guest[2][4] == 1, "nested initrd must not be hard linked")
        additions["guest/initrd-shell.img"] = (
            0o100644, pack(gzip.decompress(guest[3]), {"sbin/bench-guest-control": control}))

    pending = {PurePosixPath(name): spec for name, spec in additions.items()}
    for path in list(pending):
        check(path not in entries or (control and str(path) == "guest/initrd-shell.img"),
              f"refusing to overwrite existing {path}")
        for parent in path.parents:
            if parent == PurePosixPath("."):
                continue
            if parent in entries:
                check(stat.S_ISDIR(entries[parent][2][1]), f"not a directory: {parent}")
            else:
                pending[parent] = (0o40755, b"")

    # GNU cpio can read both results as single archives. Preserve original
    # headers and hard links byte for byte, adding sorted, root-owned records.
    raw = bytearray()
    for name, (start, stop, _, _) in entries.items():
        if name not in pending:
            raw.extend(memoryview(data)[start:stop])
    check(entries, "empty initrd")
    ino = max(item[2][0] for item in entries.values()) + 1
    check(ino + len(pending) < 2**32, "no inode numbers left")
    for path, (mode, payload) in sorted(pending.items()):
        raw.extend(entry(path, mode, payload, ino))
        ino += 1
    raw.extend(entry("TRAILER!!!", 0, b"", 0))
    raw.extend(bytes(-len(raw) % 512))
    output = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=output, compresslevel=6, mtime=0) as stream:
        stream.write(raw)
    return output.getvalue()


def build():
    helper = None
    check(not os.path.lexists(args.out), "output already exists")
    additions = {"usr/bin/xhb-probe": (0o100755, executable(args.probe.read_bytes(), args.probe))}
    if args.tools:
        root = args.tools / "opt/xhyper-bench"
        manifest = (root / "SHA256SUMS").read_bytes()
        added = set()
        for line in manifest.decode().splitlines():
            match = re.fullmatch(r"([a-f0-9]{64})  (bin/[a-zA-Z0-9_.-]+)", line)
            check(match and not match[2].endswith(("/.", "/..")) and match[2] not in added, f"bad tool manifest entry {line!r}")
            data = (root / match[2]).read_bytes()
            check(hashlib.sha256(data).hexdigest() == match[1], f"digest mismatch: {match[2]}")
            additions["opt/xhyper-bench/" + match[2]] = (0o100755, executable(data, match[2]))
            added.add(match[2])
        check(added, "empty tool manifest")
        additions["opt/xhyper-bench/SHA256SUMS"] = (0o100644, manifest)
    if args.guest_control:
        helper = (0o100755, executable(args.guest_control.read_bytes(), args.guest_control))
        additions["sbin/bench-guest-control"] = helper
    with gzip.open(args.base, "rb") as src:
        image = pack(src.read(), additions, control=helper)
    args.out.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=args.out.parent) as tmp:
        tmp.write(image)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.link(tmp.name, args.out)
    print(hashlib.sha256(image).hexdigest(), args.out)


try:
    build()
except (OSError, ValueError, EOFError) as exc:
    parser.error(str(exc))
PY
