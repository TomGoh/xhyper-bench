"""Bounded Guest probe batches over one authenticated, non-PTY shell.

The local socket lives in an owner's private directory. Each client gets one
child and the existing HELLO2/PING/GO/QUIT stream. Never retry a lost command.
"""
import argparse
import os
from pathlib import Path
import selectors
import socket
import stat
import subprocess
import sys
import time

from ..files import read_json
from .device import Device, _sha


def _copy(src, dst):
    data = os.read(src, 65536)
    if not data:
        return False
    while data:
        data = data[os.write(dst, data):]
    return True


def client(path, expected, args):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(path)
        s.sendall((" ".join([expected, *args])+"\n").encode("ascii"))
        s.settimeout(None)
        with selectors.DefaultSelector() as sel:
            sel.register(s, selectors.EVENT_READ, sys.stdout.fileno())
            sel.register(sys.stdin, selectors.EVENT_READ, s.fileno())
            while True:
                for key, _ in sel.select():
                    if not _copy(key.fd, key.data):
                        if key.fileobj is s:
                            return
                        raise ValueError("client EOF before release")


def _exchange(s, proc, expected, deadline):
    with s.makefile("rb", buffering=0) as source:
        s.settimeout(10)
        request = source.readline(512)
        identity, command = request.split(b" ", 1)
        if identity != expected.encode() or not command.endswith(b"\n"):
            raise ValueError("wrong batch")
        token = command.split(b" ", 1)[0]
        proc.stdin.write(command)
        proc.stdin.flush()
        # A single owner is relayed at a time. EXIT2 follows DONE and
        # waitpid. Do not forward DONE until the child was reaped.
        pending = bytearray()
        done = None
        with selectors.DefaultSelector() as sel:
            sel.register(s, selectors.EVENT_READ)
            sel.register(proc.stdout, selectors.EVENT_READ)
            while True:
                events = sel.select(max(0, deadline-time.monotonic()))
                if not events:
                    raise TimeoutError("batch deadline")
                for key, _ in events:
                    if key.fileobj is s:
                        if not _copy(s.fileno(), proc.stdin.fileno()):
                            raise ValueError("disconnected controller")
                    else:
                        data = os.read(proc.stdout.fileno(), 65536)
                        if not data:
                            raise ValueError("truncated reply")
                        pending.extend(data)
                        if len(pending) > 8 << 20:
                            raise ValueError("oversized reply")
                        while b"\n" in pending:
                            line, _, pending = pending.partition(b"\n")
                            if done is not None:
                                if line != b"EXIT2 "+token or pending:
                                    raise ValueError("unconfirmed child exit")
                                s.sendall(done + b"\n")
                                return
                            if line.startswith(b"DONE "):
                                done = line
                            else:
                                s.sendall(line+b"\n")


def serve(config, expected, seconds):
    device = Device(config)
    path = Path(config["guest_batch_socket"])
    parent = path.parent.stat()
    if parent.st_uid != os.getuid() or stat.S_IMODE(parent.st_mode) & 0o077:
        raise ValueError("use a private socket directory")
    if not 1 <= seconds <= 7200:
        raise ValueError("invalid lifetime")
    binary = device.executable("guest")
    command = (f'set -eu; h=$(sha256sum {binary}); test "${{h%% *}}" = {_sha(expected)}; '
               f'exec {binary} --batch {seconds}')
    deadline = time.monotonic() + seconds
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        try:
            with subprocess.Popen(device.command("guest", command), stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE) as proc:
                try:
                    hello = proc.stdout.readline(64).split()
                    if len(hello) != 2 or hello[0] != b"BATCH2" or not hello[1].isdigit():
                        raise ValueError("guest batch handshake failed")
                    print("BATCH2", int(hello[1]), flush=True)
                    listener.listen(1)
                    listener.settimeout(1)
                    while time.monotonic() < deadline and proc.poll() is None:
                        try:
                            conn, _ = listener.accept()
                        except socket.timeout:
                            continue
                        with conn:
                            conn.settimeout(5)
                            if conn.recv(5, socket.MSG_PEEK) == b"END\n":
                                proc.stdin.write(b"END\n")
                                proc.stdin.flush()
                                if proc.wait(timeout=8):
                                    raise ValueError("batch shutdown failed")
                                print("released", flush=True)
                                return
                            _exchange(conn, proc, expected, deadline)
                    raise ValueError("guest batch stopped")
                finally:
                    proc.stdin.close()
                    if proc.poll() is None:
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["serve", "client", "end"])
    parser.add_argument("path")
    parser.add_argument("args", nargs="*")
    args = parser.parse_args()
    if args.action == "client":
        client(args.path, args.args[0], args.args[1:])
    elif args.action == "serve":
        serve(read_json(Path(args.path)), args.args[0], int(args.args[1]))
    else:
        with socket.socket(socket.AF_UNIX) as end:
            end.settimeout(10)
            end.connect(args.path)
            end.sendall(b"END\n")
