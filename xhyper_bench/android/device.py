"""Android 只读身份核验及字节流传输。连接资料与启动证明从私有清单取得。

依赖受信任的部署方为每次启动出具独立记录。以实际启动、活动槽和运行内核
核对记录，再校验已部署程序。不能仅以分区内容推断正在运行的监控器版本。
"""
from pathlib import Path
import re
import shlex
import subprocess
import sys
from uuid import UUID

from ..files import digest, encoded, read_json
from . import design, topology, pd2508
from . import serial as uart

# No register dumps, global process control or device writes.
_HASH = r"""
set -eu
xhb_file_digest() { result=$(sha256sum "$1"); printf '%s\n' "${result%% *}"; }
"""
_BASE = _HASH + """
cat /proc/sys/kernel/random/boot_id
xhb_file_digest /sys/kernel/notes
cat /sys/devices/system/cpu/online
awk '/^MemTotal:/ {print $2}' /proc/meminfo
getconf PAGE_SIZE 2>/dev/null || awk '/^KernelPageSize:/ {print $2 * 1024; exit}' /proc/self/smaps
"""
_HOST = """
getprop ro.serialno
getprop ro.product.device
getprop ro.build.fingerprint
"""
_SLOT = """
slot=$(getprop ro.boot.slot_suffix)
case "$slot" in _a|_b|'') ;; *) exit 2 ;; esac
xhb_file_digest "/dev/block/by-name/boot$slot"
"""
_OWNERS = """
test "$(id -u)" = 0
# List only VM descriptor owners, never export command lines or process tables.
for d in /proc/[0-9]*; do
    [ -r "$d/comm" ] || continue
    read -r name < "$d/comm" || continue
    case "$name" in crosvm*) ;; *) continue ;; esac
    # crosvm holds duplicates of the VM descriptor for vCPUs. Report the
    # owning process once. Multiple different owners must still be rejected.
    descriptors=$(ls -l "$d/fd")
    if printf '%s\n' "$descriptors" | grep -q ' -> anon_inode:xhyper-vm$'; then
        printf 'VM %s ' "${d##*/}"
        awk '{print $22}' "$d/stat"
        xhb_file_digest "$d/exe"
        grep -hiE 'vcpu[ _:-]*[0-9]+' "$d"/task/*/comm | wc -l
    fi
done
"""


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("missing measurement digest")
    return value


def _path(value):
    if not re.fullmatch(r"/[a-zA-Z0-9_/.-]+", value) or ".." in Path(value).parts:
        raise ValueError("invalid executable path")
    return value


def _cpus(online):
    result = set()
    for part in online.split(","):
        if not re.fullmatch(r"[0-9]{1,4}(-[0-9]{1,4})?", part):
            raise ValueError("invalid CPU list")
        a, _, b = part.partition("-")
        result.update(range(int(a), int(b or a) + 1))
    return result


def _base(lines):
    boot, notes, online, ram, page = lines[:5]
    if not _cpus(online) or int(ram) < 1 or int(page) not in (4096, 16384, 65536):
        raise ValueError("invalid hardware facts")
    return dict(boot=str(UUID(boot)), notes=_sha(notes), online=online,
                ram_kib=int(ram), page_bytes=int(page))


class Device:
    """host 使用定向 ADB。guest_shell 是把最后一个参数作为远端命令的受信任无终端通道。"""

    def __init__(self, config):
        self.config = config

    def command(self, role, script):
        if role == "host":
            serial = self.config["serial"]
            if not isinstance(serial, str) or not serial.strip():
                raise ValueError("explicit device required")
            return [self.config.get("adb", "adb"), "-s", serial, "shell", "-T",
                    "su 0 sh -c " + shlex.quote(script)]
        prefix = self.config["guest_shell"]
        if not isinstance(prefix, list) or not prefix or not all(isinstance(s, str) and s for s in prefix):
            raise ValueError("guest channel missing")
        return [*prefix, script]

    def read(self, role, script):
        r = subprocess.run(self.command(role, script), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=20)
        if r.returncode or len(r.stdout) > 8192:
            raise ValueError("device query failed")
        return r.stdout.decode("utf-8").splitlines()

    def _serial(self, message):
        # The launcher/supervisor may not be the process holding the VM fd.
        record = read_json(Path(self.config["launch_record"]))
        if not record.get("guest"):
            raise ValueError("missing Guest serial identity")
        return uart.request(self.config["guest_serial"], record["host_boot_id"],
                            record["components"]["crosvm"], record["guest"]["configuration"]["relay"], message)

    def executable(self, role):
        return _path(self.config[role + "_probe"])

    def snapshot(self, slot):
        """启动记录的组件映射由打包和部署证据产生。不得由冻结格补齐缺项。"""
        role, _, mode = design.roles(slot)
        present = mode != "absent"
        launch = read_json(Path(self.config["launch_record"]))
        if launch["target_id"] != slot["target_id"]:
            raise ValueError("wrong launch record")
        if digest(Path(self.config["launch_evidence"]).read_bytes()) != _sha(launch["evidence_sha256"]):
            raise ValueError("unverified launch evidence")
        parts = {k: _sha(v) for k, v in launch["components"].items()}
        if parts != slot["artifact"]["components"] or digest(encoded(parts)) != slot["artifact"]["sha256"]:
            raise ValueError("wrong deployment")
        if launch.get("kernel_commit") != slot["artifact"].get("commits", {}).get("kernel"):
            raise ValueError("unbound kernel commit")
        n80 = slot["profiles"]["host"]["id"] == "android.n80"
        v10 = slot["profiles"].get("guest", {}).get("id") == "guest.v10"
        host = self.read("host", _BASE + "xhb_file_digest " + self.executable("host") + "\n"
                         + _HOST + (pd2508.EFI if n80 else _SLOT) + _OWNERS)
        h = _base(host)
        probe, serial, product, system, boot = host[5:10]
        if not serial or digest(serial.encode()) != _sha(self.config["serial_sha256"]):
            raise ValueError("wrong device")
        profile = slot["profiles"]["host"]
        if n80:
            pd2508.host(self, launch, h, boot, parts)
            if product != "pd2508":
                raise ValueError("wrong N80 product")
        expected = "ums9632_d52" if profile["id"] == "android.d52" else self.config["product"]
        if (not product or product != expected or not system or digest(system.encode()) != parts["system"]
                or h["boot"] != launch["host_boot_id"] or h["notes"] != parts["kernel_notes"]
                or probe != parts["host_probe"] or (not n80 and boot != parts["boot"])):
            raise ValueError("host identity mismatch")
        if (profile["id"] == "android.d52"
                and (h["page_bytes"] != 4096 or _cpus(h["online"]) != set(range(8))
                     or launch["ram_gib"] not in (4, 8))):
            raise ValueError("D52 profile mismatch")
        if profile["id"] == "android.d52":
            h["layout"] = topology.d52(self.read("host", topology.CPU_INFO))
        ram_class = int(launch["ram_gib"])
        if not ram_class * 0.65 < h["ram_kib"] / 2**20 <= ram_class:
            raise ValueError("memory capacity mismatch")
        facts = {"host.product":product, "host.ram_class":ram_class, "host.page_bytes":h["page_bytes"],
                 "host.online":h["online"], "host.fixed":digest(encoded(
                     {k:v for k,v in parts.items() if k not in design.VARIABLE}))}
        facts["host.layout"] = digest(encoded(h.get("layout", {"online": h["online"]})))
        facts.update({"host."+key:parts[key] for key in design.VARIABLE})
        nodes = {"host":h}
        if not present:
            if host[10:] or launch.get("guest", "unspecified") is not None:
                raise ValueError("unexpected Guest")
        else:
            owner, binary, count = host[10:]
            tag, pid, start = owner.split()
            guest = launch["guest"]
            # Bind the deployed configuration (including CPU count and page policy)
            # to the actual owner. A command line or a crosvm service PID alone is insufficient.
            config = guest["configuration"]
            if (digest(encoded(config)) != parts["vm_config"] or config["vcpus"] != guest["vcpus"]
                    or type(config["ram_mib"]) is not int or config["ram_mib"] <= 0
                    or not isinstance(config["page_policy"], str) or not config["page_policy"]):
                raise ValueError("wrong VM configuration")
            if (tag != "VM" or not pid.isdecimal() or not start.isdecimal() or binary != parts["crosvm"]
                    or [int(pid),int(start)] != [guest["pid"],guest["start_ticks"]]
                    or int(count) < 1 or int(count) != guest["vcpus"]):
                raise ValueError("unconfirmed VM owner")
            if "guest_serial" in self.config:
                if "guest_shell" in self.config or self.executable("guest") != "/node":
                    raise ValueError("ambiguous guest channel")
                data = uart.facts(self.read("host", self._serial("INFO")))
            else:
                data = self.read("guest", _BASE + "xhb_file_digest " + self.executable("guest") + (pd2508.V10 if v10 else ""))
            g = nodes["guest"] = _base(data)
            if v10:
                g["runtime"] = pd2508.check_guest(self, guest, data[6:], config, parts)
                if g["page_bytes"] != 4096 or _cpus(g["online"]) != set(range(guest["vcpus"])):
                    raise ValueError("invalid Guest layout")
            if (len(data) != (10 if v10 else 6) or data[5] != parts["guest_probe"] or g["notes"] != parts["guest_notes"]
                    or g["boot"] != guest["boot_id"] or g["boot"] == h["boot"]
                    or not config["ram_mib"] * 0.65 < g["ram_kib"] / 1024 <= config["ram_mib"]
                    or len(_cpus(g["online"])) != guest["vcpus"]):
                raise ValueError("guest identity mismatch")
            g.update(pid=int(pid), start_ticks=int(start), vcpus=int(count))
            facts.update({"guest.page_bytes": g["page_bytes"], "guest.online": g["online"]})
        for which, node in nodes.items():
            cpu = slot["parameters"]["cpu" if which == role else "peer_cpu"]
            if "second_cpu" in slot["parameters"] and slot["parameters"]["second_cpu"] not in _cpus(node["online"]):
                raise ValueError("second CPU offline")
            if cpu not in _cpus(node["online"]):
                raise ValueError("requested CPU offline")
        if slot["case_id"].endswith(".cpu.fixed"):
            if role == "guest" and "guest_serial" in self.config:
                raise ValueError("serial fixture supports memory probes only")
            tool = "/system/bin/sha256sum" if role == "host" else "/bin/busybox"
            if self.read(role, _HASH + "xhb_file_digest " + tool) != [parts[role+"_hash_tool"]]:
                raise ValueError("hash utility mismatch")
        return dict(nodes=nodes, facts=facts, components=parts, target=launch["target_id"],
                    provenance=_sha(launch["evidence_sha256"]))

    def threads(self, snapshot):
        guest = snapshot["nodes"].get("guest")
        if not guest:
            return {}
        cmd = "owner=" + str(int(guest["pid"])) + "\n" + topology.THREADS
        return topology.threads(self.read("host", cmd))

    def telemetry(self):
        """只记录软件统计。缺项不补零，不用运行结果筛选样本。"""
        lines = self.read("host", """
awk '/^(MemAvailable|Mlocked|AnonHugePages|CmaFree):/ {print $1,$2}' /proc/meminfo
awk '/^(nr_foll_pin_|pgmigrate_|thp_migration_|compact_stall|oom_kill)/ {print $1,$2}' /proc/vmstat
""")
        counters = {}
        for line in lines:
            key, value = line.split()
            if not re.fullmatch("[a-zA-Z_]+:?", key) or not value.isdecimal():
                raise ValueError("malformed counter")
            counters[key.rstrip(":")] = int(value)
        return counters

    def start(self, role, token, args, snapshot):
        if role == "guest" and "guest_serial" in self.config:
            script = self._serial("NODE " + " ".join([token, *args]))
            return subprocess.Popen(self.command("host", script), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        if role == "guest" and self.config.get("guest_batch_socket"):
            return subprocess.Popen([sys.executable, "-m", "xhyper_bench.android.batch", "client",
                                     self.config["guest_batch_socket"], snapshot["components"]["guest_probe"],
                                     token, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        path = self.executable(role)
        expected = snapshot["components"][role+"_probe"]
        script = ('set -eu; result=$(sha256sum ' + path + '); test "${result%% *}" = ' + expected
                  + '; exec ' + shlex.join([path, token, *args]))
        return subprocess.Popen(self.command(role, script), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)

    def gone(self, role, boot, pid):
        # A reused PID is ambiguous. Never signal an unrelated process.
        if type(pid) is not int or pid <= 1:
            return False
        if role == "guest" and "guest_serial" in self.config:
            return self.read("host", self._serial(f"GONE {pid}")) == [boot, "gone"]
        script = f"set -eu; cat /proc/sys/kernel/random/boot_id; test ! -d /proc/{pid}; echo gone"
        return self.read(role, script) == [boot, "gone"]
