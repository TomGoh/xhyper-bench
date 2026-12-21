"""通过独占的第二串口连接最小 Linux Guest。只接受探针协议，无通用命令入口。"""
import re
import secrets
import shlex
from uuid import UUID


def request(config, boot, binary, relay, message):
    """每次进入工作目录前重新核对宿主启动、监督进程代次和可执行文件。"""
    if not re.fullmatch(r"INFO|GONE [1-9][0-9]*|NODE [0-9a-f]{64} (idle|memory|measure) [a-z0-9. -]+", message):
        raise ValueError("invalid probe request")
    directory = config["directory"]
    if (not re.fullmatch(r"/[a-zA-Z0-9_./-]+", directory) or ".." in directory.split("/")
            or directory == "/" or not all(re.fullmatch("[0-9a-f]{64}", v) for v in (binary, relay))):
        raise ValueError("invalid serial deployment")
    pid, ticks = config["launcher_pid"], config["launcher_start"]
    if type(pid) is not int or pid <= 1 or type(ticks) is not int or ticks <= 0:
        raise ValueError("missing launcher identity")
    key = secrets.token_hex(10)
    return f"""
set -eu
test "$(cat /proc/sys/kernel/random/boot_id)" = {UUID(boot)}
cd {shlex.quote(directory)}
test ! -e exit
test -S socket
test "$(awk '{{print $22}}' /proc/{pid}/stat)" = {ticks}
result=$(sha256sum /proc/{pid}/exe)
test "${{result%% *}}" = {binary}
result=$(sha256sum ./relay)
test "${{result%% *}}" = {relay}
exec ./relay XHB{key} END{key} {shlex.quote(key+' '+message)}
"""


def facts(lines):
    if len(lines) != 6:
        raise ValueError("invalid serial reply")
    result = list(lines)
    for index, path in ((1, "/sys/kernel/notes"), (5, "/node")):
        sha, file = lines[index].split()
        if path != file or not re.fullmatch("[0-9a-f]{64}", sha):
            raise ValueError("unverified serial payload")
        result[index] = sha
    return result
