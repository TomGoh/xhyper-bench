"""QEMU 标准输入输出上的 BusyBox 控制协议。每个命令独立挑战，接收按整行匹配。"""
import hashlib
import os
import re
import secrets
import select
import shlex
import time
from uuid import UUID


class ProtocolError(Exception):
    """测试条件没有得到预期的响应。错误码可写入公开结果。"""


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _online_count(text):
    """按 Linux cpulist 解析实际在线 CPU，允许不连续编号。"""
    last = -1
    count = 0
    for item in text.split(","):
        start, _, end = item.partition("-")
        lo, hi = int(start), int(end or start)
        if lo <= last or hi < lo or item.endswith("-"):
            raise ProtocolError("invalid_cpu_list")
        count += hi - lo + 1
        last = hi
    return count


class Console:
    """维护串口字节游标，单调时钟记录所在工作机的收发时刻。"""

    def __init__(self, child, log, event):
        self.reader = child.stdout.fileno()
        self.writer = child.stdin.fileno()
        os.set_blocking(self.writer, False)
        self.log = log
        self.event = event
        self.pending = bytearray()
        self.endpoints = None

    def _read(self, deadline):
        ready, _, _ = select.select([self.reader], [], [], _remaining(deadline))
        if not ready:
            raise TimeoutError
        data = os.read(self.reader, 65536)
        when = time.monotonic_ns()
        if not data:
            raise ProtocolError("console_closed")
        offset = self.log.tell()
        self.log.write(data)
        self.event("rx", at=when, offset=offset, size=len(data))
        self.pending.extend(data)
        if len(self.pending) > 8 * 1024 * 1024:
            raise ProtocolError("oversize_console_frame")

    def _send(self, payload, deadline):
        self.event("tx", data=payload.decode("ascii"))
        while payload:
            _, ready, _ = select.select([], [self.writer], [], _remaining(deadline))
            if not ready:
                raise TimeoutError
            n = os.write(self.writer, payload)
            payload = payload[n:]

    def _until(self, marker, deadline):
        while (index := self.pending.find(marker)) < 0:
            self._read(deadline)
        line = bytes(self.pending[:index])
        del self.pending[:index + len(marker)]
        return line

    def _line(self, deadline):
        return self._until(b"\n", deadline).removesuffix(b"\r")

    def activate(self, deadline):
        self._until(b"Please press Enter to activate this console.", deadline)
        self._send(b"\n", deadline)
        self._until(b"# ", deadline)
        # The result of the arithmetic challenge is never sent by the worker.
        nonce = secrets.token_hex(16)
        value = secrets.randbelow(1 << 29) + 1
        command = (
            f"printf '\\nXHB {nonce} %d %s %s %s\\n' $(({value} ^ 65535)) "
            '"$(cat /proc/sys/kernel/random/boot_id)" "$(uname -r)" '
            '"$(cat /sys/devices/system/cpu/online)"\n'
        )
        self._send(command.encode("ascii"), deadline)
        prefix = f"XHB {nonce} {value ^ 65535} ".encode("ascii")
        while True:
            line = self._line(deadline)
            if line.startswith(prefix):
                when = time.monotonic_ns()
                boot, release, online = line[len(prefix):].decode("ascii").split(" ")
                if not release or not UUID(boot).int or str(UUID(boot)) != boot:
                    raise ProtocolError("invalid_host_identity")
                return boot, release, _online_count(online), when

    def execute(self, argv, deadline):
        """Separate echo, nonce boundaries, workload output and the command's real status."""
        command = shlex.join(argv) if isinstance(argv, list) else argv
        if not isinstance(command, str) or not command or not command.isprintable() or not command.isascii():
            raise ProtocolError("invalid_command")
        nonce = secrets.token_hex(16)
        # Short, printable lines work with the limited line editor of the minimal initrd.
        expected = hashlib.sha256(command.encode("ascii")).hexdigest()
        self._send(b"xbcmd=''\n", deadline)
        for i in range(0, len(command), 90):
            chunk = shlex.quote(command[i:i + 90])
            self._send(f'xbcommand_part={chunk}; xbcmd="$xbcmd$xbcommand_part"\n'.encode("ascii"), deadline)
        # Buffer output on the Host before transmission. Unsolicited kernel
        # messages during the run cannot masquerade as lines from the tool.
        # FD 9 carries authenticated stage markers and optional diagnostic text.
        helper = command.startswith("/sbin/bench-guest-control ")
        auxiliary = "9>&1 " if helper else ""
        progress = f"XHB_PROGRESS={nonce} " if helper else ""
        script = (
            f"mkdir -p /tmp; xbout=/tmp/xhb-{nonce}; "
            'xbhash=$(printf %s "$xbcmd" | sha256sum); xbhash=${xbhash%% *}; '
            f'if [ "$xbhash" = {expected} ]; then '
            f'{progress}LC_ALL=C /bin/sh -c "$xbcmd" {auxiliary}>"$xbout" 2>&1; xbrc=$?; '
            'else : >"$xbout"; xbrc=125; fi\n'
            'xbsum=$(sha256sum "$xbout"); '
            f"printf '\\nXHB BEGIN %s\\n' {nonce}; "
            'cat "$xbout"; rm -f "$xbout"; '
            f"printf '\\nXHB END %s %d %s %s\\n' {nonce} \"$xbrc\" \"${{xbsum%% *}}\" \"$xbhash\"\n"
        )
        self.event("command_submit", nonce=nonce, command_sha256=expected)
        self._send(script.encode("ascii"), deadline)
        begin = f"XHB BEGIN {nonce}".encode("ascii")
        end = re.compile(rb"XHB END " + nonce.encode("ascii") + rb" ([0-9]{1,3}) ([0-9a-f]{64}) ([0-9a-f]{64})")
        prefix = f"XHB_STAGE {nonce} ".encode("ascii")
        while True:
            offset = self.log.tell() - len(self.pending)
            line = self._line(deadline)
            if line == begin:
                break
            if helper and line.startswith(prefix) and self.endpoints is not None:
                self.endpoints.observe(nonce, line[len(prefix):].decode("ascii"), offset=offset)
        self.event("output_begin", nonce=nonce)
        body = bytearray()
        while True:
            line = self._line(deadline)
            if match := end.fullmatch(line):
                code = int(match[1])
                self.event("command_end", nonce=nonce, status=code, command_sha256=match[3].decode())
                if match[3] != expected.encode():
                    raise ProtocolError("command_digest_mismatch")
                if hashlib.sha256(body[:-1]).hexdigest().encode() != match[2]:
                    raise ProtocolError("output_digest_mismatch")
                return body[:-1].decode("utf-8"), code
            body.extend(line + b"\n")
            if len(body) > 16 * 1024 * 1024:
                raise ProtocolError("oversize_workload_output")
