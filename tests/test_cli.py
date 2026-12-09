"""以新 Python 子进程验证命令行、扩展加载及本地接收端之间的协作。

每项测试使用独立临时状态目录。测试可以改写本地扩展副本，制造配置漂移、超时和控制端中断，并从导出的实际结果核对执行事实。
"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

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
        """先修改插件字节检查扩展固定机制，再还原文件并核验不符的产物摘要被记录为未启动且没有指标。"""
        self.plan(sha="0" * 64)
        original = self.plugin.read_bytes()
        self.plugin.write_bytes(original + b"\n")
        self.assertIn("extension changed", self.call("run", self.frozen, ok=False))
        self.plugin.write_bytes(original)
        self.assertEqual(self.call("run", self.frozen)["slots"], {"exhausted": 1})
        attempt, = self.export()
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
        self.add_hook("import time\nbase_prepare = prepare\ndef prepare(slot):\n"
                      "    time.sleep(1.1)\n    base_prepare(slot)\n")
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
        """等工作进程记录调用后终止控制端，再放行接收端生成回执，确认恢复只登记一次尝试且负载只执行一次。"""
        calls = self.root / "calls"
        release = self.root / "release"
        self.add_hook("import time\nfrom pathlib import Path\noriginal = exercise\ndef exercise(op):\n"
                      f"    with Path({str(calls)!r}).open('a') as f: f.write('call\\n')\n"
                      f"    while not Path({str(release)!r}).exists(): time.sleep(.01)\n"
                      "    return original(op)\n")
        self.plan()
        with subprocess.Popen([*self.command, "run", self.frozen], stdout=subprocess.PIPE) as controller:
            try:
                self.wait_for(calls.exists)
            finally:
                controller.kill()
                controller.communicate(timeout=5)
                release.touch()
        self.wait_for(lambda: list((self.state / "receivers").glob("*/receipt.json")))
        result = self.call("resume", self.pid)
        self.assertEqual(result["slots"], {"completed": 1})
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(calls.read_text(), "call\n")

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
