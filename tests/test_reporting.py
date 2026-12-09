"""使用可控快照验证离线报告的比较口径、覆盖率和证据完整性。

测试在临时目录写入可检查的原始回执，经过正式导出及读取流程再断言统计量。
点值、区间、缺失条件和冲突文件都对应显式的输入样本。
"""
import copy
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from xhyper_bench.export import TABLES, export_snapshot, read_snapshot
from xhyper_bench.reporting import report


class ReportingTest(unittest.TestCase):
    """构造多变体计划、尝试与磁盘证据，观察导出器和离线报告器对同一份资料的解释。

    Attributes:
        temp: 测试结束时清理的临时目录对象。
        root: 导出包与原始数据共用的测试根路径。
        raw: 存放源证据和已发布快照修订的目录。
        snap: 含冻结计划、各明细表和修订号的可修改快照。
    """
    def setUp(self):
        """初始化空表与第 1 修订的配对计划，并声明条件 worker.mode 必须匹配。"""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.raw = self.root / "raw"
        self.snap = {key: [] for key in TABLES}
        self.snap.update(revision=1, state="running", plan={
            "plan_id": "experiment", "scenario": "fixture", "pairing": "paired", "variants": {},
            "condition_policy": {"worker.mode": "must_match"}, "analysis_set": "primary", "slots": [],
        })

    def slot(self, variant, block, target="machine"):
        """把一格延迟测量加入冻结计划及带状态的快照格表。

        Args:
            variant: 变体名，同时用来生成该变体的确定性产物标识。
            block: 配对或调度区组标识。
            target: 预期目标标识，默认 machine。

        Returns:
            新格的描述字典，后续 attempt 用它关联实际目标、产物和单位为 ms 的指标。
        """
        sid = str(len(self.snap["slots"]) + 1)
        artifact = {"sha256": hashlib.sha256(variant.encode()).hexdigest()}
        self.snap["plan"]["variants"][variant] = {"artifact": artifact}
        row = {"slot_id": sid, "block_id": block, "case_id": "test", "case_version": 1, "roles": ["worker"],
               "variant_id": variant, "target_id": target, "artifact": artifact, "parameters": {},
               "metrics": {"latency": {"unit": "ms", "metric_version": 1, "ratio_scale": True}}}
        self.snap["slots"].append({**row, "state": "pending"})
        self.snap["plan"]["slots"].append(copy.deepcopy(row))
        return row

    def attempt(self, slot, value=None, *, completed=True, condition="same", authorized=True):
        """生成一条尝试及其检查和原始证据，根据给定值选择是否写入指标。

        Args:
            slot: 由 slot 建立的格描述。
            value: 点值，或用二元组给出的区间上下界。为 None 时本次尝试无指标行。
            completed: 完成时记录 endpoint，未完成时记录 deadline。
            condition: 作为 worker.mode 的实测值，与原始回执一同归档。
            authorized: 是否将本次尝试标记为已授权。

        Returns:
            已加入快照的尝试字典，允许调用方覆盖实测身份等字段以模拟异常。
        """
        prior = [a for a in self.snap["attempts"] if a["slot_id"] == slot["slot_id"]]
        aid = f"a{len(self.snap['attempts']) + 1}"
        attempt = dict(attempt_id=aid, slot_id=slot["slot_id"], attempt_no=len(prior) + 1,
                       retry_of=prior[-1]["attempt_id"] if prior else None, actual_target_id=slot["target_id"],
                       actual_artifact_sha256=slot["artifact"]["sha256"], completed=completed,
                       state="recorded", authorized=authorized, observation_end="endpoint" if completed else "deadline")
        self.snap["attempts"].append(attempt)
        relative = f"attempts/{aid}/raw/receipt.json"
        raw = json.dumps([value, condition]).encode()
        path = self.raw / relative
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
        self.snap["evidence"].append(dict(attempt_id=aid, path=relative, sha256=hashlib.sha256(raw).hexdigest(),
                                          size=len(raw)))
        evidence = dict(attempt_id=aid, evidence_refs=[relative])
        self.snap["checks"].append(dict(evidence, key="worker.mode", value=condition))
        if value is not None:
            kind = "interval" if isinstance(value, tuple) else "point"
            self.snap["metrics"].append(dict(evidence, metric_id="latency", metric_version=1, unit="ms",
                                             coverage="complete", reason_code="receipt", observation_kind=kind,
                                             value=value if kind == "point" else None,
                                             lower=value[0] if kind == "interval" else None,
                                             upper=value[1] if kind == "interval" else None))
        return attempt

    def save(self, name="export"):
        """将当前快照和原始档案正式导出到测试目录下的指定位置。

        Args:
            name: 相对测试根目录的导出目录名。

        Returns:
            export_snapshot 返回的目标目录 Path。
        """
        return export_snapshot(self.snap, self.raw, self.root / name)

    def result(self, reference=None):
        """导出当前快照后立即用正式离线接口生成单计划报告。

        Args:
            reference: 可选的参考变体标识，传给 report。

        Returns:
            报告的第一份计划结果，包括覆盖率、观测行和比较分组。
        """
        return report([self.save()], reference)["plans"][0]

    def test_candidate_specific_pairs_and_no_request_pseudoreplication(self):
        """让 A、C 分别只在一个区组内遇到参考 B，并在同一尝试重复一条观测。

        核验两者只使用与 B 共有的区组，差值分别为 -1 和 1。重复观测应保持原先的独立单元数，
        单个目标无法给出中位数的 95% 区间。
        """
        for variant, block, value in (("A", "one", 100), ("B", "one", 101), ("C", "two", 11), ("B", "two", 10)):
            self.attempt(self.slot(variant, block), value)
        self.snap["metrics"].append({**self.snap["metrics"][0], "observation_index": 1})
        group = self.result("B")["groups"][0]
        self.assertEqual(group["comparisons"]["A"]["difference"]["value"], -1)
        self.assertEqual(group["comparisons"]["C"]["difference"]["value"], 1)
        self.assertEqual(group["variants"]["B"]["independent_units"], 1)
        self.assertEqual(len(group["comparisons"]["A"]["pairs"]), 1)
        self.assertIsNone(group["comparisons"]["A"]["median_95pct_interval"])

    def test_retries_and_unstarted(self):
        """构造首试成功、超时后重试成功及完全未启动的格，分别核验三种覆盖率。

        完成计数和分母应为 1/6、5/9、5/6。首次的合法零点值应保留，重试上的 500 不进入首试中位数。
        """
        for block in range(5):
            slot = self.slot("A", str(block))
            self.attempt(slot, 0 if block == 0 else None, completed=block == 0)
            if block:
                self.attempt(slot, 500)
        self.slot("A", "unstarted")
        result = self.result()
        coverage = result["coverage"]
        for key, expected in (("first_attempt", (1, 6)), ("all_attempts", (5, 9)), ("after_retries", (5, 6))):
            self.assertEqual((coverage[key]["completed"], coverage[key]["denominator"]), expected)
        self.assertEqual(coverage["unstarted_slots"], 1)
        self.assertEqual(result["groups"][0]["variants"]["A"]["median"]["value"], 0)
        self.assertEqual(result["groups"][0]["variants"]["A"]["sample_blocks"], 1)

    def test_intervals_and_numerical_mismatch(self):
        """用同一区组的两个时间区间相减，验证结果保留测量上下界。

        候选 [130, 150] 相对参考 [100, 200] 的差值应为 [-70, 50]，相对百分比保持未知。
        """
        self.attempt(self.slot("A", "one"), (100, 200))
        self.attempt(self.slot("B", "one"), (130, 150))
        result = self.result("A")["groups"][0]["comparisons"]["B"]
        self.assertEqual(result["difference"], dict(kind="measurement_bounds", lower=-70, upper=50))
        self.assertIsNone(result["relative_percent"])

    def test_unknown_conflicting_and_wrong_artifact(self):
        """同时设置条件缺失、不同条件取值、错误产物和错误单位，检查每行的可比资格。

        不同但有证据的条件值可以各自有效并落入不同分组。五种输入均不会形成与参考值可计算的差值。
        """
        self.attempt(self.slot("A", "one"), 3)
        self.attempt(self.slot("B", "one"), 400, condition=None)
        self.attempt(self.slot("C", "one"), 400, condition="other mode")
        self.attempt(self.slot("D", "one"), 400)["actual_artifact_sha256"] = "wrong"
        self.attempt(self.slot("E", "one"), 400)
        self.snap["metrics"][-1]["unit"] = "s"
        plan = self.result("A")
        self.assertEqual([r["eligibility"] for r in plan["observations"]],
                         ["eligible", "undetermined", "eligible", "ineligible", "ineligible"])
        self.assertTrue(all(c["difference"] is None for group in plan["groups"]
                            for c in group["comparisons"].values()))

    def test_independent_target_overlap(self):
        """在独立模式下重复测量同一目标，并将另一个候选安排到参考组已使用的目标。

        目标互异的 B 按两个独立目标计算出差值 5.5。与参考实际目标重叠的 C 不给出独立组比较值。
        """
        self.snap["plan"]["pairing"] = "independent"
        for block, target, a, b in (("one", "1", 1, 2), ("two", "1", 1, 2), ("three", "2", 100, 110)):
            self.attempt(self.slot("A", block, "target-" + target), a)
            self.attempt(self.slot("B", block, "another-" + target), b)
        self.attempt(self.slot("C", "one", "target-1"), 100)
        comparisons = self.result("A")["groups"][0]["comparisons"]
        self.assertEqual(comparisons["B"]["difference"]["value"], 5.5)
        self.assertEqual(comparisons["B"]["candidate_units"], 2)
        self.assertIsNone(comparisons["C"]["difference"])

    def test_verified_latest_duplicate_and_conflicting_revisions(self):
        """混合新旧修订和重复导出，检验修订选择、CURRENT 的单调性以及同修订冲突。

        报告只取最新修订。重发旧版仍可读取旧档，覆盖已有相异内容应失败，两个独立目录的同修订
        内容分歧也应在合并报告时被发现。
        """
        slot = self.slot("A", "one")
        first_version = copy.deepcopy(self.snap)
        (self.root / "export").mkdir()  # A caller may supply an empty output directory.
        older = self.save()
        self.snap["revision"] += 1
        self.attempt(slot, 19)
        newer = self.save("new")
        result = report([newer, older, newer])
        self.assertEqual(len(result["plans"]), 1)
        self.assertEqual(result["plans"][0]["revision"], 2)
        export_snapshot(first_version, self.raw, self.root / "older-copy")
        self.assertEqual((self.raw / "CURRENT").read_text().strip(), "2")
        self.assertEqual(read_snapshot(self.raw / "exports/1")["revision"], 1)
        self.snap["metrics"][0]["value"] = 20
        with self.assertRaisesRegex(ValueError, "conflicting existing"):
            self.save("new")
        # A separately recovered ledger can disagree at the same revision.
        fork = self.root / "fork"
        shutil.copytree(self.raw / "attempts", fork / "attempts")
        divergent = export_snapshot(self.snap, fork, self.root / "divergent")
        with self.assertRaisesRegex(ValueError, "conflicting snapshots"):
            report([newer, divergent])

    def test_corruption_and_path_escape(self):
        """修改已导出的证据字节，再以越过根目录的相对路径尝试导出。

        检查读取器能检出散列不符，写出器拒绝非法路径，且失败后不留下目标导出目录。
        """
        self.attempt(self.slot("A", "one"), 10)
        directory = self.save()
        (directory / self.snap["evidence"][0]["path"]).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "corrupted"):
            report([directory])
        self.snap["evidence"][0]["path"] = "../plan.json"
        with self.assertRaisesRegex(ValueError, "invalid relative"):
            self.save("escape")
        self.assertFalse((self.root / "escape").exists())

    def test_broken_links_and_unlisted_files(self):
        """在完整导出中增加未登记的文件，并在快照指标中指定不存在的事件序号。

        读取器应发现额外文件，写出器也应在发布前发现悬空的事件引用。
        """
        self.attempt(self.slot("A", "one"), 10)
        directory = self.save()
        (directory / "extra").write_text("unexpected")
        with self.assertRaisesRegex(ValueError, "unindexed"):
            read_snapshot(directory)
        self.snap["metrics"][0]["event_refs"] = [999]
        with self.assertRaisesRegex(ValueError, "event"):
            self.save("broken")

    def test_missing_facts_and_conflicting_source_remain_in_the_report(self):
        """并列构造冲突文件、右删失、竞争事件和未知观测，核查证据与样本计数。

        报告保留四行详情、右删失下界和冲突排除原因。该组用于中位数的样本区组数应为零。
        """
        self.attempt(self.slot("A", "one"), 22)
        original = self.snap["evidence"][0]
        alt = original["path"] + ".conflict"
        (self.raw / alt).write_bytes(b"changed")
        self.snap["evidence"].append(dict(original, path=alt, conflicts_with_path=original["path"],
                                          size=7, sha256=hashlib.sha256(b"changed").hexdigest()))
        for block, kind in enumerate(("right_censored", "competing_event", "unknown"), 2):
            self.attempt(self.slot("A", str(block)), 60, completed=False)
            self.snap["metrics"][-1].update(observation_kind=kind, value=None,
                                             lower=60 if kind == "right_censored" else None)
        result = self.result()
        self.assertEqual(result["groups"][0]["variants"]["A"]["sample_blocks"], 0)
        self.assertEqual(len(result["observations"]), 4)
        self.assertEqual(result["observations"][1]["lower"], 60)
        self.assertIn("conflicting_metric_evidence", result["observations"][0]["exclusions"])

    def test_reference_ambiguity_requires_plan_scope(self):
        """让两个计划中的参考名 A 对应不同产物，检验带计划范围的参考选择。

        仅提供 A 时返回 ambiguous_reference，提供 experiment/A 时只有对应计划选用 A。
        """
        self.attempt(self.slot("A", "one"), 11)
        first = self.save()
        shutil.copytree(self.raw / "attempts", self.root / "other-raw/attempts")
        self.snap["plan"]["plan_id"] = "other"
        self.snap["plan"]["variants"]["A"]["artifact"]["sha256"] = "b" * 64
        self.snap["plan"]["slots"][0]["artifact"]["sha256"] = "b" * 64
        second = export_snapshot(self.snap, self.root / "other-raw", self.root / "other")
        self.assertEqual(report([first, second], "A")["status"], "ambiguous_reference")
        result = report([first, second], "experiment/A")
        self.assertEqual([p["reference"] for p in result["plans"]], ["A", None])

    def test_independent_count_for_sign_interval(self):
        """在六个不同实际目标上测得配对差值 1 到 6，核验符号法区间。

        报告的中位差应为 3.5，95% 区间应为 [1, 6]。
        """
        for i in range(6):
            self.attempt(self.slot("A", str(i), str(i)), 10)
            self.attempt(self.slot("B", str(i), str(i)), 11 + i)
        effect = self.result("A")["groups"][0]["comparisons"]["B"]
        self.assertEqual(effect["median_95pct_interval"], [1, 6])
        self.assertEqual(effect["difference"]["value"], 3.5)

    def test_read_export_without_controller_or_publication_backend(self):
        """在新的解释器中屏蔽 SQLite 和快照发布模块，再从命令行读取已有导出物。

        离线命令应以 0 退出，标准输出应含原始数值 12。
        """
        self.attempt(self.slot("A", "one"), 12)
        path = self.save()
        # An offline reader can use a copied snapshot with neither the ledger
        # backend nor the export publisher available in its interpreter.
        code = (
            "import sys\n"
            "sys.modules['sqlite3'] = None\n"
            "sys.modules['xhyper_bench.export.publication'] = None\n"
            "from xhyper_bench.cli import main\n"
            "raise SystemExit(main())\n"
        )
        run = subprocess.run([sys.executable, "-c", code, "report", str(path)],
                             capture_output=True, text=True, timeout=10)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["plans"][0]["observations"][0]["value"], 12)

    def test_exported_point_can_omit_null_bounds(self):
        """从历史格式的导出点值行删除两个空上下界，验证该行仍可比较且数值为 12。"""
        self.attempt(self.slot("A", "one"), 12)
        del self.snap["metrics"][0]["lower"], self.snap["metrics"][0]["upper"]
        observation, = self.result()["observations"]
        self.assertEqual((observation["eligibility"], observation["value"]), ("eligible", 12))

    def test_bad_numeric_values_are_never_points(self):
        """把布尔值 False 传作点测量，验证离线报告按非法点值拒绝处理。"""
        self.attempt(self.slot("A", "one"), False)
        with self.assertRaisesRegex(ValueError, "invalid point"):
            self.result()
