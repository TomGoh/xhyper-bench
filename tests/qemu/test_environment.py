"""从临时 proc/sys 文件模拟限额、拓扑、计数变化与观测中断。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from xhyper_bench.qemu import environment as env


class EnvironmentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.proc = base / "proc"
        self.sys = base / "sys"
        self.mount = base / "private mount"
        self.group = self.mount / "private-id"
        self.cpu = self.sys / "devices/system/cpu/cpu2"
        for mock in (
            patch.object(env, "_PROC", self.proc), patch.object(env, "_SYS", self.sys),
            patch.object(env.platform, "release", return_value="test-kernel-microsoft-WSL2"),
            patch.object(env.os, "sched_getaffinity", return_value={2, 3}),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        mount = str(self.mount).replace(" ", r"\040")
        paths = {
            self.proc / "self/cgroup": "0::/parent/private-id",
            self.proc / "self/mountinfo": f"11 1 0:7 /parent {mount} rw - cgroup2 cgroup rw",
            self.proc / "cpuinfo": "processor : 2\nmodel name : test-chip\nSerial : SECRET\n",
            self.proc / "stat": "cpu2 100 20 30 40 50 60 70 80 90 100\ncpu3 0 0 0 0 0 0 0 999",
            self.proc / "meminfo": "MemTotal: 16 kB\nMemAvailable: 8 kB\nSwapTotal: 2 kB\nSwapFree: 1 kB",
            self.proc / "vmstat": "pswpin 12\npswpout 17",
            self.proc / "pressure/cpu": "some avg10=2.30 avg60=1.00 avg300=0.50 total=350",
            self.sys / "class/thermal/thermal_zone0/temp": "44000",
            self.cpu.parent / "online": "0-1,2-4",
            self.cpu / "topology/core_id": "1",
            self.cpu / "topology/physical_package_id": "0",
            self.cpu / "topology/thread_siblings_list": "2,4",
            self.cpu / "cpufreq/scaling_driver": "native",
            self.cpu / "cpufreq/scaling_governor": "schedutil",
            self.cpu / "cpufreq/scaling_min_freq": "50000",
            self.cpu / "cpufreq/scaling_max_freq": "2200000",
            self.cpu / "cpufreq/scaling_cur_freq": "660000",
            self.mount / "memory.max": "10240",
            self.mount / "memory.high": "max",
            self.mount / "memory.swap.max": "max",
            self.mount / "cpu.max": "120000 100000",
            self.mount / "cpuset.cpus.effective": "0-4",
            self.mount / "cpuset.mems.effective": "0",
            self.group / "cpu.max": "30000 20000",
            self.group / "memory.max": "max",
            self.group / "memory.high": "2048",
            self.group / "memory.swap.max": "0",
            self.group / "cpuset.cpus.effective": "2-3",
            self.group / "cpu.stat": "usage_usec 110\nnr_throttled 1\nthrottled_usec 1",
            self.group / "memory.events": "oom 0\noom_kill 0",
        }
        for path, content in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)

    def test_ancestor_quota_and_virtualization(self):
        sample = env.snapshot([2])
        self.assertEqual(sample["cgroup"]["effective"], {
            "cpu.max": "120000 100000", "cpuset.cpus.effective": [2, 3],
            "cpuset.mems.effective": [0], "memory.max": 10240, "memory.high": 2048, "memory.swap.max": 0,
        })
        self.assertEqual(sample["virtualization"], "wsl")
        self.assertIn("physical_host", sample["unknown"])
        self.assertIn("cgroup.hidden_ancestors", sample["unknown"])
        self.assertEqual(sample["memory"]["available_bytes"], 8192)
        self.assertEqual(sample["pressure_us"], {"cpu.some": 350})
        self.assertEqual(sample["topology"]["2"]["thread_siblings"], [2, 4])
        self.assertEqual(sample["steal_ticks"], {"2": 80})
        self.assertNotIn("private", json.dumps(sample))
        self.assertNotIn("SECRET", json.dumps(sample))

    def test_activity_does_not_change_baseline(self):
        before = env.snapshot([2])
        (self.cpu / "cpufreq/scaling_cur_freq").write_text("2200000")
        (self.sys / "class/thermal/thermal_zone0/temp").write_text("71000")
        (self.proc / "pressure/cpu").write_text("some avg10=80.00 total=11000")
        (self.proc / "vmstat").write_text("pswpin 45\npswpout 65")
        (self.group / "cpu.stat").write_text("usage_usec 9100\nnr_throttled 1\nthrottled_usec 1")
        after = env.snapshot([2])
        self.assertEqual(env.assess(before, before), env.assess(before, after))
        self.assertEqual(env.assess(before, after)["issues"], [])

    def test_topology_quota_and_affinity(self):
        before = env.snapshot([2])
        (self.cpu / "topology/core_id").write_text("9")
        (self.mount / "cpu.max").write_text("max 100000")
        (self.group / "cpuset.cpus.effective").write_text("3")
        (self.cpu / "cpufreq/scaling_governor").write_text("powersave")
        after = env.snapshot([2])
        result = env.assess(before, after)
        self.assertNotEqual(result["fingerprint"], env.assess(before, before)["fingerprint"])
        self.assertEqual(set(result["issues"]), {
            "changed.topology", "changed.effective", "changed.limits", "outside.cpuset", "changed.frequency_policy",
        })

    def test_counters_stolen_throttled_reset(self):
        before = env.snapshot([2])
        (self.group / "memory.events").write_text("oom 1\noom_kill 1")
        (self.group / "cpu.stat").write_text("nr_throttled 2\nthrottled_usec 100")
        (self.proc / "stat").write_text("cpu2 100 20 30 40 50 60 70 81")
        after = env.snapshot([2])
        self.assertEqual(env.assess(before, after)["issues"], ["cpu.steal", "cpu.throttled", "memory.oom"])
        reset = env.assess(after, before)
        self.assertIn("counter_reset.cpu.steal", reset["unknown"])
        self.assertEqual(reset["issues"], [])

    def test_unobservable_metadata(self):
        before = env.snapshot([2])
        (self.proc / "self/cgroup").write_text("0::/../../escape")
        (self.cpu / "topology/core_id").unlink()
        (self.cpu / "cpufreq/scaling_max_freq").write_text("bad")
        (self.proc / "stat").unlink()
        result = env.assess(before, env.snapshot([2]))
        for key in ("cgroup.v2", "topology", "frequency_policy", "steal_ticks"):
            self.assertIn(key, result["unknown"])
        self.assertEqual(result["issues"], [])

    def test_refuse_invalid_cpu_id(self):
        for cpus in ([], [False], ["0"], [-1]):
            with self.assertRaises(ValueError):
                env.snapshot(cpus)

    def test_bad_or_unreadable_limits_do_not_inherit_a_fictitious_max(self):
        (self.group / "cpu.max").write_text("malformed")
        (self.group / "memory.swap.max").unlink()
        (self.group / "memory.swap.max").mkdir()  # presents an unreadable limit even for privileged tests
        sample = env.snapshot([2])
        for key in ("memory.swap.max", "cpu.max"):
            self.assertIsNone(sample["cgroup"]["effective"][key])
            self.assertIn("cgroup." + key, sample["unknown"])

    def test_ancestor_counters_and_migration(self):
        (self.mount / "cpu.stat").write_text("nr_throttled 1\nthrottled_usec 1")
        before = env.snapshot([2])
        (self.mount / "cpu.stat").write_text("nr_throttled 1\nthrottled_usec 20")
        after = env.snapshot([2])
        self.assertEqual(env.assess(before, after)["issues"], ["cpu.throttled"])
        (self.group / "cpu.max").write_text("10000 20000")
        moved = env.snapshot([2])
        self.assertEqual(moved["cgroup"]["effective"]["cpu.max"], "10000 20000")
        moved["cgroup"]["levels"][0]["id"] += 1
        self.assertIn("changed.cgroup", env.assess(before, moved)["issues"])
