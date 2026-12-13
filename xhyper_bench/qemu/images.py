"""直接检查将要启动的内核和两层 initrd。打包器与工作机使用相同的归档解析。"""
import gzip
import io
from pathlib import PurePosixPath
import re
import stat
import zlib

from ..files import digest


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def decompress(blob, limit=512 * 1024 * 1024):
    try:
        with gzip.open(io.BytesIO(blob), "rb") as src:
            data = src.read(limit + 1)
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError("invalid compressed image") from exc
    _check(len(data) <= limit, "image exceeds uncompressed size limit")
    return data


def split_archive(data):
    """Return original record spans, allowing in-place replacement in the stream."""
    entries = {}
    start = 0
    while True:
        head = data[start:start+110]
        _check(re.fullmatch(rb"070701[0-9a-fA-F]{104}", head), "expected a newc archive")
        fields = [int(head[i:i+8], 16) for i in range(6, 110, 8)]
        end_name = start + 110 + fields[11]
        body = (end_name + 3) & ~3
        end = body + fields[6]
        stop = (end + 3) & ~3
        _check(stop <= len(data) and fields[11] > 1 and data[end_name-1] == 0,
              "truncated cpio entry")
        name = data[start+110:end_name-1].decode()
        if name == "TRAILER!!!":
            _check(fields[6] == 0, "invalid archive trailer")
            _check(not any(data[stop:]), "expected a single cpio archive")
            return entries
        path = PurePosixPath(name)
        _check("\0" not in name and not path.is_absolute() and ".." not in path.parts and path not in entries,
              f"invalid or duplicate archive member {name}")
        entries[path] = (start, stop, fields, memoryview(data)[body:end])
        start = stop


def kernel_identity(image, commit=None):
    """Klinux 的 release 后缀可能指向基线版本。用内嵌 SOURCEVERSION 单独检查源码提交。"""
    _check(image[56:60] == b"ARMd", "expected AArch64 Linux Image")
    releases = set(re.findall(rb"Linux version ([0-9][A-Za-z0-9._+-]{0,63}) ", image))
    _check(len(releases) == 1, "missing or ambiguous kernel release")
    release = releases.pop().decode("ascii")
    _check("kylin" in release.lower(), "expected Klinux release")
    if commit is not None:
        _check(isinstance(commit, str) and re.fullmatch("[a-f0-9]{40}", commit)
               and b"\0" + commit.encode() + b"\0" in image, "Klinux source commit mismatch")
    _check(image.count(b"IKCFG_ST") == image.count(b"IKCFG_ED") == 1, "expected one embedded kernel config")
    config = decompress(image.split(b"IKCFG_ST", 1)[1].split(b"IKCFG_ED", 1)[0], 4 * 1024 * 1024)
    _check([line for line in config.splitlines() if line.startswith(b"CONFIG_XHYPER=")] == [b"CONFIG_XHYPER=y"],
           "expected built-in XHyper driver")
    return release, digest(config)


def _member(entries, name, *, executable=False):
    path = PurePosixPath(name)
    for parent in path.parents:
        _check(parent not in entries or stat.S_ISDIR(entries[parent][2][1]), f"unexpected alias for {name}")
    _check(path in entries, f"missing {name}")
    _, _, fields, payload = entries[path]
    _check(stat.S_ISREG(fields[1]) and fields[4] == 1 and payload
           and (not executable or fields[1] & 0o111), f"invalid {name}")
    return payload


def initrd_identity(blob, host_kernel):
    """验证实际嵌入的 Guest 和控制程序。纯 Host 归档可以省略整个 Guest。"""
    entries = split_archive(decompress(blob))
    parts = {"host_initrd": digest(blob)}
    for name, key in (("usr/bin/xhb-probe", "probe"), ("sbin/bench-guest-control", "control"),
                      ("sbin/crosvm", "crosvm"), ("opt/xhyper-bench/SHA256SUMS", "tool_manifest")):
        if PurePosixPath(name) in entries:
            parts[key] = digest(_member(entries, name, executable=key != "tool_manifest"))
    if "tool_manifest" in parts:
        seen = set()
        lines = bytes(_member(entries, "opt/xhyper-bench/SHA256SUMS")).decode().splitlines()
        _check(lines, "empty tool manifest")
        for line in lines:
            match = re.fullmatch(r"([a-f0-9]{64})  (bin/[a-zA-Z0-9_.-]+)", line)
            _check(match and not match[2].endswith(("/.", "/..")) and match[2] not in seen, "invalid tool manifest")
            seen.add(match[2])
            tool = _member(entries, "opt/xhyper-bench/" + match[2], executable=True)
            _check(digest(tool) == match[1], "embedded tool differs from manifest")
    if PurePosixPath("guest/Image") in entries:
        parts["guest_kernel"] = digest(_member(entries, "guest/Image"))
        _check(parts["guest_kernel"] == host_kernel, "Guest Image differs from Primary Klinux")
        guest = _member(entries, "guest/initrd-shell.img")
        parts["guest_initrd"] = digest(guest)
        if "control" in parts:
            nested = split_archive(decompress(guest))
            control = _member(nested, "sbin/bench-guest-control", executable=True)
            _check(digest(control) == parts["control"], "Guest control differs from Primary")
    return parts
