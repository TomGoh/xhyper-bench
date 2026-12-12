"""以新 Python 子进程验证命令行、扩展加载及本地接收端之间的协作。

每项测试使用独立临时状态目录。测试可以改写本地扩展副本，制造配置漂移、超时和控制端中断，并从导出的实际结果核对执行事实。
"""
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/local"


class CliTests(unittest.TestCase):
    """在文件系统和真实子进程中运行示例，用 CLI 的输出、退出码和导出证据作为断言依据。

    Attributes:
        temp: 管理整组临时文件生命周期的 TemporaryDirectory。
        root: 当前测试专用的临时目录。
        state: 账本和本地接收端的状态根。
        plugin: 示例扩展的可修改副本。
        frozen: plan 命令输出的冻结文件路径。
        out: export 命令的目标目录。
        command: 调用项目模块并指定状态根和扩展的基础命令。
        pid: 最近一次生成的实验计划 ID。
    """
    def setUp(self):
        """复制示例插件到独立临时目录，准备冻结文件、状态和导出路径，并登记测试结束时的清理操作。"""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.plugin = self.root / "plugin.py"
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.frozen = self.root / "frozen.json"
        self.out = self.root / "export"
        self.command = [sys.executable, "-m", "xhyper_bench", "--state-root", str(self.state),
                        "--plugin", str(self.plugin)]

    def call(self, *args, ok=True):
        """调用配置好的命令行，按测试预期检查退出状态。

        Args:
            *args: 子命令及其位置参数或选项，可传入文件路径。
            ok: 为真时要求成功并解析标准输出，为假时要求非零退出码。

        Returns:
            成功路径返回标准输出中的 JSON 对象。预期失败时返回标准错误文本。

        Raises:
            AssertionError: 子进程退出状态与本次预期不符。
            subprocess.TimeoutExpired: 命令在 20 秒内未完成。
        """
        run = subprocess.run([*self.command, *args], capture_output=True, text=True, timeout=20)
        if ok:
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)
        self.assertNotEqual(run.returncode, 0)
        return run.stderr

    def plan(self, *, single=True, sha=None, timeout=None):
        """从示例生成测试输入，调用 plan 命令并保存这次实验的 ID。

        Args:
            single: 为真时只保留 reference 变体和一个区组。
            sha: 可选的非空产物摘要，填入临时清单以构造产物身份验证场景。
            timeout: 可选的正整数超时秒数。指定时改用显式用例列表。

        Returns:
            plan 命令产生的 JSON 概要，包含 plan_id、计划格数和输出路径。
        """
        author = json.loads((EXAMPLE / "plan.json").read_text())
        if single:
            del author["variants"]["repeat"]
            author["blocks"] = [{"block_id": "first", "variant_order": ["reference"]}]
        if timeout:
            del author["suite"]
            author["cases"] = [{"case_id": "fixture.read", "case_version": 1, "timeout_s": timeout}]
        inventory = json.loads((EXAMPLE / "inventory.json").read_text())
        if sha:
            inventory["artifact_sets"]["fixture"]["sha256"] = sha
        for name, data in (("author", author), ("inventory", inventory)):
            (self.root / name).write_text(json.dumps(data))
        result = self.call("plan", self.root / "author", "--inventory", self.root / "inventory",
                           "--out", self.frozen)
        self.pid = result["plan_id"]
        return result

    def export(self):
        """导出当前计划至测试目录，并读取逐次尝试的原始记录。

        Returns:
            按 attempts.jsonl 的行顺序解析出的尝试字典列表。
        """
        self.call("export", self.pid, "--out", self.out)
        return [json.loads(line) for line in (self.out / "attempts.jsonl").read_text().splitlines()]

    def test_full_cli_and_offline_report(self):
        """用双变体完成四格，核对只读检查、关闭后恢复与离线原值。随后篡改标准输出证据，检查报告拒绝损坏的导出。"""
        self.assertEqual(self.plan(single=False)["slots"], 4)
        checks = self.call("inspect", self.frozen)["slots"]
        self.assertEqual(len(checks), 4)
        self.assertFalse(self.state.exists())  # inspect did not run prepare or allocate a ledger
        first = self.call("run", self.frozen)
        self.assertEqual(first["slots"], {"completed": 4})
        self.assertEqual(self.call("resume", self.pid), first)
        self.export()
        self.plugin.unlink()  # report and export have no extension dependency
        report = self.call("report", self.out, "--reference", "reference")["plans"][0]
        self.assertEqual(len(report["observations"]), 4)
        self.assertTrue(all(r["eligibility"] == "eligible" and not r["exclusions"]
                            for r in report["observations"]))
        self.assertTrue(all(r["value"] == len(b"xhyper-bench fixture\n") for r in report["observations"]))
        raw = next((self.out / "attempts").rglob("stdout"))
        raw.write_bytes(b"changed")
        self.assertIn("corrupt", self.call("report", self.out, ok=False))

    def test_second_project_profile_and_suite_from_an_external_extension(self):
        """加载第二个外部扩展，注册新场景、机型 Profile、用例与套件，再核对选中的 Profile 及最终观测的用例身份。"""
        # A second extension can reuse the receiver and register a new combination.
        extension = self.root / "another_project.py"
        extension.write_text(
            "def register(registry, *, state_root):\n"
            "    registry.scenarios['another'] = dict(registry.scenarios['fixture'])\n"
            "    registry.profiles['second-machine'] = dict(registry.profiles['fixture-linux'], "
            "match={'role':'host','os':'linux','model':'fixture-v2'})\n"
            "    registry.cases['extra.read',2] = dict(registry.cases['fixture.read',1], "
            "scenarios=['another'])\n"
            "    registry.suites['extra',2] = [{'case_id':'extra.read','case_version':2}]\n"
        )
        self.command.extend(["--plugin", str(extension)])
        author = json.loads((EXAMPLE / "plan.json").read_text())
        author.update(scenario="another", suite={"suite_id": "extra", "suite_version": 2},
                      variants={"one": author["variants"]["reference"]},
                      blocks=[{"block_id": "first", "variant_order": ["one"]}])
        inventory = json.loads((EXAMPLE / "inventory.json").read_text())
        inventory["targets"]["local"]["model"] = "fixture-v2"
        for name, obj in (("input", author), ("inventory", inventory)):
            (self.root / name).write_text(json.dumps(obj))
        self.pid = self.call("plan", self.root / "input", "--inventory", self.root / "inventory",
                             "--out", self.frozen)["plan_id"]
        slot, = json.loads(self.frozen.read_text())["slots"]
        self.assertEqual(slot["profiles"]["host"]["id"], "second-machine")
        self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 1})
        self.export()
        obs, = self.call("report", self.out)["plans"][0]["observations"]
        self.assertEqual((obs["eligibility"], obs["case_id"]), ("eligible", "extra.read"))

    def test_edited_plan_refused_before_execution(self):
        """在冻结后修改计划格的超时，确认 run 报告摘要不匹配且尚未创建执行状态目录。"""
        self.plan()
        plan = json.loads(self.frozen.read_text())
        plan["slots"][0]["timeout_s"] += 1
        self.frozen.write_text(json.dumps(plan))
        self.assertIn("plan digest mismatch", self.call("run", self.frozen, ok=False))
        self.assertFalse(self.state.exists())

    def test_wrong_artifact_and_extension_drift(self):
        """默认允许扩展小改动并写入漂移审计事件，--strict-plugins 与主版本不兼容则拒绝；不符产物仍记未启动。"""
        self.plan(sha="0" * 64)
        original = self.plugin.read_bytes()
        self.plugin.write_bytes(original + b"\n# harmless comment edit\n")
        # Strict mode refuses byte drift.
        strict_cmd = [*self.command, "--strict-plugins", "run", str(self.frozen)]
        strict_run = subprocess.run(strict_cmd, capture_output=True, text=True, timeout=20)
        self.assertNotEqual(strict_run.returncode, 0)
        self.assertIn("extension changed", strict_run.stderr)
        # Incompatible major version is always refused.
        self.plugin.write_text(original.decode().replace('EXTENSION_VERSION = "2.0.0"', 'EXTENSION_VERSION = "3.0.0"'))
        self.assertIn("incompatible extension major version", self.call("run", self.frozen, ok=False))
        # Default mode allows minor/comment drift, records audit event, and still catches wrong artifact.
        self.plugin.write_bytes(original + b"\n# harmless comment edit\n")
        self.assertEqual(self.call("run", self.frozen)["slots"], {"exhausted": 1})
        attempt, = self.export()
        events = [json.loads(line) for line in (self.out / "events.jsonl").read_text().splitlines()]
        self.assertIn("extension_drift", [e["kind"] for e in events])
        self.assertEqual(attempt["start_state"], "not_started")
        self.assertEqual(attempt["reason_code"], "preflight_mismatch")
        self.assertEqual(attempt["actual_artifact_sha256"], hashlib.sha256(b"xhyper-bench fixture\n").hexdigest())
        self.assertEqual((self.out / "metrics.jsonl").read_bytes(), b"")

    def add_hook(self, hook):
        """向当前测试的扩展副本追加 Python 源码，使特定阶段可以注入延迟或预设结果。

        Args:
            hook: 追加的钩子定义或初始化代码。在生成冻结计划前调用，保证记录修改后的扩展摘要。
        """
        with self.plugin.open("a") as dst:
            dst.write("\n" + hook)

    def add_device_preset(self):
        """给环境变量示例附加一项受检查点保护的文件设置。"""
        path = self.root / "device_mode"
        path.write_text("default")
        self.add_hook(f"""
from pathlib import Path
device_mode = Path({str(path)!r})
prepare_env = prepare

def prepare(slot, *, checkpoint):
    prepare_env(slot, checkpoint=checkpoint)
    checkpoint(dict(applied=dict(hw=dict(previous=device_mode.read_text(), applied="test"))))
    device_mode.write_text("test")

def restore(slot, applied):
    previous = applied["hw"]["previous"]
    if device_mode.read_text() == applied["hw"]["applied"]:
        device_mode.write_text(previous)
    check = dict(key="restore.hw", status="verified", value=device_mode.read_text() == previous)
    return dict(cleanup_state="verified", checks=[check])
""")

    def test_prepare_signature_is_checked_before_planning(self):
        marker = self.root / "prepared"
        self.add_hook(f"""
def prepare(slot):
    open({str(marker)!r}, "w").close()
""")
        error = self.call("plan", EXAMPLE / "plan.json", "--inventory", EXAMPLE / "inventory.json",
                          "--out", self.frozen, ok=False)
        self.assertIn("prepare(slot, *, checkpoint)", error)
        self.assertFalse(self.frozen.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(marker.exists())

    def test_calibration_mismatch_is_recorded_without_filtering_measurements(self):
        """让校准钩子主动报告条件冲突，确认原始 21 字节仍留在已完成结果中，报告标明其不具备比较资格。"""
        self.add_hook("def calibrate(slot):\n    return [{'key':'host.io_smoke', 'value':False,"
                      "'status':'mismatch'}]\n")
        self.plan()
        self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 1})
        self.export()
        row, = self.call("report", self.out)["plans"][0]["observations"]
        self.assertEqual(row["eligibility"], "ineligible")
        self.assertIn("host.io_smoke", row["exclusions"])
        self.assertEqual(row["value"], 21)

    def test_timeout_separate_from_setup(self):
        """让准备阶段持续超过用例的一秒时限，检查准备完成后的短用例仍能完成，验证两个时段独立计时。"""
        self.add_hook("import time\nbase_prepare = prepare\ndef prepare(slot, *, checkpoint):\n"
                      "    time.sleep(1.1)\n    base_prepare(slot, checkpoint=checkpoint)\n")
        self.plan(timeout=1)
        self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 1})

    def test_timeout_during_case(self):
        """让正式测量超过一秒时限，核对尝试确已启动并以 deadline 终止，且单次预算耗尽。"""
        self.add_hook("def exercise(op):\n    import time\n    time.sleep(30)\n")
        self.plan(timeout=1)
        self.assertEqual(self.call("run", self.frozen)["slots"], {"exhausted": 1})
        attempt, = self.export()
        self.assertEqual((attempt["observation_end"], attempt["start_state"]), ("deadline", "confirmed"))
        self.assertFalse(attempt["completed"])

    def test_resume_after_controller_killed(self):
        """控制端在第一格运行中途被强制终止，resume 在 Slot 边界终止残留子进程、还原预设文件并继续完成第二格。"""
        preset_file = self.root / "device_setting.txt"
        preset_file.write_text("default_val")
        calls = self.root / "calls"
        self.add_hook(
            "import time\nfrom pathlib import Path\n"
            f"PRESET = Path({str(preset_file)!r})\n"
            f"CALLS = Path({str(calls)!r})\n"
            "orig_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            "    orig_prepare(slot, checkpoint=checkpoint)\n"
            "    prev = PRESET.read_text()\n"
            "    checkpoint({'applied': {'device.setting': {'previous': prev, 'applied': 'tuned_val'}}})\n"
            "    PRESET.write_text('tuned_val')\n"
            "def restore(slot, applied):\n"
            "    info = applied.get('device.setting')\n"
            "    if info:\n"
            "        PRESET.write_text(info['previous'])\n"
            "    return dict(cleanup_state='verified', checks=[dict(key='restore.device.setting',\n"
            "                value=PRESET.read_text() == info['previous'], status='verified')])\n"
            "orig_exercise = exercise\n"
            "def exercise(op):\n"
            "    with CALLS.open('a') as f: f.write(op['slot']['slot_id'] + '\\n')\n"
            "    if op['slot']['slot_id'] == 's000001':\n"
            "        time.sleep(30)\n"
            "    return orig_exercise(op)\n"
        )
        self.plan(single=False)
        with subprocess.Popen([*self.command, "run", self.frozen], stdout=subprocess.PIPE) as controller:
            try:
                self.wait_for(calls.exists)
                self.assertEqual(preset_file.read_text(), "tuned_val")
            finally:
                controller.kill()
                controller.communicate(timeout=5)
        result = self.call("resume", self.pid)
        self.assertEqual(result["state"], "closed")
        self.assertEqual(result["slots"], {"exhausted": 1, "completed": 3})
        self.assertEqual(preset_file.read_text(), "default_val")
        attempts = self.export()
        self.assertEqual(attempts[0]["observation_end"], "interrupted")
        self.assertFalse(attempts[0]["completed"])
        self.assertEqual(attempts[0]["cleanup_state"], "verified")

    def test_best_effort_degraded_parameterized_instances_and_trend_cli(self):
        """验证 best_effort 软预设降级不中断执行、同用例多参数实例化以及 trend Markdown 命令行输出。"""
        self.add_hook(
            "orig_probe = probe\n"
            "def probe(slot):\n"
            "    res = orig_probe(slot)\n"
            "    res['facts']['host.tuning'] = 'fallback'\n"
            "    return res\n"
        )
        author = json.loads((EXAMPLE / "plan.json").read_text())
        del author["suite"]
        author["variants"] = {"one": author["variants"]["reference"]}
        author["blocks"] = [{"block_id": "b1", "variant_order": ["one"]}]
        author["cases"] = [
            {"instance_id": "read-x1", "case_id": "fixture.read", "case_version": 1, "parameters": {"repeat": 1}},
            {"instance_id": "read-x2", "case_id": "fixture.read", "case_version": 1, "parameters": {"repeat": 2}},
        ]
        inventory = json.loads((EXAMPLE / "inventory.json").read_text())
        (self.root / "author.json").write_text(json.dumps(author))
        (self.root / "inv.json").write_text(json.dumps(inventory))
        self.pid = self.call("plan", self.root / "author.json", "--inventory", self.root / "inv.json",
                             "--out", self.frozen)["plan_id"]
        self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 2})
        self.export()
        rep = self.call("report", self.out)["plans"][0]
        self.assertEqual([o["instance_id"] for o in rep["observations"]], ["read-x1", "read-x2"])
        self.assertEqual([o["value"] for o in rep["observations"]], [21, 42])
        self.assertTrue(all(o["eligibility"] == "eligible" for o in rep["observations"]))
        md_run = subprocess.run(
            [*self.command, "trend", str(self.out), "--format", "markdown"],
            capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(md_run.returncode, 0, md_run.stderr)
        self.assertIn("read-x1 / payload.bytes", md_run.stdout)
        self.assertIn("read-x2 / payload.bytes", md_run.stdout)

    def test_local_adapter_delayed_cleanup_recovery_and_third_party_env_partial(self):
        """LocalAdapter 首轮清理返回 held_unknown 后 resume 须无证据冲突完成，第三方改写环境变量须标 partial。"""
        self.add_device_preset()
        marker = self.root / "restore_calls"
        self.add_hook(
            "from pathlib import Path\n"
            f"MARKER = Path({str(marker)!r})\n"
            "restore_device = restore\n"
            "def restore(slot, applied):\n"
            "    n = int(MARKER.read_text()) if MARKER.exists() else 0\n"
            "    MARKER.write_text(str(n + 1))\n"
            "    if n == 0:\n"
            "        return {'cleanup_state': 'held_unknown', 'checks': []}\n"
            "    return restore_device(slot, applied)\n"
        )
        self.plan()
        first = self.call("run", self.frozen)
        self.assertEqual(first["state"], "draining")
        self.assertEqual(first["slots"], {"held_unknown": 1})
        resumed = self.call("resume", self.pid)
        self.assertEqual(resumed["state"], "closed")
        self.assertEqual(resumed["slots"], {"completed": 1})
        attempt, = self.export()
        self.assertEqual(attempt["cleanup_state"], "verified")

        # Separate plan: third-party modifies applied env var inside calibrate -> cleanup_state=partial without overwriting.
        self.frozen = self.root / "frozen_partial.json"
        self.out = self.root / "export_partial"
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.add_device_preset()
        env_after = self.root / "env_after"
        self.add_hook(
            "import os\nfrom pathlib import Path\n"
            f"ENV_AFTER = Path({str(env_after)!r})\n"
            "orig_cal = calibrate\n"
            "def calibrate(slot):\n"
            "    os.environ['XHYPER_FIXTURE_MODE'] = 'third_party'\n"
            "    return orig_cal(slot)\n"
            "orig_restore = restore\n"
            "def restore(slot, applied):\n"
            "    ENV_AFTER.write_text(os.environ.get('XHYPER_FIXTURE_MODE', ''))\n"
            "    return orig_restore(slot, applied)\n"
        )
        self.plan()
        self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 1})
        attempt2, = self.export()
        self.assertEqual(attempt2["cleanup_state"], "partial")
        self.assertEqual(env_after.read_text(), "third_party")

    def test_local_adapter_apply_preset_exception_restores_env_and_file_without_leak(self):
        """prepare 后 calibrate 抛异常时 WAL 须还原环境与文件；prepare 中途崩溃无 restore 确认则保持 held_unknown。"""
        preset_file = self.root / "tuned.cfg"
        preset_file.write_text("orig")
        env_check = self.root / "env_check"
        self.add_hook(
            "import os\nfrom pathlib import Path\n"
            f"PF = Path({str(preset_file)!r})\n"
            f"EC = Path({str(env_check)!r})\n"
            "orig_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            "    orig_prepare(slot, checkpoint=checkpoint)\n"
            "    prev = PF.read_text()\n"
            "    checkpoint({'applied': {'file': {'previous': prev, 'applied': 'tuned'}}})\n"
            "    PF.write_text('tuned')\n"
            "def calibrate(slot):\n"
            "    raise RuntimeError('calibrate boom')\n"
            "def restore(slot, applied):\n"
            "    if 'file' in applied:\n"
            "        PF.write_text(applied['file']['previous'])\n"
            "    EC.write_text(str(os.environ.get('XHYPER_FIXTURE_MODE')))\n"
            "    return dict(cleanup_state='verified', checks=[dict(key='restore.file',\n"
            "                value=PF.read_text() == applied['file']['previous'], status='verified')])\n"
        )
        self.plan()
        res = self.call("run", self.frozen)
        self.assertEqual(res["slots"], {"exhausted": 1})
        self.assertEqual(preset_file.read_text(), "orig")
        self.assertEqual(env_check.read_text(), "None")
        attempt, = self.export()
        self.assertEqual(attempt["reason_code"], "apply_preset_error")
        self.assertEqual(attempt["cleanup_state"], "verified")

        # Mid-prepare crash without restore confirmation holds held_unknown (never releases lock as not_needed).
        self.frozen = self.root / "frozen_midcrash.json"
        self.out = self.root / "export_midcrash"
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.add_hook(
            "def prepare(slot, *, checkpoint):\n"
            "    os.environ['XHYPER_FIXTURE_MODE'] = 'dirty'\n"
            "    raise RuntimeError('prepare crashed midway')\n"
            "def restore(slot, applied):\n"
            "    return {'cleanup_state': 'not_needed', 'checks': []}\n"
        )
        self.plan()
        res2 = self.call("run", self.frozen)
        self.assertEqual(res2["slots"], {"held_unknown": 1})

    def test_local_adapter_prepare_timeout_and_worker_strict_sha_enforcement(self):
        """prepare_timeout_s 须真正拦截慢 prepare 且未确认清理保锁/resume 验证后可恢复；中途篡改插件须被 worker 拦截。"""
        restore_flag = self.root / "restore_verify"
        src = (EXAMPLE / "plugin.py").read_text().replace(
            "LocalAdapter(state_root, __file__)",
            "LocalAdapter(state_root, __file__, prepare_timeout_s=0.3)",
        )
        src += (
            "\nimport time\nfrom pathlib import Path\n"
            f"RFLAG = Path({str(restore_flag)!r})\n"
            "def prepare(slot, *, checkpoint):\n    time.sleep(5)\n"
            "def restore(slot, applied):\n"
            "    if not RFLAG.exists():\n"
            "        RFLAG.write_text('1')\n"
            "        return {'cleanup_state': 'not_needed', 'checks': []}\n"
            "    return {'cleanup_state': 'verified', 'checks': [{'key': 'manual.ok', 'value': True, 'status': 'verified'}]}\n"
        )
        self.plugin.write_text(src)
        self.plan()
        started = time.monotonic()
        res = self.call("run", self.frozen)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 4.0)
        self.assertEqual(res["slots"], {"held_unknown": 1})
        # Resume invokes restore(slot, applied) even when prepare was incomplete and unblocks once verified!
        resumed = self.call("resume", self.pid)
        self.assertEqual(resumed["state"], "closed")
        self.assertEqual(resumed["slots"], {"exhausted": 1})
        attempt, = self.export()
        self.assertEqual(attempt["reason_code"], "apply_preset_error")
        self.assertEqual(attempt["cleanup_state"], "verified")

        # Worker strict SHA enforcement: tamper plugin on disk inside prepare (after registration, before worker).
        self.frozen = self.root / "frozen_tamper.json"
        self.out = self.root / "export_tamper"
        self.state = self.root / "state_tamper"
        self.command = [sys.executable, "-m", "xhyper_bench", "--state-root", str(self.state),
                        "--plugin", str(self.plugin)]
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.add_hook(
            "from pathlib import Path\n"
            "orig_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            "    orig_prepare(slot, checkpoint=checkpoint)\n"
            f"    p = Path({str(self.plugin)!r})\n"
            "    p.write_text(p.read_text() + '\\n# mid-run tamper\\n')\n"
        )
        self.plan()
        res_tamper = self.call("run", self.frozen)
        self.assertEqual(res_tamper["slots"], {"exhausted": 1})
        attempt_t, = self.export()
        self.assertFalse(attempt_t["completed"])
        self.assertEqual(attempt_t["reason_code"], "worker_error")

    def test_worker_rejects_dependency_change_after_registration(self):
        """注册时锁定入口和依赖。准备阶段以后发生的漂移必须在工作进程内拦截。"""
        helper = self.root / "helper.py"
        helper.write_text("VERSION = 1")
        started = self.root / "started"
        self.add_hook(
            "from pathlib import Path\n"
            "EXTENSION_DEPENDENCIES = ['helper.py']\n"
            "original_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            f"    Path({str(helper)!r}).write_text('VERSION = 2')\n"
            "    return original_prepare(slot, checkpoint=checkpoint)\n"
            "def exercise(op):\n"
            f"    Path({str(started)!r}).touch()\n"
            "    return dict(completed=True, metrics=[])\n"
        )
        self.plan()
        self.assertEqual(self.call("run", self.frozen)["slots"], {"exhausted": 1})
        self.assertFalse(started.exists())
        attempt, = self.export()
        self.assertEqual(attempt["reason_code"], "worker_error")

    def test_fixture_does_not_publish_inherited_environment(self):
        """冻结值之外的环境前值不能出现在只读检查、账本或导出中。"""
        sentinel = "SYNTHETIC_INHERITED_VALUE"
        with mock.patch.dict(os.environ, {"XHYPER_FIXTURE_MODE": sentinel}):
            self.plan()
            self.assertNotIn(sentinel, json.dumps(self.call("inspect", self.frozen)))
            self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 1})
        self.export()
        for path in [self.state / "state.sqlite3", *self.out.rglob("*")]:
            if path.is_file():
                self.assertNotIn(sentinel.encode(), path.read_bytes(), str(path))
        self.assertNotIn(sentinel, json.dumps(self.call("report", self.out)))
        self.assertNotIn(sentinel, json.dumps(self.call("trend", self.out)))

    def test_cli_inventory_passthrough_closed_drift_idempotency_and_extension_guards(self):
        """验证 inspect/run/resume --inventory 透传、host_boot_id 透传、已关闭计划漂移幂等以及扩展名/版本拦截。"""
        seen_inv = self.root / "seen_inventory.jsonl"
        src = (EXAMPLE / "plugin.py").read_text().replace(
            "def register(registry, *, state_root):",
            "def register(registry, *, state_root, inventory=None):\n"
            f"    with open({str(seen_inv)!r}, 'a', encoding='utf-8') as _f:\n"
            "        _f.write(('present' if isinstance(inventory, dict) else 'none') + '\\n')",
        )
        src += (
            "\norig_probe = probe\n"
            "def probe(slot):\n"
            "    res = orig_probe(slot)\n"
            "    res['host_boot_id'] = 'boot-cli-7'\n"
            "    return res\n"
        )
        self.plugin.write_text(src)
        self.plan()
        inv_path = self.root / "inventory"
        self.call("inspect", self.frozen, "--inventory", inv_path)
        ran = self.call("run", self.frozen, "--inventory", inv_path)
        self.assertEqual(ran["state"], "closed")
        attempt, = self.export()
        self.assertEqual(attempt["host_boot_id"], "boot-cli-7")

        # Edit plugin (minor drift) and resume the already-closed plan: revision must NOT increment.
        drifted = self.plugin.read_text() + "\n# post-close comment\n"
        self.plugin.write_text(drifted)
        resumed = self.call("resume", self.pid, "--inventory", inv_path)
        self.assertEqual(resumed["revision"], ran["revision"])
        self.assertEqual(seen_inv.read_text().splitlines(), ["present", "present", "present", "present"])

        # Removing EXTENSION_VERSION or changing EXTENSION_NAME must be rejected.
        self.plugin.write_text(src.replace('EXTENSION_VERSION = "2.0.0"', 'EXTENSION_VERSION = None'))
        self.assertIn("extension version removed", self.call("inspect", self.frozen, ok=False))
        self.plugin.write_text(src.replace('EXTENSION_NAME = "xhyper-bench-local-fixture"', 'EXTENSION_NAME = "other"'))
        self.assertIn("extension name mismatch", self.call("inspect", self.frozen, ok=False))
        self.plugin.write_text(src.replace('EXTENSION_VERSION = "2.0.0"', 'EXTENSION_VERSION = "v2.0.0"'))
        self.assertIn("invalid EXTENSION_VERSION", self.call("inspect", self.frozen, ok=False))

    def test_wal_before_prepare_hard_exit_restores_or_holds_unknown(self):
        """prepare 写入设备文件后直接 os._exit(37) 绕过 finally，resume 必须还原文件或保持 held_unknown，绝不返回 not_needed。"""
        # Subcase A: plugin defines restore -> resume sees WAL prepare_entered=True, prepare_completed=False and restores file.
        device_file = self.root / "device_preset.cfg"
        device_file.write_text("original_device_state")
        crash_once = self.root / "crash_once"
        self.add_hook(
            "import os\nfrom pathlib import Path\n"
            f"DEV = Path({str(device_file)!r})\n"
            f"CRASH = Path({str(crash_once)!r})\n"
            "orig_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            "    if not CRASH.exists():\n"
            "        CRASH.write_text('1')\n"
            "        checkpoint(dict(applied=dict(dev=dict(previous=DEV.read_text(), applied='dirty_device_state'))))\n"
            "        DEV.write_text('dirty_device_state')\n"
            "        os._exit(37)\n"
            "    return orig_prepare(slot, checkpoint=checkpoint)\n"
            "def restore(slot, applied):\n"
            "    DEV.write_text(applied['dev']['previous'])\n"
            "    return {'cleanup_state': 'verified', 'checks': [{'key': 'restore.dev', 'value': 'restored', 'status': 'verified'}]}\n"
        )
        self.plan()
        crashed = subprocess.run([*self.command, "run", str(self.frozen)], capture_output=True, text=True, timeout=20)
        self.assertEqual(crashed.returncode, 37)
        self.assertEqual(device_file.read_text(), "dirty_device_state")

        resumed = self.call("resume", self.pid)
        self.assertEqual(resumed["state"], "closed")
        self.assertEqual(resumed["slots"], {"exhausted": 1})
        self.assertEqual(device_file.read_text(), "original_device_state")
        attempt, = self.export()
        self.assertEqual(attempt["observation_end"], "interrupted")
        self.assertEqual(attempt["cleanup_state"], "verified")

        # Subcase B: plugin has NO restore hook -> resume must hold held_unknown, never unlock dirty file as not_needed.
        self.frozen = self.root / "frozen_hardexit_norestore.json"
        self.out = self.root / "export_hardexit_norestore"
        self.state = self.root / "state_hardexit_norestore"
        self.command = [sys.executable, "-m", "xhyper_bench", "--state-root", str(self.state),
                        "--plugin", str(self.plugin)]
        device_file2 = self.root / "device_preset2.cfg"
        device_file2.write_text("original_2")
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.add_hook(
            "import os\nfrom pathlib import Path\n"
            f"DEV2 = Path({str(device_file2)!r})\n"
            "def prepare(slot, *, checkpoint):\n"
            "    checkpoint(dict(applied=dict(dev=dict(previous=DEV2.read_text(), applied='dirty_2'))))\n"
            "    DEV2.write_text('dirty_2')\n"
            "    os._exit(37)\n"
        )
        self.plan()
        crashed2 = subprocess.run([*self.command, "run", str(self.frozen)], capture_output=True, text=True, timeout=20)
        self.assertEqual(crashed2.returncode, 37)
        self.assertEqual(device_file2.read_text(), "dirty_2")

        resumed2 = self.call("resume", self.pid)
        self.assertEqual(resumed2["state"], "draining")
        self.assertEqual(resumed2["slots"], {"held_unknown": 1})

    def test_private_env_never_leaks_to_exports_or_reports_and_restores_cleanly(self):
        """prepare 修改敏感环境变量后，原始/新值/第三方改写值绝不进入导出表、原始证据或报告，且本机环境变量正确还原。"""
        secrets = ("SYNTHETIC_OLD_VALUE", "SYNTHETIC_NEW_VALUE", "SYNTHETIC_THIRD_VALUE")

        def _assert_no_secret_leaked(export_dir, report_obj):
            report_text = json.dumps(report_obj, ensure_ascii=False)
            for secret in secrets:
                self.assertNotIn(secret, report_text)
            for path in export_dir.rglob("*"):
                if path.is_file():
                    text = path.read_bytes().decode("utf-8", errors="replace")
                    for secret in secrets:
                        self.assertNotIn(secret, text, f"secret {secret} leaked in {path}")
                    self.assertNotIn('"env_changes"', text, f"env_changes leaked in {path}")

        # Case 1: clean env restore + worker receives env_overrides from 0o600 private_env.json.
        self.add_device_preset()
        env_in_worker = self.root / "env_in_worker"
        env_in_restore = self.root / "env_in_restore"
        self.add_hook(
            "import os\nfrom pathlib import Path\n"
            f"ENV_WORKER = Path({str(env_in_worker)!r})\n"
            f"ENV_RESTORE = Path({str(env_in_restore)!r})\n"
            "orig_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            "    orig_prepare(slot, checkpoint=checkpoint)\n"
            "    os.environ['BENCH_FAKE_KEY'] = 'SYNTHETIC_NEW_VALUE'\n"
            "orig_exercise = exercise\n"
            "def exercise(op):\n"
            "    ENV_WORKER.write_text(os.environ.get('BENCH_FAKE_KEY', ''))\n"
            "    return orig_exercise(op)\n"
            "orig_restore = restore\n"
            "def restore(slot, applied):\n"
            "    ENV_RESTORE.write_text(os.environ.get('BENCH_FAKE_KEY', ''))\n"
            "    return orig_restore(slot, applied)\n"
        )
        self.plan()
        sub_env = {**os.environ, "BENCH_FAKE_KEY": "SYNTHETIC_OLD_VALUE"}
        ran = subprocess.run([*self.command, "run", str(self.frozen)], capture_output=True, text=True, timeout=20, env=sub_env)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        self.assertEqual(json.loads(ran.stdout)["slots"], {"completed": 1})
        self.assertEqual(env_in_worker.read_text(), "SYNTHETIC_NEW_VALUE")
        self.assertEqual(env_in_restore.read_text(), "SYNTHETIC_OLD_VALUE")

        private_files = list((self.state / "receivers").rglob("private_env.json"))
        self.assertEqual(len(private_files), 1)
        self.assertEqual(stat.S_IMODE(private_files[0].stat().st_mode), 0o600)

        self.export()
        report = self.call("report", self.out)
        _assert_no_secret_leaked(self.out, report)
        checks = [json.loads(line) for line in (self.out / "checks.jsonl").read_text().splitlines()]
        env_rows = [c for c in checks if c["key"] == "restore.env.BENCH_FAKE_KEY"]
        self.assertEqual(len(env_rows), 1)
        self.assertEqual((env_rows[0]["value"], env_rows[0]["status"], env_rows[0]["window"]),
                         ("restored", "verified", "restore"))

        # Case 2: third-party edits env var -> partial without overwriting, and third-party value does not leak.
        self.frozen = self.root / "frozen_env_third.json"
        self.out = self.root / "export_env_third"
        self.state = self.root / "state_env_third"
        self.command = [sys.executable, "-m", "xhyper_bench", "--state-root", str(self.state),
                        "--plugin", str(self.plugin)]
        env_after_third = self.root / "env_after_third"
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.add_device_preset()
        self.add_hook(
            "import os\nfrom pathlib import Path\n"
            f"ENV_THIRD = Path({str(env_after_third)!r})\n"
            "orig_prepare = prepare\n"
            "def prepare(slot, *, checkpoint):\n"
            "    orig_prepare(slot, checkpoint=checkpoint)\n"
            "    os.environ['BENCH_FAKE_KEY'] = 'SYNTHETIC_NEW_VALUE'\n"
            "orig_cal = calibrate\n"
            "def calibrate(slot):\n"
            "    os.environ['BENCH_FAKE_KEY'] = 'SYNTHETIC_THIRD_VALUE'\n"
            "    return orig_cal(slot)\n"
            "orig_restore = restore\n"
            "def restore(slot, applied):\n"
            "    ENV_THIRD.write_text(os.environ.get('BENCH_FAKE_KEY', ''))\n"
            "    return orig_restore(slot, applied)\n"
        )
        self.plan()
        ran2 = subprocess.run([*self.command, "run", str(self.frozen)], capture_output=True, text=True, timeout=20, env=sub_env)
        self.assertEqual(ran2.returncode, 0, ran2.stderr)
        self.assertEqual(env_after_third.read_text(), "SYNTHETIC_THIRD_VALUE")
        attempt2, = self.export()
        self.assertEqual(attempt2["cleanup_state"], "partial")
        report2 = self.call("report", self.out)
        _assert_no_secret_leaked(self.out, report2)
        checks2 = [json.loads(line) for line in (self.out / "checks.jsonl").read_text().splitlines()]
        env_rows2 = [c for c in checks2 if c["key"] == "restore.env.BENCH_FAKE_KEY"]
        self.assertEqual(len(env_rows2), 1)
        self.assertEqual((env_rows2[0]["value"], env_rows2[0]["status"], env_rows2[0]["window"]),
                         ("third_party_modified", "mismatch", "restore"))

    def test_nonempty_applied_without_restore_hook_and_failed_restore_check(self):
        """非空 applied 缺少 restore 钩子时须返回 held_unknown；restore 检查行含 fail/mismatch 时不得返回 verified。"""
        # Subcase A: non-empty applied with no restore hook -> held_unknown even though worker exited cleanly.
        self.add_device_preset()
        self.add_hook("del restore\n")
        self.plan()
        ran = self.call("run", self.frozen)
        self.assertEqual(ran["state"], "draining")
        self.assertEqual(ran["slots"], {"held_unknown": 1})
        attempt, = self.export()
        self.assertEqual(attempt["cleanup_state"], "held_unknown")

        # Subcase B: restore returns verified but includes a check with status='fail' -> must NOT return verified.
        self.frozen = self.root / "frozen_failcheck.json"
        self.out = self.root / "export_failcheck"
        self.state = self.root / "state_failcheck"
        self.command = [sys.executable, "-m", "xhyper_bench", "--state-root", str(self.state),
                        "--plugin", str(self.plugin)]
        self.plugin.write_bytes((EXAMPLE / "plugin.py").read_bytes())
        self.add_device_preset()
        self.add_hook(
            "def restore(slot, applied):\n"
            "    return {'cleanup_state': 'verified', 'checks': [{'key': 'restore.hw', 'value': False, 'status': 'fail'}]}\n"
        )
        self.plan()
        ran2 = self.call("run", self.frozen)
        self.assertEqual(ran2["state"], "closed")
        attempt2, = self.export()
        self.assertNotEqual(attempt2["cleanup_state"], "verified")
        self.assertEqual(attempt2["cleanup_state"], "partial")

    def test_kill_recorded_worker_unreadable_proc_returns_held_unknown(self):
        """/proc 枚举或 stat 读取遇到 PermissionError 时，kill_recorded_worker 必须返回 held_unknown 而非 verified。"""
        from xhyper_bench.files import encoded, publish
        from xhyper_bench.local.supervisor import kill_recorded_worker

        op_dir = self.root / "proc_perm_op"
        op_dir.mkdir(parents=True, exist_ok=True)
        # Use a guaranteed-unused high PID with valid start_ticks so leader stat is ENOENT,
        # forcing _pgid_live_members -> os.listdir("/proc") to decide.
        publish(op_dir / "worker.json", encoded({"pid": 99999999, "pgid": 99999999, "start_ticks": 12345}))

        with mock.patch("xhyper_bench.local.supervisor.os.listdir", side_effect=PermissionError(13, "denied")):
            self.assertEqual(kill_recorded_worker(op_dir), "held_unknown")

        # PermissionError reading /proc/<pid>/stat itself must also return held_unknown.
        orig_read_text = Path.read_text

        def _deny_proc_stat(path_self, *args, **kwargs):
            if str(path_self) == "/proc/99999999/stat":
                raise PermissionError(13, "denied")
            return orig_read_text(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", _deny_proc_stat):
            self.assertEqual(kill_recorded_worker(op_dir), "held_unknown")

        # When kill_recorded_worker returns held_unknown, LocalAdapter.cleanup_and_restore
        # must NOT attach stdout/stderr (worker_exited is False).
        from xhyper_bench.local import LocalAdapter
        import uuid

        op_id = str(uuid.uuid4())
        adapter = LocalAdapter(self.state, self.plugin)
        rec_dir = self.state / "receivers" / op_id
        rec_dir.mkdir(parents=True, exist_ok=True)
        publish(rec_dir / "worker.json", encoded({"pid": 99999999, "pgid": 99999999, "start_ticks": 12345}))
        (rec_dir / "stdout").write_bytes(b"still-writing")
        (rec_dir / "stderr").write_bytes(b"err-writing")
        with mock.patch("xhyper_bench.local.supervisor.os.listdir", side_effect=PermissionError(13, "denied")):
            out = adapter.cleanup_and_restore({"operation_id": op_id, "slot": {}}, {}, None)
        self.assertEqual(out["cleanup_state"], "held_unknown")
        self.assertNotIn("stdout", out["evidence"])
        self.assertNotIn("stderr", out["evidence"])

    def wait_for(self, predicate):
        """轮询接收端标志，保证中断或恢复动作发生在测试指定的阶段。

        Args:
            predicate: 无参可调用对象，返回真值表示标志已出现。

        Raises:
            AssertionError: 单调时钟经过约五秒仍未观察到该标志。
        """
        limit = time.monotonic() + 5
        while not predicate():
            if time.monotonic() > limit:
                self.fail("timed out waiting for local receiver")
            time.sleep(.02)


if __name__ == "__main__":
    unittest.main()
