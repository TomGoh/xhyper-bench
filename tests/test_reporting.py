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
from xhyper_bench.measurements import validate_values
from xhyper_bench.reporting import format_trend_markdown, report, trend
from xhyper_bench.reporting.observations import classify_observations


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

    def test_single_machine_paired_hierarchical_bootstrap_and_scope(self):
        """在单台工作机上做 6 轮配对区组，验证 block 级分层自助法 95% 区间、噪声地板与单机作用域标注。"""
        self.snap["plan"]["independent_unit"] = "block"
        for i, (ref_v, cand_v) in enumerate([(100, 110), (102, 113), (99, 108), (101, 112), (100, 111), (103, 115)]):
            self.attempt(self.slot("ref", f"r{i}", "worker-a"), ref_v)
            self.attempt(self.slot("cand", f"r{i}", "worker-a"), cand_v)
        group = self.result("ref")["groups"][0]
        comp = group["comparisons"]["cand"]
        self.assertEqual(comp["independent_unit"], "block")
        self.assertEqual(comp["independent_units"], 6)
        self.assertEqual(comp["distinct_targets"], 1)
        self.assertEqual(comp["inference_scope"], "within_machine")
        self.assertFalse(comp["device_confounded"])
        self.assertIsNotNone(comp["sign_95pct_interval"])
        self.assertIsNotNone(comp["bootstrap_95pct_interval"])
        self.assertIsNotNone(comp["relative_bootstrap_95pct_interval"])
        self.assertIsNone(comp["exploratory_bootstrap_interval"])
        self.assertIsNone(comp["nominal_coverage_warning"])
        self.assertEqual(comp["median_95pct_interval"], comp["sign_95pct_interval"])
        self.assertIsNotNone(comp["paired_diff_noise_floor"]["iqr"])
        lo, hi = comp["bootstrap_95pct_interval"]
        self.assertLessEqual(lo, comp["difference"]["value"])
        self.assertLessEqual(comp["difference"]["value"], hi)
        self.assertGreater(lo, 0)
        self.assertIsNotNone(group["variants"]["ref"]["noise_floor"]["iqr"])
        # Deterministic across repeated offline report invocations.
        self.assertEqual(comp["bootstrap_95pct_interval"],
                         self.result("ref")["groups"][0]["comparisons"]["cand"]["bootstrap_95pct_interval"])

    def test_two_machine_independent_bootstrap_and_device_confounded(self):
        """在两台固定机器的独立对照上各跑 5 轮区组，验证小样本探索区间、欠覆盖告警与板间硬件混淆提示。"""
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "block"
        for i, (a, b) in enumerate([(200, 240), (204, 245), (198, 238), (202, 242), (201, 244)]):
            self.attempt(self.slot("pkvm", f"r{i}", "pd-unit-a"), a)
            self.attempt(self.slot("xhyper", f"r{i}", "pd-unit-b"), b)
        comp = self.result("pkvm")["groups"][0]["comparisons"]["xhyper"]
        self.assertEqual(comp["candidate_targets"], 1)
        self.assertEqual(comp["reference_targets"], 1)
        self.assertEqual(comp["candidate_units"], 5)
        self.assertEqual(comp["reference_units"], 5)
        self.assertEqual(comp["inference_scope"], "within_device_pair_confounded")
        self.assertTrue(comp["device_confounded"])
        self.assertIsNone(comp["bootstrap_95pct_interval"])
        self.assertIsNone(comp["median_95pct_interval"])
        self.assertEqual(comp["nominal_coverage_warning"], "independent_small_sample_under_coverage")
        lo, hi = comp["exploratory_bootstrap_interval"]
        self.assertGreater(lo, 20)
        self.assertLess(hi, 60)

    def test_host_boot_independent_unit_and_soft_degraded_condition(self):
        """验证 host_boot 独立单元合并同次启动的重复，以及 best_effort 降级状态保留有效观测。"""
        self.snap["plan"]["independent_unit"] = "host_boot"
        self.snap["plan"]["condition_policy"] = {"worker.mode": "must_match"}
        for idx, (boot, val) in enumerate([("b1", 10), ("b1", 14), ("b2", 20), ("b3", 30)]):
            slot = self.slot("A", f"blk-{idx}", "board-1")
            slot["profiles"] = {"worker": {"settings": {
                "worker.mode": {"value": "optimal", "enforcement": "best_effort"},
            }}}
            self.snap["slots"][-1]["profiles"] = slot["profiles"]
            self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(slot["profiles"])
            att = self.attempt(slot, val, condition="fallback")
            att["host_boot_id"] = boot
            self.snap["checks"][-1]["status"] = "degraded"
        res = self.result()
        self.assertTrue(all(o["eligibility"] == "eligible" for o in res["observations"]))
        self.assertEqual(res["groups"][0]["variants"]["A"]["independent_units"], 3)
        self.assertEqual(res["groups"][0]["variants"]["A"]["median"]["value"], 20)

    def test_cross_plan_trend_and_markdown_output(self):
        """跨三份独立计划的快照按时间排序汇总趋势，计算相邻差值、参考差值并输出 Markdown 表格。"""
        exports = []
        for idx, (pid, ts, val) in enumerate([
            ("plan-001", "2026-12-01T10:00:00+00:00", 100),
            ("plan-002", "2026-12-02T10:00:00+00:00", 110),
            ("plan-003", "2026-12-03T10:00:00+00:00", 105),
        ]):
            raw = self.root / f"raw-{idx}"
            snap = {key: [] for key in TABLES}
            art = {"sha256": f"{idx + 1}" * 64, "commits": {"xhyper": f"{idx + 1}" * 40}}
            slot = {
                "slot_id": "s1", "block_id": "b1", "instance_id": "boot", "case_id": "boot",
                "case_version": 1, "roles": ["worker"], "variant_id": "main", "target_id": "w1",
                "artifact": art, "parameters": {},
                "metrics": {"latency": {"unit": "ms", "metric_version": 1, "direction": "lower", "ratio_scale": True}},
            }
            snap.update(
                revision=1, state="closed",
                plan={
                    "plan_id": pid, "scenario": "qemu", "pairing": "paired",
                    "independent_unit": "block", "variants": {"main": {"artifact": art}},
                    "condition_policy": {}, "analysis_set": "primary", "slots": [copy.deepcopy(slot)],
                },
                slots=[{**slot, "state": "completed"}],
                events=[{"plan_id": pid, "event_seq": 1, "kind": "frozen", "observed_at": ts}],
                attempts=[{
                    "attempt_id": "a1", "slot_id": "s1", "attempt_no": 1, "retry_of": None,
                    "actual_target_id": "w1", "actual_artifact_sha256": art["sha256"],
                    "completed": True, "state": "recorded", "authorized": True, "observation_end": "endpoint",
                }],
            )
            rel = "attempts/a1/raw/receipt.json"
            payload = json.dumps({"v": val}).encode()
            (raw / rel).parent.mkdir(parents=True)
            (raw / rel).write_bytes(payload)
            snap["evidence"].append({"attempt_id": "a1", "path": rel,
                                     "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)})
            snap["metrics"].append({
                "attempt_id": "a1", "evidence_refs": [rel], "metric_id": "latency", "metric_version": 1,
                "unit": "ms", "coverage": "complete", "reason_code": "ok", "observation_kind": "point",
                "value": val, "lower": None, "upper": None,
            })
            exports.append(export_snapshot(snap, raw, self.root / f"trend-{idx}"))

        tr = trend(exports, reference="plan-001/main")
        self.assertEqual(tr["plans_included"], ["plan-001", "plan-002", "plan-003"])
        points = tr["series"][0]["points"]
        self.assertEqual([p["median"]["value"] for p in points], [100, 110, 105])
        self.assertEqual([p["delta_vs_previous"] for p in points], [None, 10, -5])
        self.assertEqual([p["delta_vs_reference"] for p in points], [0, 10, 5])
        self.assertAlmostEqual(points[2]["relative_vs_reference_percent"], 5.0)
        md = format_trend_markdown(tr)
        self.assertIn("| `plan-003` |", md)
        self.assertIn("+5.00%", md)

    def _make_trend_export(
        self, name, pid, variants_spec, *, events=None, independent_unit="block",
        adapter="local", roles=None, case_sha256="c" * 64, instance_id="boot",
        parameters=None, direction="lower", ratio_scale=True,
    ):
        """构造单份用于趋势测试的完整导出快照。"""
        raw = self.root / f"raw-{name}"
        snap = {key: [] for key in TABLES}
        roles = roles or ["worker"]
        parameters = parameters or {}
        plan_variants = {}
        plan_slots = []
        slots = []
        attempts = []
        evidence = []
        metrics = []
        slot_idx = 0
        for variant_id, spec in variants_spec.items():
            art = {
                "sha256": spec["sha256"],
                "commits": spec.get("commits", {}),
            }
            plan_variants[variant_id] = {"artifact": art}
            for sample_idx, sample in enumerate(spec["samples"]):
                slot_idx += 1
                sid = f"s{slot_idx}"
                aid = f"a{slot_idx}"
                target = sample.get("target", "w1")
                slot = {
                    "slot_id": sid, "block_id": f"b{sample_idx}", "instance_id": instance_id,
                    "case_id": "boot", "case_version": 1, "case_sha256": case_sha256,
                    "adapter": adapter, "roles": roles, "variant_id": variant_id,
                    "target_id": target, "artifact": art, "parameters": parameters,
                    "metrics": {
                        "latency": {
                            "unit": "ms", "metric_version": 1,
                            "direction": direction, "ratio_scale": ratio_scale,
                        },
                    },
                }
                plan_slots.append(copy.deepcopy(slot))
                completed = sample.get("completed", True)
                slots.append({**slot, "state": "completed" if completed else "exhausted"})
                attempts.append({
                    "attempt_id": aid, "slot_id": sid, "attempt_no": 1, "retry_of": None,
                    "actual_target_id": target, "actual_artifact_sha256": art["sha256"],
                    "completed": completed, "state": "recorded", "authorized": True,
                    "observation_end": sample.get("observation_end", "endpoint" if completed else "deadline"),
                })
                rel = f"attempts/{aid}/raw/receipt.json"
                payload = json.dumps({"s": sample}).encode()
                (raw / rel).parent.mkdir(parents=True, exist_ok=True)
                (raw / rel).write_bytes(payload)
                evidence.append({
                    "attempt_id": aid, "path": rel,
                    "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload),
                })
                kind = sample.get("kind", "point")
                metrics.append({
                    "attempt_id": aid, "evidence_refs": [rel], "metric_id": "latency",
                    "metric_version": 1, "unit": "ms", "coverage": "complete",
                    "reason_code": "ok" if completed else "failed",
                    "observation_kind": kind,
                    "value": sample.get("value") if kind == "point" else None,
                    "lower": sample.get("lower") if kind in ("interval", "right_censored") else None,
                    "upper": sample.get("upper") if kind == "interval" else None,
                })
        snap.update(
            revision=1, state="closed",
            plan={
                "plan_id": pid, "scenario": "qemu", "pairing": "paired",
                "independent_unit": independent_unit, "variants": plan_variants,
                "condition_policy": {}, "analysis_set": "primary", "slots": plan_slots,
            },
            slots=slots, attempts=attempts, evidence=evidence, metrics=metrics,
            events=events if events is not None else [],
        )
        return export_snapshot(snap, raw, self.root / f"exp-{name}")

    def test_paired_folds_host_boot_and_guest_instance_clusters(self):
        """P0-1: _paired 按真实 host_boot_id/guest_instance_id 折叠，且单侧复用启动时合并为独立簇。"""
        # 1) Shared boots: 6 blocks across only 2 real boots -> independent_units must be 2, no CI.
        self.snap["plan"]["independent_unit"] = "host_boot"
        for idx, boot in enumerate(["boot-A", "boot-A", "boot-A", "boot-B", "boot-B", "boot-B"]):
            a = self.attempt(self.slot("ref", f"b{idx}", "board-1"), 100 + idx)
            b = self.attempt(self.slot("cand", f"b{idx}", "board-1"), 110 + idx)
            a["host_boot_id"] = boot
            b["host_boot_id"] = boot
        group = self.result("ref")["groups"][0]
        self.assertEqual(group["variants"]["ref"]["independent_units"], 2)
        self.assertEqual(group["comparisons"]["cand"]["independent_units"], 2)
        self.assertIsNone(group["comparisons"]["cand"]["bootstrap_95pct_interval"])
        self.assertIsNone(group["comparisons"]["cand"]["exploratory_bootstrap_interval"])

        # 2) One-sided boot reuse: cand reboots 6 times, ref reuses only 2 boots -> folded into 2 clusters!
        self.setUp()
        self.snap["plan"]["independent_unit"] = "host_boot"
        for idx in range(6):
            a = self.attempt(self.slot("ref", f"b{idx}", "board-1"), 100)
            b = self.attempt(self.slot("cand", f"b{idx}", "board-1"), 110 + idx)
            a["host_boot_id"] = f"r-boot-{idx // 3}"
            b["host_boot_id"] = f"c-boot-{idx}"
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp["independent_units"], 2)
        self.assertIsNone(comp["bootstrap_95pct_interval"])

        # 3) Distinct fresh boots per block on both sides -> 6 independent units!
        self.setUp()
        self.snap["plan"]["independent_unit"] = "host_boot"
        for idx in range(6):
            a = self.attempt(self.slot("ref", f"b{idx}", "board-1"), 100)
            b = self.attempt(self.slot("cand", f"b{idx}", "board-1"), 110 + idx)
            a["host_boot_id"] = f"r-boot-{idx}"
            b["host_boot_id"] = f"c-boot-{idx}"
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp["independent_units"], 6)
        self.assertIsNotNone(comp["sign_95pct_interval"])
        self.assertIsNotNone(comp["bootstrap_95pct_interval"])

        # 4) guest_instance with reuse folds identically.
        self.setUp()
        self.snap["plan"]["independent_unit"] = "guest_instance"
        for idx in range(4):
            a = self.attempt(self.slot("ref", f"b{idx}", "board-1"), 50)
            b = self.attempt(self.slot("cand", f"b{idx}", "board-1"), 55)
            a["guest_instance_id"] = f"g-{idx // 2}"
            b["guest_instance_id"] = f"g-{idx // 2}"
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp["independent_units"], 2)

    def test_hierarchical_bootstrap_preserves_block_pairing_and_inner_variance(self):
        """P0-2 & P2-12: target 配对不拆散区组，block/独立模式保留槽内多读数且与行序无关。"""
        # 1) target mode with 6 targets x 3 drifting blocks (cand == ref - 1 everywhere).
        self.snap["plan"]["independent_unit"] = "target"
        for t in range(6):
            for b, base in enumerate((100, 200, 300)):
                self.attempt(self.slot("ref", f"b{b}", f"t{t}"), base)
                self.attempt(self.slot("cand", f"b{b}", f"t{t}"), base - 1)
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp["difference"]["value"], -1)
        self.assertEqual(comp["bootstrap_95pct_interval"], [-1.0, -1.0])
        rlo, rhi = comp["relative_bootstrap_95pct_interval"]
        self.assertGreaterEqual(rlo, -1.01)
        self.assertLessEqual(rhi, -0.3)

        # 2) block mode with 6 blocks and 1000x within-slot spread [1, 100, 1000] vs [1, 110, 1000].
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        for b in range(6):
            s_ref = self.slot("ref", f"b{b}", "board-1")
            a_ref = self.attempt(s_ref, 1)
            base_m_ref = self.snap["metrics"][-1]
            self.snap["metrics"].append({**base_m_ref, "observation_index": 1, "value": 100})
            self.snap["metrics"].append({**base_m_ref, "observation_index": 2, "value": 1000})
            s_cand = self.slot("cand", f"b{b}", "board-1")
            self.attempt(s_cand, 1)
            base_m_cand = self.snap["metrics"][-1]
            self.snap["metrics"].append({**base_m_cand, "observation_index": 1, "value": 110})
            self.snap["metrics"].append({**base_m_cand, "observation_index": 2, "value": 1000})
            self.assertEqual(a_ref["slot_id"], s_ref["slot_id"])
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        blo, bhi = comp["bootstrap_95pct_interval"]
        self.assertGreater(bhi - blo, 50)
        # Inner-level variance widens bootstrap beyond zero-width sign CI [10, 10].
        self.assertEqual(comp["sign_95pct_interval"], [10, 10])
        self.assertEqual(comp["median_95pct_interval"], comp["bootstrap_95pct_interval"])

        # 3) Independent mode inner-level variance + metrics row order independence (P2-12, formal n>=7).
        self.setUp()
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "block"
        for b in range(7):
            self.attempt(self.slot("ref", f"b{b}", "board-a"), 1)
            m = self.snap["metrics"][-1]
            self.snap["metrics"].append({**m, "observation_index": 1, "value": 100})
            self.snap["metrics"].append({**m, "observation_index": 2, "value": 1000})
            self.attempt(self.slot("cand", f"b{b}", "board-b"), 1)
            m2 = self.snap["metrics"][-1]
            self.snap["metrics"].append({**m2, "observation_index": 1, "value": 110})
            self.snap["metrics"].append({**m2, "observation_index": 2, "value": 1000})
        ci1 = self.result("ref")["groups"][0]["comparisons"]["cand"]["bootstrap_95pct_interval"]
        self.assertGreater(ci1[1] - ci1[0], 50)
        self.snap["metrics"] = list(reversed(self.snap["metrics"]))
        self.snap["revision"] += 1
        ci2 = report([self.save("export-reversed")], "ref")["plans"][0]["groups"][0]["comparisons"]["cand"][
            "bootstrap_95pct_interval"
        ]
        self.assertEqual(ci1, ci2)

    def test_small_sample_exploratory_bootstrap_and_primary_ci_selection(self):
        """P0-3 & P1-7: 配对 n=3..5、独立 min(nc,nr)<=6 仅输出探索性区间与欠覆盖告警；达门槛时优先保守符号区间。"""
        # Paired n=4 -> exploratory only.
        self.snap["plan"]["independent_unit"] = "block"
        for i in range(4):
            self.attempt(self.slot("ref", f"b{i}", "m1"), 100 + i)
            self.attempt(self.slot("cand", f"b{i}", "m1"), 110 + i * 2)
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp["bootstrap_95pct_interval"])
        self.assertIsNone(comp["relative_bootstrap_95pct_interval"])
        self.assertEqual(comp["relative_interval_reason"], "insufficient_independent_units")
        self.assertIsNone(comp["median_95pct_interval"])
        self.assertIsNotNone(comp["exploratory_bootstrap_interval"])
        self.assertIsNotNone(comp["relative_exploratory_bootstrap_interval"])
        self.assertEqual(comp["nominal_coverage_warning"], "small_sample_under_coverage")

        # Independent nc=nr=6 -> below formal independent n>=7 threshold: exploratory only + warning.
        self.setUp()
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "block"
        for i in range(6):
            self.attempt(self.slot("ref", f"b{i}", "m1"), 100 + i)
            self.attempt(self.slot("cand", f"b{i}", "m2"), 120 + i)
        comp6 = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp6["sign_95pct_interval"])
        self.assertIsNone(comp6["bootstrap_95pct_interval"])
        self.assertIsNone(comp6["median_95pct_interval"])
        self.assertIsNotNone(comp6["exploratory_bootstrap_interval"])
        self.assertEqual(comp6["nominal_coverage_warning"], "independent_small_sample_under_coverage")
        self.assertEqual(comp6["relative_interval_reason"], "insufficient_independent_units")

        # Independent nc=nr=7 -> both sign and bootstrap available; primary prefers conservative sign CI.
        self.setUp()
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "block"
        for i in range(7):
            self.attempt(self.slot("ref", f"b{i}", "m1"), 100 + i)
            self.attempt(self.slot("cand", f"b{i}", "m2"), 120 + i)
        comp7 = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNotNone(comp7["sign_95pct_interval"])
        self.assertIsNotNone(comp7["bootstrap_95pct_interval"])
        self.assertIsNone(comp7["exploratory_bootstrap_interval"])
        self.assertIsNone(comp7["nominal_coverage_warning"])
        self.assertIsNone(comp7["relative_interval_reason"])
        self.assertEqual(comp7["median_95pct_interval"], comp7["sign_95pct_interval"])

    def test_missing_boot_or_guest_id_never_fabricated(self):
        """P0-4: 声明 host_boot/guest_instance 但缺少对应身份字段时判为 undetermined 并排除汇总。"""
        self.snap["plan"]["independent_unit"] = "host_boot"
        self.attempt(self.slot("A", "b0", "board-1"), 10)
        res = self.result()
        obs = res["observations"][0]
        self.assertEqual(obs["eligibility"], "undetermined")
        self.assertIn("host_boot_id", obs["exclusions"])
        self.assertIsNone(obs["replication_unit_id"])
        self.assertEqual(res["groups"][0]["variants"]["A"]["independent_units"], 0)

        self.setUp()
        self.snap["plan"]["independent_unit"] = "guest_instance"
        self.attempt(self.slot("A", "b0", "board-1"), 10)
        res2 = self.result()
        obs2 = res2["observations"][0]
        self.assertEqual(obs2["eligibility"], "undetermined")
        self.assertIn("guest_instance_id", obs2["exclusions"])
        self.assertIsNone(obs2["replication_unit_id"])
        self.assertEqual(res2["groups"][0]["variants"]["A"]["independent_units"], 0)

    def test_interrupted_and_partial_cleanup_excluded_and_coverage_separated(self):
        """P0-5, P1-3, P1-9: interrupted/observer_lost/partial_cleanup 排除计分，覆盖率单列 interrupted。"""
        s_ok = self.slot("A", "b0", "m1")
        self.attempt(s_ok, 100)
        self.snap["slots"][-1]["state"] = "completed"

        s_int = self.slot("A", "b1", "m1")
        a_int = self.attempt(s_int, 999, completed=False)
        a_int["observation_end"] = "interrupted"
        self.snap["slots"][-1]["state"] = "exhausted"

        s_part = self.slot("A", "b2", "m1")
        a_part = self.attempt(s_part, 888, completed=True)
        a_part["cleanup_state"] = "partial"
        self.snap["slots"][-1]["state"] = "completed"

        s_dl = self.slot("A", "b3", "m1")
        self.attempt(s_dl, None, completed=False)
        self.snap["slots"][-1]["state"] = "exhausted"

        res = self.result()
        by_val = {o["value"]: o for o in res["observations"]}
        self.assertIn("interrupted_attempt", by_val[999]["exclusions"])
        self.assertIn("partial_cleanup", by_val[888]["exclusions"])
        self.assertEqual(res["groups"][0]["variants"]["A"]["median"]["value"], 100)
        self.assertEqual(res["groups"][0]["variants"]["A"]["sample_blocks"], 1)
        fa = res["coverage"]["first_attempt"]
        self.assertEqual(fa["completed"], 2)
        self.assertEqual(fa["interrupted"], 1)
        self.assertEqual(fa["not_completed"], 1)
        self.assertEqual(fa["pending"], 0)
        self.assertEqual(res["coverage"]["after_retries"]["interrupted"], 1)
        self.assertEqual(res["coverage"]["after_retries"]["not_completed"], 1)

    def test_scope_labeling_and_single_machine_unpaired_independent(self):
        """P1-7: 缺组标 unavailable；双机 block 标 within_observed_devices；单机不重叠 host_boot 允许非配对比较。"""
        # 1) Missing reference group -> unavailable, device_confounded=False.
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "block"
        self.attempt(self.slot("cand", "b0", "m1"), 10)
        self.slot("ref", "b0", "m2")
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp["reason"], "missing_eligible_group")
        self.assertEqual(comp["inference_scope"], "unavailable")
        self.assertFalse(comp["device_confounded"])

        # 2) Two boards in paired block mode -> within_observed_devices (not across_machines).
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        for t in ("b1", "b2"):
            for i in range(3):
                self.attempt(self.slot("ref", f"r{i}", t), 100)
                self.attempt(self.slot("cand", f"r{i}", t), 105)
        comp2 = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp2["inference_scope"], "within_observed_devices")
        self.assertFalse(comp2["device_confounded"])

        # 3) Single machine independent with disjoint host_boot -> allowed, order-confounded, not device-confounded.
        self.setUp()
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "host_boot"
        for i in range(7):
            a = self.attempt(self.slot("ref", f"r{i}", "pd-1"), 100 + i)
            a["host_boot_id"] = f"ref-boot-{i}"
            b = self.attempt(self.slot("cand", f"c{i}", "pd-1"), 120 + i)
            b["host_boot_id"] = f"cand-boot-{i}"
        comp3 = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp3["inference_scope"], "within_machine_unpaired_order_confounded")
        self.assertFalse(comp3["device_confounded"])
        self.assertEqual(comp3["difference"]["value"], 20)
        self.assertIsNotNone(comp3["bootstrap_95pct_interval"])
        self.assertIsNotNone(comp3["median_95pct_interval"])

        # 4) Single machine independent with overlapping host_boot -> rejected.
        self.setUp()
        self.snap["plan"]["pairing"] = "independent"
        self.snap["plan"]["independent_unit"] = "host_boot"
        a = self.attempt(self.slot("ref", "r0", "pd-1"), 100)
        a["host_boot_id"] = "shared-boot"
        b = self.attempt(self.slot("cand", "c0", "pd-1"), 120)
        b["host_boot_id"] = "shared-boot"
        comp4 = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertEqual(comp4["reason"], "shared_unit_in_independent_groups")
        self.assertEqual(comp4["inference_scope"], "unavailable")
        self.assertFalse(comp4["device_confounded"])

    def test_profile_degraded_required_components_and_null_wildcards(self):
        """P1-8, P0-5b, P1-6b, P2-14: 严格区分软硬降级、独立校验 required、组件校验与显式 None 通配。"""
        # 1) Non-profile must_match degraded -> ineligible conflict.
        self.attempt(self.slot("A", "b0"), 10)
        self.snap["checks"][-1]["status"] = "degraded"
        obs = self.result()["observations"][0]
        self.assertEqual(obs["eligibility"], "ineligible")
        self.assertIn("worker.mode", obs["exclusions"])

        # 2) best_effort outside condition_policy splits groups when degraded & exposes degraded_conditions;
        #    required outside condition_policy is verified independently; role matched by Profile owner.
        self.setUp()
        self.snap["plan"]["condition_policy"] = {}
        for var, tuning_val, tuning_status, gov_val in (
            ("A", "optimal", "verified", "performance"),
            ("B", "fallback", "degraded", "performance"),
            ("C", "optimal", "verified", "powersave"),
        ):
            s = self.slot(var, "b0", "m1")
            s["profiles"] = {
                "host": {"settings": {
                    "cpu.governor": {"value": "performance", "enforcement": "required"},
                    "host.tuning": {"value": "optimal", "enforcement": "best_effort"},
                }},
            }
            s["metrics"]["latency"]["window"] = "steady"
            self.snap["slots"][-1]["profiles"] = s["profiles"]
            self.snap["slots"][-1]["metrics"] = s["metrics"]
            self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s["profiles"])
            self.snap["plan"]["slots"][-1]["metrics"] = copy.deepcopy(s["metrics"])
            att = self.attempt(s, 100)
            aid = att["attempt_id"]
            ev = self.snap["evidence"][-1]["path"]
            self.snap["metrics"][-1]["window"] = "steady"
            # Explicit None window & metric_id wildcard + non-prefix Profile owner role ("host" owns "cpu.governor").
            self.snap["checks"].append({
                "attempt_id": aid, "evidence_refs": [ev], "key": "cpu.governor",
                "role": "host", "window": None, "metric_id": None,
                "value": gov_val, "status": "verified",
            })
            self.snap["checks"].append({
                "attempt_id": aid, "evidence_refs": [ev], "key": "host.tuning",
                "role": "host", "value": tuning_val, "status": tuning_status,
            })
            # Restore window check must not interfere with measurement checks.
            self.snap["checks"].append({
                "attempt_id": aid, "evidence_refs": [ev], "key": "cpu.governor",
                "role": "host", "window": "restore", "value": "ondemand", "status": "verified",
            })
        res = self.result()
        by_var = {o["variant_id"]: o for o in res["observations"]}
        self.assertEqual(by_var["A"]["eligibility"], "eligible")
        self.assertEqual(by_var["A"]["degraded_conditions"], {})
        self.assertEqual(by_var["B"]["eligibility"], "eligible")
        self.assertEqual(by_var["B"]["degraded_conditions"], {"host.tuning": "fallback"})
        self.assertEqual(by_var["C"]["eligibility"], "ineligible")
        self.assertIn("cpu.governor", by_var["C"]["exclusions"])
        # Degraded B must be split into a distinct group from non-degraded A!
        self.assertEqual(len(res["groups"]), 2)
        degraded_groups = [g for g in res["groups"] if g["degraded_conditions"]]
        self.assertEqual(len(degraded_groups), 1)
        self.assertEqual(degraded_groups[0]["degraded_conditions"], {"host.tuning": ["fallback"]})

        # 3) actual_artifact_components mismatch + cross-stage preflight/collect collision + explicit None fallback.
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        s = self.slot("A", "b0", "m1")
        s["instance_id"] = None
        s["artifact"]["components"] = {"hyp": "a" * 64, "mgr": "b" * 64}
        s["metrics"]["latency"]["independent_unit"] = None
        self.snap["slots"][-1].update(instance_id=None, artifact=s["artifact"], metrics=s["metrics"])
        self.snap["plan"]["slots"][-1] = copy.deepcopy(s)
        att = self.attempt(s, 50)
        att["actual_artifact_components"] = {"hyp": "a" * 64, "mgr": "f" * 64}
        ev = self.snap["evidence"][-1]["path"]
        # Replace worker.mode with colliding preflight + collect checks.
        self.snap["checks"][-1].update(window="preflight", value="same", status="verified")
        self.snap["checks"].append({
            "attempt_id": att["attempt_id"], "evidence_refs": [ev],
            "key": "worker.mode", "window": "collect", "value": "drifted", "status": "mismatch",
        })
        res3 = self.result()
        obs3 = res3["observations"][0]
        self.assertEqual(obs3["instance_id"], "test")
        self.assertEqual(obs3["independent_unit"], "block")
        self.assertEqual(obs3["eligibility"], "ineligible")
        self.assertIn("artifact_component:mgr", obs3["exclusions"])
        self.assertIn("worker.mode", obs3["exclusions"])

    def test_ratio_scale_noise_floor_relative_consistency_and_extension_drifts(self):
        """P1-11, P2-14 & P1-4: ratio_scale=False 抑制相对噪声；混合区间/零参考置空相对比；报告透出 extension_drifts。"""
        # 1) ratio_scale=False suppresses relative_iqr_percent and relative_max_deviation_percent.
        self.snap["plan"]["independent_unit"] = "block"
        for i, v in enumerate((10, 20, 30)):
            s = self.slot("A", f"b{i}", "m1")
            s["metrics"]["latency"]["ratio_scale"] = False
            self.snap["slots"][-1]["metrics"] = s["metrics"]
            self.snap["plan"]["slots"][-1]["metrics"] = copy.deepcopy(s["metrics"])
            self.attempt(s, v)
        self.snap["events"].append({
            "plan_id": "experiment", "event_seq": 1, "kind": "extension_drift",
            "observed_at": "2026-12-01T00:00:00+00:00",
            "drifts": [{"file": "plugin.py", "from": "1.0.0", "to": "1.0.1"}],
        })
        rep = self.result()
        nf = rep["groups"][0]["variants"]["A"]["noise_floor"]
        self.assertIsNotNone(nf["iqr"])
        self.assertIsNone(nf["relative_iqr_percent"])
        self.assertIsNone(nf["relative_max_deviation_percent"])
        self.assertEqual(len(rep["extension_drifts"]), 1)
        self.assertEqual(rep["extension_drifts"][0]["drifts"][0]["file"], "plugin.py")

        # 2) Mixed point + interval in _paired -> relative_percent must be None.
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        self.attempt(self.slot("ref", "b0", "m1"), 100)
        self.attempt(self.slot("cand", "b0", "m1"), 110)
        self.attempt(self.slot("ref", "b1", "m1"), (100, 120))
        self.attempt(self.slot("cand", "b1", "m1"), (110, 130))
        comp_mix = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp_mix["relative_percent"])
        self.assertEqual(comp_mix["relative_units"], 0)

        # 3) Zero reference in one pair -> relative_percent must be None (no selective bias).
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        self.attempt(self.slot("ref", "b0", "m1"), 100)
        self.attempt(self.slot("cand", "b0", "m1"), 110)
        self.attempt(self.slot("ref", "b1", "m1"), 0)
        self.attempt(self.slot("cand", "b1", "m1"), 5)
        comp_zero = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp_zero["relative_percent"])
        self.assertEqual(comp_zero["relative_units"], 0)
        self.assertIsNotNone(comp_zero["paired_diff_noise_floor"]["iqr"])

    def test_trend_utc_sort_tracks_failures_reference_and_formatting(self):
        """P0-6, P1-10, P2-13: UTC 排序、按变体分轨求差、保留全失败点、参考校验、区间重置与定点渲染。"""
        # 1) Timezone UTC ordering + missing timestamp last + per-variant tracks + extension drifts.
        p_early = self._make_trend_export(
            "tz-early", "plan-early",
            {
                "base": {"sha256": "1" * 64, "commits": {"xhyper": "a" * 40}, "samples": [{"value": 1000.5}]},
                "cand": {"sha256": "2" * 64, "commits": {"xhyper": "b" * 40}, "samples": [{"value": 990.0}]},
            },
            events=[
                {"plan_id": "plan-early", "event_seq": 1, "kind": "frozen",
                 "observed_at": "2026-12-01T09:00:00+08:00"},
                {"plan_id": "plan-early", "event_seq": 2, "kind": "receipt",
                 "observed_at": "2026-12-01T10:00:00+08:00"},  # 02:00 UTC!
            ],
        )
        p_late = self._make_trend_export(
            "tz-late", "plan-late",
            {
                "base": {"sha256": "3" * 64, "commits": {"xhyper": "c" * 40}, "samples": [{"value": 1004.2}]},
                "cand": {"sha256": "4" * 64, "commits": {"xhyper": "d" * 40}, "samples": [{"value": 985.0}]},
            },
            events=[
                {"plan_id": "plan-late", "event_seq": 1, "kind": "receipt",
                 "observed_at": "2026-12-01T05:00:00+00:00"},  # 05:00 UTC!
                {"plan_id": "plan-late", "event_seq": 2, "kind": "extension_drift",
                 "observed_at": "2026-12-01T05:01:00+00:00", "drifts": [{"file": "p.py"}]},
            ],
        )
        p_notime = self._make_trend_export(
            "no-time", "plan-notime",
            {
                "base": {
                    "sha256": "5" * 64, "commits": {"xhyper": "e" * 40},
                    "samples": [{"completed": False, "kind": "right_censored", "lower": 60}],
                },
                "cand": {
                    "sha256": "6" * 64, "commits": {"xhyper": "f" * 40},
                    "samples": [{"completed": False, "kind": "competing_event"}],
                },
            },
            events=[],
        )

        # Unknown reference raises ValueError; ambiguous bare variant returns ambiguous_reference.
        with self.assertRaisesRegex(ValueError, "unknown reference"):
            trend([p_early, p_late], reference="does-not-exist")
        ambig = trend([p_early, p_late], reference="base")
        self.assertEqual(ambig["status"], "ambiguous_reference")
        self.assertEqual(ambig["series"], [])
        self.assertEqual(len(ambig["reference_candidates"]), 2)

        tr = trend([p_notime, p_late, p_early], reference="plan-early/base")
        self.assertEqual(tr["plans_included"], ["plan-early", "plan-late", "plan-notime"])
        points = tr["series"][0]["points"]
        # 100% failed points are retained (6 points = 3 plans x 2 variants).
        self.assertEqual(len(points), 6)
        by_key = {(p["plan_id"], p["variant_id"]): p for p in points}
        # Per-variant track: plan-late base compares against plan-early base (1004.2 - 1000.5 = +3.7), NOT cand!
        self.assertAlmostEqual(by_key[("plan-late", "base")]["delta_vs_previous"], 3.7)
        self.assertAlmostEqual(by_key[("plan-late", "cand")]["delta_vs_previous"], -5.0)
        # Failed points keep completion rate, right_censored/competing_event counts, target_ids, timestamp_missing.
        fail_base = by_key[("plan-notime", "base")]
        self.assertIsNone(fail_base["median"])
        self.assertTrue(fail_base["timestamp_missing"])
        self.assertEqual(fail_base["first_attempt_completed"], 0)
        self.assertEqual(fail_base["first_attempt_denominator"], 1)
        self.assertEqual(fail_base["right_censored_count"], 1)
        self.assertEqual(fail_base["target_ids"], ["w1"])
        self.assertEqual(by_key[("plan-notime", "cand")]["competing_event_count"], 1)
        self.assertEqual(len(by_key[("plan-late", "base")]["extension_drifts"]), 1)

        # Markdown renders 1000.5 and 1004.2 distinctly (no 1e+03 collapse) plus commits & completion rate.
        md = format_trend_markdown(tr)
        self.assertIn("1000.5 ms", md)
        self.assertIn("1004.2 ms", md)
        self.assertNotIn("1e+03", md)
        self.assertIn("xhyper:aaaaaaa", md)
        self.assertIn("0/1 (rc=1)", md)
        self.assertIn("0/1 (ce=1)", md)

    def test_trend_key_semantics_and_interval_prev_reset(self):
        """P1-10 & P2-13: _trend_key 区分 adapter/independent_unit，对齐不同 instance_id；区间点重置 prev_val。"""
        p1 = self._make_trend_export(
            "iv-1", "p1",
            {"main": {"sha256": "1" * 64, "samples": [{"value": 100.0}]}},
            events=[{"plan_id": "p1", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-01T00:00:00Z"}],
            instance_id="boot",
        )
        p2 = self._make_trend_export(
            "iv-2", "p2",
            {"main": {"sha256": "2" * 64, "samples": [{"kind": "interval", "lower": 100.123456, "upper": 200.654321}]}},
            events=[{"plan_id": "p2", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-02T00:00:00Z"}],
            instance_id="boot-sweep-1",
        )
        p3 = self._make_trend_export(
            "iv-3", "p3",
            {"main": {"sha256": "3" * 64, "samples": [{"value": 130.0}]}},
            events=[{"plan_id": "p3", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-03T00:00:00Z"}],
            instance_id="boot-sweep-1",
        )
        p_diff_adapter = self._make_trend_export(
            "diff-adp", "p4",
            {"main": {"sha256": "4" * 64, "samples": [{"value": 130.0}]}},
            events=[{"plan_id": "p4", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-04T00:00:00Z"}],
            adapter="qemu",
        )
        tr = trend([p1, p2, p3, p_diff_adapter])
        # p1/p2/p3 align despite legacy vs sweep instance_id; p4 splits due to adapter="qemu".
        self.assertEqual(len(tr["series"]), 2)
        local_series = next(s for s in tr["series"] if s["signature"]["adapter"] == "local")
        pts = local_series["points"]
        self.assertEqual([p["plan_id"] for p in pts], ["p1", "p2", "p3"])
        # Interval at p2 resets prev_val so p3 does NOT jump across p2 to subtract p1.
        self.assertIsNone(pts[1]["delta_vs_previous"])
        self.assertIsNone(pts[2]["delta_vs_previous"])
        md = format_trend_markdown(tr)
        self.assertIn("[100.12, 200.65] ms", md)

    def test_export_links_validates_boot_and_guest_ids(self):
        """P2-14: export/links.py 校验可选 host_boot_id/guest_instance_id 为非空字符串。"""
        att = self.attempt(self.slot("A", "b0"), 10)
        att["host_boot_id"] = "   "
        with self.assertRaisesRegex(ValueError, "invalid host_boot_id"):
            self.save("bad-boot")
        att["host_boot_id"] = "boot-1"
        att["guest_instance_id"] = 123
        with self.assertRaisesRegex(ValueError, "invalid guest_instance_id"):
            self.save("bad-guest")

    def test_trend_no_ghost_points_on_condition_split_and_retains_empty_metric_failures(self):
        """#16 P0-1 & P0-2: 条件拆组不向无关组注入幽灵失败点；metrics=[] 的全失败计划保留在趋势序列。"""
        # 1) Condition split in one plan: A optimal (100), B degraded fallback (120) -> 2 series, 1 point each!
        self.snap["plan"]["plan_id"] = "p-split"
        self.snap["plan"]["condition_policy"] = {}
        self.snap["events"].append({
            "plan_id": "p-split", "event_seq": 1, "kind": "receipt",
            "observed_at": "2026-12-01T00:00:00+00:00",
        })
        for var, val, tuning_val, status in (("A", 100, "optimal", "verified"), ("B", 120, "fallback", "degraded")):
            s = self.slot(var, "b0", "w1")
            s["profiles"] = {"host": {"settings": {
                "host.tuning": {"value": "optimal", "enforcement": "best_effort"},
            }}}
            self.snap["slots"][-1]["profiles"] = s["profiles"]
            self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s["profiles"])
            att = self.attempt(s, val)
            ev = self.snap["evidence"][-1]["path"]
            self.snap["checks"].append({
                "attempt_id": att["attempt_id"], "evidence_refs": [ev],
                "key": "host.tuning", "role": "host", "value": tuning_val, "status": status,
            })
        exp_split = self.save("exp-split")
        tr_split = trend([exp_split])
        self.assertEqual(len(tr_split["series"]), 2)
        for series in tr_split["series"]:
            self.assertEqual(len(series["points"]), 1)
            self.assertIsNotNone(series["points"][0]["median"])

        # 2) metrics=[] pre-metric failure plan retained and aligned with healthy plans p1 & p3!
        p1 = self._make_trend_export(
            "pm-1", "p1",
            {"main": {"sha256": "1" * 64, "samples": [{"value": 100.0, "target": "board-1"}]}},
            events=[{"plan_id": "p1", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-01T00:00:00Z"}],
        )
        # Construct p2 with metrics=[] (e.g. crash / collect_error before producing metric rows).
        raw2 = self.root / "raw-pm-2"
        art2 = {"sha256": "2" * 64, "commits": {"xhyper": "2" * 40}}
        slot2 = {
            "slot_id": "s1", "block_id": "b0", "instance_id": "boot", "case_id": "boot",
            "case_version": 1, "case_sha256": "c" * 64, "adapter": "local", "roles": ["worker"],
            "variant_id": "main", "target_id": "board-2", "artifact": art2, "parameters": {},
            "metrics": {"latency": {"unit": "ms", "metric_version": 1, "direction": "lower", "ratio_scale": True}},
        }
        snap2 = {key: [] for key in TABLES}
        snap2.update(
            revision=1, state="closed",
            plan={
                "plan_id": "p2", "scenario": "qemu", "pairing": "paired", "independent_unit": "block",
                "variants": {"main": {"artifact": art2}}, "condition_policy": {}, "analysis_set": "primary",
                "slots": [copy.deepcopy(slot2)],
            },
            slots=[{**slot2, "state": "exhausted"}],
            attempts=[{
                "attempt_id": "a1", "slot_id": "s1", "attempt_no": 1, "retry_of": None,
                "actual_target_id": "board-2", "actual_artifact_sha256": art2["sha256"],
                "completed": False, "state": "recorded", "authorized": True, "observation_end": "interrupted",
            }],
            events=[{"plan_id": "p2", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-02T00:00:00Z"}],
        )
        p2 = export_snapshot(snap2, raw2, self.root / "exp-pm-2")
        p3 = self._make_trend_export(
            "pm-3", "p3",
            {"main": {"sha256": "3" * 64, "samples": [{"value": 105.0, "target": "board-1"}]}},
            events=[{"plan_id": "p3", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-03T00:00:00Z"}],
        )
        tr_all = trend([p1, p2, p3], reference="p1/main")
        by_target = {s["signature"]["target_id"]: s["points"] for s in tr_all["series"]}
        self.assertEqual(len(tr_all["series"]), 2)
        pts = by_target["board-1"]
        self.assertEqual([p["plan_id"] for p in pts], ["p1", "p3"])
        failure, = by_target["board-2"]
        self.assertEqual(failure["plan_id"], "p2")
        self.assertIsNone(failure["median"])
        self.assertTrue(failure["failed_before_metrics"])
        self.assertEqual((failure["first_attempt_completed"], failure["first_attempt_denominator"]), (0, 1))
        self.assertIsNone(pts[1]["delta_vs_previous"])
        self.assertEqual(pts[1]["delta_vs_reference"], 5.0)
        md = format_trend_markdown(tr_all)
        self.assertIn("0/1 (no_metrics)", md)
        self.assertIn("目标切换", md)
        self.assertIn("board-2", md)

        # Standalone metrics=[] plan still creates an explicit failure series.
        tr_only_fail = trend([p2])
        self.assertEqual(len(tr_only_fail["series"]), 1)
        self.assertTrue(tr_only_fail["series"][0]["points"][0]["failed_before_metrics"])

        # Empty series renders an explicit note in Markdown (#16 P2-8).
        self.assertIn("无可展示的趋势序列", format_trend_markdown({"plans_included": [], "series": []}))

    def test_identity_issues_force_ineligible(self):
        """#16 P0-3 / #17 P1-2: receipts 清洗置空后留下的 identity_issues 必须令观测变为 ineligible。"""
        s = self.slot("A", "b0", "m1")
        s["artifact"]["components"] = {"hyp": "a" * 64}
        self.snap["slots"][-1]["artifact"] = s["artifact"]
        self.snap["plan"]["slots"][-1]["artifact"] = copy.deepcopy(s["artifact"])
        att = self.attempt(s, 42)
        att["actual_artifact_components"] = None
        att["identity_issues"] = ["invalid_actual_artifact_components"]
        res = self.result()
        obs = res["observations"][0]
        self.assertEqual(obs["eligibility"], "ineligible")
        self.assertIn("invalid_actual_artifact_components", obs["exclusions"])
        self.assertIsNone(res["groups"][0]["variants"]["A"]["median"])

    def test_primary_ci_conservative_union_envelope_when_inner_variance_crosses_one_side(self):
        """#16 P1-4: 内层有方差且自助法仅单侧宽于符号区间时，主区间取保守并集包络不截断符号区间。"""
        self.snap["plan"]["independent_unit"] = "target"
        # 6 targets x 3 blocks: unit medians span [1.0, 100.0] while inner blocks have negative swings,
        # so bootstrap_95pct_interval extends below sign_ci[0] while staying below sign_ci[1].
        target_blocks = [
            [(100, 101), (100, 101), (100, 101)],        # median diff = 1
            [(100, 102), (100, 102), (100, 50)],         # median diff = 2, inner swing -50
            [(100, 103), (100, 103), (100, 40)],         # median diff = 3, inner swing -60
            [(100, 104), (100, 104), (100, 30)],         # median diff = 4, inner swing -70
            [(100, 105), (100, 105), (100, 20)],         # median diff = 5, inner swing -80
            [(100, 200), (100, 200), (100, 200)],        # median diff = 100
        ]
        for t, blocks in enumerate(target_blocks):
            for b, (r_val, c_val) in enumerate(blocks):
                self.attempt(self.slot("ref", f"b{b}", f"t{t}"), r_val)
                self.attempt(self.slot("cand", f"b{b}", f"t{t}"), c_val)
        comp = self.result("ref")["groups"][0]["comparisons"]["cand"]
        sign_ci = comp["sign_95pct_interval"]
        boot_ci = comp["bootstrap_95pct_interval"]
        primary = comp["median_95pct_interval"]
        self.assertEqual(sign_ci, [1, 100])
        self.assertLess(boot_ci[0], sign_ci[0])
        self.assertLess(boot_ci[1], sign_ci[1])
        self.assertEqual(primary, [min(sign_ci[0], boot_ci[0]), max(sign_ci[1], boot_ci[1])])
        self.assertLessEqual(primary[0], sign_ci[0])
        self.assertGreaterEqual(primary[1], sign_ci[1])

    def test_best_effort_allowed_to_vary_and_unknown_vs_drifted_degraded(self):
        """#16 P1-5: allowed_to_vary 不拆组；未知降级判 undetermined，运行期漂移判 ineligible，绝不合入共享字面量组。"""
        # (a) allowed_to_vary keeps normal & degraded in the same comparison group.
        self.snap["plan"]["condition_policy"] = {"host.tuning": "allowed_to_vary"}
        for var, val, tuning_val, status in (("A", 100, "optimal", "verified"), ("B", 120, "fallback", "degraded")):
            s = self.slot(var, "b0", "m1")
            s["profiles"] = {"host": {"settings": {
                "host.tuning": {"value": "optimal", "enforcement": "best_effort"},
            }}}
            self.snap["slots"][-1]["profiles"] = s["profiles"]
            self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s["profiles"])
            att = self.attempt(s, val)
            ev = self.snap["evidence"][-1]["path"]
            self.snap["checks"].append({
                "attempt_id": att["attempt_id"], "evidence_refs": [ev],
                "key": "host.tuning", "role": "host", "value": tuning_val, "status": status,
            })
        rep = self.result("A")
        self.assertEqual(len(rep["groups"]), 1)
        self.assertEqual(rep["groups"][0]["comparisons"]["B"]["difference"]["value"], 20)
        self.assertEqual(rep["groups"][0]["degraded_conditions"], {"host.tuning": ["fallback"]})

        # (b) Non-allowed_to_vary: unknown readback vs mid-run drift must NEVER share a literal "degraded" group.
        self.setUp()
        self.snap["plan"]["condition_policy"] = {}
        s_unk = self.slot("A", "b0", "m1")
        s_unk["profiles"] = {"host": {"settings": {
            "host.tuning": {"value": "optimal", "enforcement": "best_effort"},
        }}}
        self.snap["slots"][-1]["profiles"] = s_unk["profiles"]
        self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s_unk["profiles"])
        a_unk = self.attempt(s_unk, 100)
        ev_unk = self.snap["evidence"][-1]["path"]
        self.snap["checks"].append({
            "attempt_id": a_unk["attempt_id"], "evidence_refs": [ev_unk],
            "key": "host.tuning", "role": "host", "value": None, "status": "degraded",
        })

        s_drift = self.slot("B", "b0", "m1")
        s_drift["profiles"] = copy.deepcopy(s_unk["profiles"])
        self.snap["slots"][-1]["profiles"] = s_drift["profiles"]
        self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s_drift["profiles"])
        a_drift = self.attempt(s_drift, 110)
        ev_drift = self.snap["evidence"][-1]["path"]
        self.snap["checks"].append({
            "attempt_id": a_drift["attempt_id"], "evidence_refs": [ev_drift],
            "key": "host.tuning", "role": "host", "window": "preflight", "value": "mode1", "status": "degraded",
        })
        self.snap["checks"].append({
            "attempt_id": a_drift["attempt_id"], "evidence_refs": [ev_drift],
            "key": "host.tuning", "role": "host", "window": "collect", "value": "mode2", "status": "degraded",
        })
        rep2 = self.result("A")
        by_v = {o["variant_id"]: o for o in rep2["observations"]}
        self.assertEqual(by_v["A"]["eligibility"], "undetermined")
        self.assertIn("host.tuning", by_v["A"]["exclusions"])
        self.assertEqual(by_v["B"]["eligibility"], "ineligible")
        self.assertIn("host.tuning", by_v["B"]["exclusions"])
        self.assertTrue(all(
            c["difference"] is None for g in rep2["groups"] for c in g["comparisons"].values()
        ))

    def test_trend_splits_same_plan_multi_instance_by_timeout_or_instance_id(self):
        """#16 P1-6: 同计划内不同 timeout_s 或同参数不同 instance_id 各自成轨，互不作差且完成率分母精确。"""
        raw = self.root / "raw-dup"
        art = {"sha256": "9" * 64, "commits": {}}
        slots, plan_slots, attempts, evidence, metrics = [], [], [], [], []
        # Pair 1: different timeout_s (30 vs 60); Pair 2: same timeout_s (30) differing only by instance_id!
        specs = [
            ("s1", "boot-cold", 30, 100.0),
            ("s2", "boot-warm", 60, 200.0),
            ("s3", "boot-cold-dup", 30, 150.0),
        ]
        for idx, (sid, inst, timeout_s, val) in enumerate(specs, 1):
            aid = f"a{idx}"
            slot = {
                "slot_id": sid, "block_id": "b0", "instance_id": inst, "case_id": "boot",
                "case_version": 1, "case_sha256": "c" * 64, "adapter": "local", "roles": ["worker"],
                "variant_id": "main", "target_id": "w1", "artifact": art, "parameters": {},
                "timeout_s": timeout_s,
                "metrics": {"latency": {"unit": "ms", "metric_version": 1, "direction": "lower", "ratio_scale": True}},
            }
            plan_slots.append(copy.deepcopy(slot))
            slots.append({**slot, "state": "completed"})
            attempts.append({
                "attempt_id": aid, "slot_id": sid, "attempt_no": 1, "retry_of": None,
                "actual_target_id": "w1", "actual_artifact_sha256": art["sha256"],
                "completed": True, "state": "recorded", "authorized": True, "observation_end": "endpoint",
            })
            rel = f"attempts/{aid}/raw/r.json"
            payload = json.dumps({"v": val}).encode()
            (raw / rel).parent.mkdir(parents=True, exist_ok=True)
            (raw / rel).write_bytes(payload)
            evidence.append({"attempt_id": aid, "path": rel,
                             "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)})
            metrics.append({
                "attempt_id": aid, "evidence_refs": [rel], "metric_id": "latency", "metric_version": 1,
                "unit": "ms", "coverage": "complete", "reason_code": "ok", "observation_kind": "point",
                "value": val, "lower": None, "upper": None,
            })
        snap = {key: [] for key in TABLES}
        snap.update(
            revision=1, state="closed",
            plan={
                "plan_id": "p-dup", "scenario": "qemu", "pairing": "paired", "independent_unit": "block",
                "variants": {"main": {"artifact": art}}, "condition_policy": {}, "analysis_set": "primary",
                "slots": plan_slots,
            },
            slots=slots, attempts=attempts, evidence=evidence, metrics=metrics,
            events=[{"plan_id": "p-dup", "event_seq": 1, "kind": "receipt", "observed_at": "2026-12-01T00:00:00Z"}],
        )
        exp = export_snapshot(snap, raw, self.root / "exp-dup")
        tr = trend([exp])
        self.assertEqual(len(tr["series"]), 3)
        for series in tr["series"]:
            self.assertEqual(len(series["points"]), 1)
            pt = series["points"][0]
            self.assertIsNone(pt["delta_vs_previous"])
            self.assertEqual((pt["first_attempt_completed"], pt["first_attempt_denominator"]), (1, 1))

    def _make_multi_instance_export(self, dirname, plan_id, observed_at, specs):
        """构造同计划多实例快照；specs 为 (instance_id, val_or_None, slot_state, attempt_spec) 列表。"""
        raw = self.root / f"raw-{dirname}"
        art = {"sha256": hashlib.sha256(plan_id.encode()).hexdigest(), "commits": {}}
        slots, plan_slots, attempts, evidence, metrics = [], [], [], [], []
        for idx, (inst_id, val, slot_state, att_spec) in enumerate(specs, 1):
            sid = f"s{idx}"
            slot = {
                "slot_id": sid, "block_id": "b0", "instance_id": inst_id, "case_id": "boot",
                "case_version": 1, "case_sha256": "c" * 64, "adapter": "local", "roles": ["worker"],
                "variant_id": "main", "target_id": "w1", "artifact": art, "parameters": {},
                "timeout_s": 60,
                "metrics": {"latency": {"unit": "ms", "metric_version": 1, "direction": "lower", "ratio_scale": True}},
            }
            plan_slots.append(copy.deepcopy(slot))
            slots.append({**slot, "state": slot_state})
            if att_spec is not None:
                aid = f"a{idx}"
                attempts.append({
                    "attempt_id": aid, "slot_id": sid, "attempt_no": 1, "retry_of": None,
                    "actual_target_id": "w1", "actual_artifact_sha256": art["sha256"],
                    "completed": att_spec.get("completed", True), "state": "recorded",
                    "authorized": att_spec.get("authorized", True),
                    "observation_end": att_spec.get("observation_end", "endpoint"),
                })
                if val is not None:
                    rel = f"attempts/{aid}/raw/r.json"
                    payload = json.dumps({"v": val}).encode()
                    (raw / rel).parent.mkdir(parents=True, exist_ok=True)
                    (raw / rel).write_bytes(payload)
                    evidence.append({"attempt_id": aid, "path": rel,
                                     "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload)})
                    metrics.append({
                        "attempt_id": aid, "evidence_refs": [rel], "metric_id": "latency", "metric_version": 1,
                        "unit": "ms", "coverage": "complete", "reason_code": "ok", "observation_kind": "point",
                        "value": val, "lower": None, "upper": None,
                    })
        events = []
        if observed_at is not None:
            events.append({"plan_id": plan_id, "event_seq": 1, "kind": "receipt", "observed_at": observed_at})
        snap = {key: [] for key in TABLES}
        snap.update(
            revision=1, state="closed",
            plan={
                "plan_id": plan_id, "scenario": "qemu", "pairing": "paired", "independent_unit": "block",
                "variants": {"main": {"artifact": art}}, "condition_policy": {}, "analysis_set": "primary",
                "slots": plan_slots,
            },
            slots=slots, attempts=attempts, evidence=evidence, metrics=metrics, events=events,
        )
        return export_snapshot(snap, raw, self.root / f"exp-{dirname}")

    def test_omitted_artifact_components_and_control_evidence_paths(self):
        """P0-4 & P0-6: 预期组件非空但省略 actual_artifact_components 判 undetermined；控制面路径不可充当指标证据。"""
        # P0-4: slot declares expected components, attempt omits actual_artifact_components -> undetermined.
        s = self.slot("A", "b0", "m1")
        s["artifact"]["components"] = {"hyp": "a" * 64, "mgr": "b" * 64}
        self.snap["slots"][-1]["artifact"] = s["artifact"]
        self.snap["plan"]["slots"][-1]["artifact"] = copy.deepcopy(s["artifact"])
        self.attempt(s, 42)
        res = self.result()
        obs = res["observations"][0]
        self.assertEqual(obs["eligibility"], "undetermined")
        self.assertIn("artifact_components", obs["exclusions"])
        self.assertIsNone(res["groups"][0]["variants"]["A"]["median"])

        # P0-6: lifecycle.json, /cleanup/, /recovery/ cannot satisfy metric_evidence.
        for bad_rel in ("preflight.json", "preflight/facts", "lifecycle/start", "lifecycle.json", "cleanup/post.json", "recovery/reset.json", "sub/cleanup/x.json"):
            self.setUp()
            s2 = self.slot("A", "b0", "m1")
            att = self.attempt(s2, 55)
            aid = att["attempt_id"]
            full_rel = f"attempts/{aid}/raw/{bad_rel}"
            payload = b'{"status":"ctrl"}\n'
            (self.raw / full_rel).parent.mkdir(parents=True, exist_ok=True)
            (self.raw / full_rel).write_bytes(payload)
            self.snap["evidence"].append({
                "attempt_id": aid, "path": full_rel,
                "sha256": hashlib.sha256(payload).hexdigest(), "size": len(payload),
            })
            self.snap["metrics"][-1]["evidence_refs"] = [full_rel]
            res2 = self.result()
            obs2 = res2["observations"][0]
            self.assertEqual(obs2["eligibility"], "undetermined", msg=bad_rel)
            self.assertIn("metric_evidence", obs2["exclusions"], msg=bad_rel)

    def test_best_effort_default_splits_actual_values_and_aggregates_order_independently(self):
        """P1-2: 默认 best_effort 必写入 actual_conditions（拆开 optimal/off）、缺读回判 undetermined、漂移判 ineligible、降级聚合与行序无关。"""
        self.snap["plan"]["condition_policy"] = {}
        profile = {"host": {"settings": {"host.tuning": {"value": "optimal", "enforcement": "best_effort"}}}}
        # 1) Verified "optimal" vs verified "off" -> split into 2 distinct signature groups.
        for var, val, tuning_val in (("A", 100, "optimal"), ("B", 130, "off")):
            s = self.slot(var, "b0", "m1")
            s["profiles"] = copy.deepcopy(profile)
            self.snap["slots"][-1]["profiles"] = s["profiles"]
            self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s["profiles"])
            att = self.attempt(s, val)
            ev = self.snap["evidence"][-1]["path"]
            self.snap["checks"].append({
                "attempt_id": att["attempt_id"], "evidence_refs": [ev],
                "key": "host.tuning", "role": "host", "value": tuning_val, "status": "verified",
            })
        # 2) Missing readback, null readback, and unreferenced readback -> all undetermined.
        for var, check_spec in (
            ("C_miss", None),
            ("D_null", {"value": None, "evidence_refs": True}),
            ("E_unref", {"value": "optimal", "evidence_refs": False}),
        ):
            s = self.slot(var, "b0", "m1")
            s["profiles"] = copy.deepcopy(profile)
            self.snap["slots"][-1]["profiles"] = s["profiles"]
            self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s["profiles"])
            att = self.attempt(s, 110)
            ev = self.snap["evidence"][-1]["path"]
            if check_spec is not None:
                self.snap["checks"].append({
                    "attempt_id": att["attempt_id"],
                    "evidence_refs": [ev] if check_spec["evidence_refs"] else [],
                    "key": "host.tuning", "role": "host",
                    "value": check_spec["value"], "status": "verified",
                })
        # 3) Mid-run drift ("optimal" -> "off") -> ineligible conflict.
        s_drift = self.slot("F_drift", "b0", "m1")
        s_drift["profiles"] = copy.deepcopy(profile)
        self.snap["slots"][-1]["profiles"] = s_drift["profiles"]
        self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s_drift["profiles"])
        att_d = self.attempt(s_drift, 115)
        ev_d = self.snap["evidence"][-1]["path"]
        self.snap["checks"].append({
            "attempt_id": att_d["attempt_id"], "evidence_refs": [ev_d],
            "key": "host.tuning", "role": "host", "window": "preflight", "value": "optimal", "status": "verified",
        })
        self.snap["checks"].append({
            "attempt_id": att_d["attempt_id"], "evidence_refs": [ev_d],
            "key": "host.tuning", "role": "host", "window": "collect", "value": "off", "status": "verified",
        })
        res = self.result()
        by_v = {o["variant_id"]: o for o in res["observations"]}
        self.assertEqual(by_v["A"]["eligibility"], "eligible")
        self.assertEqual(by_v["B"]["eligibility"], "eligible")
        self.assertEqual(by_v["B"]["degraded_conditions"], {"host.tuning": "off"})
        for v in ("C_miss", "D_null", "E_unref"):
            self.assertEqual(by_v[v]["eligibility"], "undetermined", msg=v)
            self.assertIn("host.tuning", by_v[v]["exclusions"], msg=v)
        self.assertEqual(by_v["F_drift"]["eligibility"], "ineligible")
        self.assertIn("host.tuning", by_v["F_drift"]["exclusions"])
        actual_conds = [g["signature"]["actual_conditions"] for g in res["groups"]]
        self.assertIn({"host.tuning": "optimal"}, actual_conds)
        self.assertIn({"host.tuning": "off"}, actual_conds)

        # 4) Group degraded_conditions aggregation is order-independent (sorted list + per-variant counts).
        self.setUp()
        self.snap["plan"]["condition_policy"] = {"host.tuning": "allowed_to_vary"}
        for var, vals in (("A", ["zebra", "alpha"]), ("B", ["middle", "alpha"])):
            for idx, tv in enumerate(vals):
                s = self.slot(var, f"b{idx}", "m1")
                s["profiles"] = copy.deepcopy(profile)
                self.snap["slots"][-1]["profiles"] = s["profiles"]
                self.snap["plan"]["slots"][-1]["profiles"] = copy.deepcopy(s["profiles"])
                att = self.attempt(s, 100 + idx)
                ev = self.snap["evidence"][-1]["path"]
                self.snap["checks"].append({
                    "attempt_id": att["attempt_id"], "evidence_refs": [ev],
                    "key": "host.tuning", "role": "host", "value": tv, "status": "degraded",
                })
        rep_fwd = self.result()
        self.snap["metrics"] = list(reversed(self.snap["metrics"]))
        self.snap["revision"] += 1
        rep_rev = report([self.save("degraded-rev")])["plans"][0]
        self.assertEqual(rep_fwd["groups"][0]["degraded_conditions"], {"host.tuning": ["alpha", "middle", "zebra"]})
        self.assertEqual(rep_fwd["groups"][0]["degraded_conditions"], rep_rev["groups"][0]["degraded_conditions"])
        self.assertEqual(
            rep_fwd["groups"][0]["degraded_conditions_by_variant"],
            rep_rev["groups"][0]["degraded_conditions_by_variant"],
        )

    def test_trend_prescans_multi_instance_partial_failures_consistently(self):
        """P1-1: 预扫全部冻结计划格使多实例部分失败跨计划一致按 instance_id 拆轨，永不跨实例求差且单点唯一。"""
        fail_att = {"completed": False, "observation_end": "interrupted"}
        ok_att = {"completed": True, "observation_end": "endpoint"}
        # Scenario A: p1: i=10, j=100; p2: i=12, j=fail; p3: i=14, j=110.
        p1 = self._make_multi_instance_export("mi-1", "p1", "2026-12-01T00:00:00Z", [
            ("i", 10.0, "completed", ok_att), ("j", 100.0, "completed", ok_att),
        ])
        p2 = self._make_multi_instance_export("mi-2", "p2", "2026-12-02T00:00:00Z", [
            ("i", 12.0, "completed", ok_att), ("j", None, "exhausted", fail_att),
        ])
        p3 = self._make_multi_instance_export("mi-3", "p3", "2026-12-03T00:00:00Z", [
            ("i", 14.0, "completed", ok_att), ("j", 110.0, "completed", ok_att),
        ])
        tr_a = trend([p1, p2, p3])
        self.assertEqual(len(tr_a["series"]), 2)
        by_inst_a = {s["signature"]["instance_id"]: s["points"] for s in tr_a["series"]}
        self.assertEqual(set(by_inst_a), {"i", "j"})
        for inst, pts in by_inst_a.items():
            keys = [(p["plan_id"], p["variant_id"]) for p in pts]
            self.assertEqual(len(keys), len(set(keys)), msg=f"duplicate point in {inst}")
        self.assertEqual([p["plan_id"] for p in by_inst_a["i"]], ["p1", "p2", "p3"])
        self.assertEqual([p["delta_vs_previous"] for p in by_inst_a["i"]], [None, 2.0, 2.0])
        self.assertEqual([p["plan_id"] for p in by_inst_a["j"]], ["p1", "p2", "p3"])
        self.assertTrue(by_inst_a["j"][1]["failed_before_metrics"])
        self.assertIsNone(by_inst_a["j"][1]["delta_vs_previous"])
        self.assertIsNone(by_inst_a["j"][2]["delta_vs_previous"])

        # Scenario B: p5: i=20, j=fail; p6: i=fail, j=30 -> never cross instances for delta_vs_previous!
        p5 = self._make_multi_instance_export("mi-5", "p5", "2026-12-05T00:00:00Z", [
            ("i", 20.0, "completed", ok_att), ("j", None, "exhausted", fail_att),
        ])
        p6 = self._make_multi_instance_export("mi-6", "p6", "2026-12-06T00:00:00Z", [
            ("i", None, "exhausted", fail_att), ("j", 30.0, "completed", ok_att),
        ])
        tr_b = trend([p5, p6])
        self.assertEqual(len(tr_b["series"]), 2)
        by_inst_b = {s["signature"]["instance_id"]: s["points"] for s in tr_b["series"]}
        self.assertEqual(set(by_inst_b), {"i", "j"})
        for inst, pts in by_inst_b.items():
            keys = [(p["plan_id"], p["variant_id"]) for p in pts]
            self.assertEqual(len(keys), len(set(keys)), msg=f"duplicate point in {inst}")
            self.assertTrue(all(p["delta_vs_previous"] is None for p in pts), msg=inst)
        self.assertEqual(by_inst_b["i"][0]["median"]["value"], 20.0)
        self.assertTrue(by_inst_b["i"][1]["failed_before_metrics"])
        self.assertTrue(by_inst_b["j"][0]["failed_before_metrics"])
        self.assertEqual(by_inst_b["j"][1]["median"]["value"], 30.0)

    def test_trend_distinguishes_pending_unstarted_and_guards_missing_or_tied_timestamps(self):
        """P1-8: 区分 pending/unstarted 与 failed_before_metrics；缺失或打平时间戳禁止计算 delta_vs_previous。"""
        ok_att = {"completed": True, "observation_end": "endpoint"}
        # 1) Pending (unstarted pending + in-flight ongoing) vs cancelled unstarted vs true failed_before_metrics.
        p_ok = self._make_multi_instance_export("st-1", "p-ok", "2026-12-01T00:00:00Z", [
            ("boot", 100.0, "completed", ok_att),
        ])
        p_pending_unstarted = self._make_multi_instance_export("st-2", "p-pend-new", "2026-12-02T00:00:00Z", [
            ("boot", None, "pending", None),
        ])
        p_pending_live = self._make_multi_instance_export("st-3", "p-pend-live", "2026-12-03T00:00:00Z", [
            ("boot", None, "running", {"completed": False, "observation_end": None}),
        ])
        p_cancelled = self._make_multi_instance_export("st-4", "p-cancel", "2026-12-04T00:00:00Z", [
            ("boot", None, "cancelled", None),
        ])
        p_failed = self._make_multi_instance_export("st-5", "p-fail", "2026-12-05T00:00:00Z", [
            ("boot", None, "exhausted", {"completed": False, "observation_end": "interrupted"}),
        ])
        tr_state = trend([p_ok, p_pending_unstarted, p_pending_live, p_cancelled, p_failed])
        self.assertEqual(len(tr_state["series"]), 1)
        by_pid = {p["plan_id"]: p for p in tr_state["series"][0]["points"]}
        self.assertFalse(by_pid["p-pend-new"]["failed_before_metrics"])
        self.assertTrue(by_pid["p-pend-new"]["pending"])
        self.assertTrue(by_pid["p-pend-new"]["unstarted"])
        self.assertFalse(by_pid["p-pend-live"]["failed_before_metrics"])
        self.assertTrue(by_pid["p-pend-live"]["pending"])
        self.assertFalse(by_pid["p-pend-live"]["unstarted"])
        self.assertFalse(by_pid["p-cancel"]["failed_before_metrics"])
        self.assertFalse(by_pid["p-cancel"]["pending"])
        self.assertTrue(by_pid["p-cancel"]["unstarted"])
        self.assertTrue(by_pid["p-fail"]["failed_before_metrics"])
        self.assertFalse(by_pid["p-fail"]["pending"])
        md = format_trend_markdown(tr_state)
        self.assertIn("0/1 (pending)", md)
        self.assertIn("0/1 (unstarted)", md)
        self.assertIn("0/1 (no_metrics)", md)

        # 2) Missing timestamp & timezone-equivalent tied timestamps suppress delta_vs_previous.
        t1 = self._make_multi_instance_export("ts-1", "t1", "2026-12-01T01:00:00Z", [
            ("boot", 100.0, "completed", ok_att),
        ])
        t2 = self._make_multi_instance_export("ts-2", "t2", "2026-12-01T02:00:00Z", [
            ("boot", 110.0, "completed", ok_att),
        ])
        t3 = self._make_multi_instance_export("ts-3", "t3", "2026-12-01T10:00:00+08:00", [  # 02:00Z tie!
            ("boot", 120.0, "completed", ok_att),
        ])
        t4 = self._make_multi_instance_export("ts-4", "t4", "2026-12-01T03:00:00Z", [
            ("boot", 130.0, "completed", ok_att),
        ])
        t5 = self._make_multi_instance_export("ts-5", "t5", "2026-12-01T04:00:00Z", [
            ("boot", 145.0, "completed", ok_att),
        ])
        t6 = self._make_multi_instance_export("ts-6", "t6", None, [  # timestamp_missing=True
            ("boot", 160.0, "completed", ok_att),
        ])
        tr_ts = trend([t6, t5, t4, t3, t2, t1], reference="t1/main")
        by_t = {p["plan_id"]: p for p in tr_ts["series"][0]["points"]}
        self.assertTrue(by_t["t2"]["timestamp_tied"])
        self.assertTrue(by_t["t3"]["timestamp_tied"])
        self.assertIsNone(by_t["t2"]["delta_vs_previous"])
        self.assertIsNone(by_t["t3"]["delta_vs_previous"])
        self.assertIsNone(by_t["t4"]["delta_vs_previous"])  # predecessor was tied
        self.assertEqual(by_t["t5"]["delta_vs_previous"], 15.0)  # t4 -> t5 strictly ordered
        self.assertTrue(by_t["t6"]["timestamp_missing"])
        self.assertIsNone(by_t["t6"]["delta_vs_previous"])
        self.assertEqual(by_t["t6"]["delta_vs_reference"], 60.0)

    def test_large_int_clock_domain_component_hex_and_relative_interval_reasons(self):
        """P1-11 & P2-1: 10**400 不触发 OverflowError；clock_domain 与组件摘要格式受控校验；相对区间缺失原因可定位。"""
        # P2-1: 10**400 accepted without OverflowError in measurements.py and full report().
        huge = 10 ** 400
        validate_values("point", huge, None, None, "big_counter")
        validate_values("interval", None, huge, huge + 5, "big_interval")
        self.attempt(self.slot("A", "b0", "m1"), huge)
        res_big = self.result()
        self.assertEqual(res_big["groups"][0]["variants"]["A"]["median"]["value"], huge)

        # P1-11: invalid clock_domain raises controlled ValueError in both export/links.py and observations.py.
        self.setUp()
        self.attempt(self.slot("A", "b0", "m1"), 10)
        self.snap["metrics"][-1]["clock_domain"] = 1
        with self.assertRaisesRegex(ValueError, "invalid clock_domain"):
            self.save("bad-clock-int")
        with self.assertRaisesRegex(ValueError, "invalid clock_domain"):
            list(classify_observations(self.snap))
        self.snap["metrics"][-1]["clock_domain"] = "   "
        with self.assertRaisesRegex(ValueError, "invalid clock_domain"):
            list(classify_observations(self.snap))

        # P1-11: invalid actual_artifact_components hex format rejected in export/links.py and marked conflict in observations.py.
        self.setUp()
        s = self.slot("A", "b0", "m1")
        s["artifact"]["components"] = {"hyp": "a" * 64}
        self.snap["slots"][-1]["artifact"] = s["artifact"]
        self.snap["plan"]["slots"][-1]["artifact"] = copy.deepcopy(s["artifact"])
        att = self.attempt(s, 10)
        att["actual_artifact_components"] = {"hyp": "not-a-valid-sha256"}
        with self.assertRaisesRegex(ValueError, "invalid actual_artifact_components"):
            self.save("bad-comp-hex")
        obs_bad = list(classify_observations(self.snap))[0][1]
        self.assertEqual(obs_bad["eligibility"], "ineligible")
        self.assertIn("artifact_component:hyp", obs_bad["exclusions"])

        # P1-11: relative_interval_reason explains why relative_bootstrap_95pct_interval is None.
        # (a) ratio_scale_not_declared
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        for i in range(6):
            sr = self.slot("ref", f"b{i}", "m1")
            sr["metrics"]["latency"]["ratio_scale"] = False
            self.snap["slots"][-1]["metrics"] = sr["metrics"]
            self.snap["plan"]["slots"][-1]["metrics"] = copy.deepcopy(sr["metrics"])
            self.attempt(sr, 100 + i)
            sc = self.slot("cand", f"b{i}", "m1")
            sc["metrics"]["latency"]["ratio_scale"] = False
            self.snap["slots"][-1]["metrics"] = sc["metrics"]
            self.snap["plan"]["slots"][-1]["metrics"] = copy.deepcopy(sc["metrics"])
            self.attempt(sc, 110 + i)
        comp_noratio = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp_noratio["relative_bootstrap_95pct_interval"])
        self.assertEqual(comp_noratio["relative_interval_reason"], "ratio_scale_not_declared")

        # (b) non_positive_reference_sample
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        for i in range(6):
            self.attempt(self.slot("ref", f"b{i}", "m1"), 0 if i == 0 else 100 + i)
            self.attempt(self.slot("cand", f"b{i}", "m1"), 110 + i)
        comp_nonpos = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp_nonpos["relative_bootstrap_95pct_interval"])
        self.assertEqual(comp_nonpos["relative_interval_reason"], "non_positive_reference_sample")

        # (c) interval_observations_present
        self.setUp()
        self.snap["plan"]["independent_unit"] = "block"
        for i in range(6):
            self.attempt(self.slot("ref", f"b{i}", "m1"), (100 + i, 105 + i))
            self.attempt(self.slot("cand", f"b{i}", "m1"), (110 + i, 115 + i))
        comp_iv = self.result("ref")["groups"][0]["comparisons"]["cand"]
        self.assertIsNone(comp_iv["relative_bootstrap_95pct_interval"])
        self.assertEqual(comp_iv["relative_interval_reason"], "interval_observations_present")

    def test_only_confirmed_cleanup_enters_estimates(self):
        """完成率保留已达终点的首试。待清理读数只有在后续修订核实恢复后才进入统计。"""
        for outcome in ("verified", "partial"):
            with self.subTest(outcome=outcome):
                self.setUp()
                self.snap["state"] = "draining"
                attempt = self.attempt(self.slot("A", "b0"), 7)
                attempt.update(cleanup_state="held_unknown", state="held_unknown")
                held = self.save("held")
                interim = report([held])["plans"][0]
                self.assertTrue(interim["provisional"])
                self.assertEqual(interim["cleanup_pending_attempts"], 1)
                self.assertIn("cleanup_pending", interim["observations"][0]["exclusions"])
                self.assertEqual(interim["coverage"]["first_attempt"]["completed"], 1)
                self.assertIsNone(interim["groups"][0]["variants"]["A"]["median"])
                summary = trend([held])
                point = summary["series"][0]["points"][0]
                self.assertTrue(point["cleanup_pending"])
                self.assertFalse(point["finalized"])
                self.assertIsNone(point["median"])
                self.assertIn("待清理", format_trend_markdown(summary))
                self.snap.update(revision=2, state="closed")
                attempt.update(cleanup_state=outcome, state="recorded")
                final = self.save("final")
                point, = trend([final, held])["series"][0]["points"]
                self.assertTrue(point["finalized"])
                self.assertFalse(point["cleanup_pending"])
                self.assertEqual(point["revision"], 2)
                self.assertEqual(point["median"], {"kind": "point", "value": 7} if outcome == "verified" else None)

    def test_same_artifact_aliases_need_unambiguous_reference(self):
        art = {"sha256": "d" * 64, "samples": [{"value": 2}]}
        snapshot = self._make_trend_export("aliases", "p", {"a": art, "b": art})
        for command in (report, trend):
            self.assertEqual(command([snapshot], "ddddddd")["status"], "ambiguous_reference")
            self.assertEqual(command([snapshot], "p/b")["status"], "ok")

    def test_complete_without_metric_is_distinct_from_failure(self):
        snapshot = self._make_multi_instance_export("empty", "p", None, [("boot", None, "completed", {})])
        summary = trend([snapshot])
        point, = summary["series"][0]["points"]
        self.assertTrue(point["completed_without_metric"])
        self.assertFalse(point["failed_before_metrics"])
        self.assertEqual(point["first_attempt_completed"], 1)
        self.assertIn("missing_metric", format_trend_markdown(summary))

    def test_condition_groups_count_their_own_slots_and_break_across_unknown_failure(self):
        """不同读回拆组时，每个分母只含本组的格，缺测归属不清时各组均不能跨过缺测求差。"""
        exports = []
        for i, samples in enumerate([[(10, "x"), (20, "y")], [(None, "unknown")], [(30, "x")]], 1):
            self.raw = self.root / f"raw-{i}"
            self.snap = {**self.snap, **{key: [] for key in TABLES}}
            self.snap.update(state="closed", plan={**self.snap["plan"], "plan_id": f"p{i}", "slots": []})
            self.snap["events"] = [dict(event_seq=1, kind="receipt", observed_at=f"2026-01-0{i}T00:00:00Z")]
            for idx, (value, mode) in enumerate(samples):
                self.attempt(self.slot("A", str(idx)), value, condition=mode, completed=value is not None)
                self.snap["slots"][-1]["state"] = "exhausted" if value is None else "completed"
            exports.append(self.save(f"condition-{i}"))
        summary = trend(exports[::-1], reference="p1/A")
        self.assertEqual(summary["plans"]["p1"]["first_attempt"]["denominator"], 2)
        groups = {s["signature"]["actual_conditions"].get("worker.mode"): s["points"]
                  for s in summary["series"]}
        for key in ("x", "y"):
            self.assertEqual(groups[key][0]["first_attempt_denominator"], 1)
        self.assertTrue(groups[None][0]["failed_before_metrics"])
        self.assertIsNone(groups["x"][-1]["delta_vs_previous"])
        self.assertEqual(groups["x"][-1]["delta_vs_reference"], 20)

    def test_even_sample_integer_aggregation_and_large_percentiles(self):
        """偶数样本不能把完全相同的整数舍入到邻近值，四分位距应在精确减法后发布。"""
        for number in (2**53 + 1, 10**400):
            with self.subTest(number=number):
                self.setUp()
                self.snap["plan"]["independent_unit"] = "block"
                for idx in range(2):
                    self.attempt(self.slot("A", str(idx)), number)
                    self.attempt(self.slot("B", str(idx)), number + idx * 2)
                snapshot = self.save()
                group = report([snapshot], "A")["plans"][0]["groups"][0]
                self.assertEqual(group["comparisons"]["B"]["difference"]["value"], 1)
                self.assertEqual(group["variants"]["B"]["iqr"], 1)
                points = trend([snapshot])["series"][0]["points"]
                self.assertEqual([p["median"]["value"] for p in points], [number, number + 1])
                self.assertIsInstance(points[0]["median"]["value"], int)
                self.assertIn(str(number), format_trend_markdown(trend([snapshot])))

    def test_unrepresentable_fraction_never_silently_rounds_to_an_integer(self):
        self.snap["plan"]["independent_unit"] = "block"
        for idx in range(2):
            self.attempt(self.slot("A", str(idx)), 2**60 + idx)
        snapshot = self.save()
        for command in (report, trend):
            with self.assertRaisesRegex(ValueError, "precision"):
                command([snapshot])

    def test_structured_units_and_transitive_pair_membership(self):
        """展示标识中的分隔符不会合并不同设备，传递共享的启动归为一簇。"""
        self.snap["plan"]["independent_unit"] = "host_boot"
        for index, (target, cand_boot, ref_boot) in enumerate([
            ("m", "a::boot:b", "x"),
            ("m::boot:a", "b", "x"),
            ("m", "x", "y"),
            ("m", "z", "y"),
        ]):
            self.attempt(self.slot("base", str(index), target), 10)["host_boot_id"] = ref_boot
            self.attempt(self.slot("cand", str(index), target), 11)["host_boot_id"] = cand_boot
        group = self.result("base")["groups"][0]
        self.assertEqual(group["variants"]["cand"]["independent_units"], 4)
        self.assertEqual(group["comparisons"]["cand"]["unit_members"], [
            {"actual_target_id": "m", "block_ids": ["0", "2", "3"], "host_boot_ids": ["a::boot:b", "x", "y", "z"]},
            {"actual_target_id": "m::boot:a", "block_ids": ["1"], "host_boot_ids": ["b", "x"]},
        ])

    def test_host_metric_survives_guest_missing_evidence(self):
        """一次运行可证明 Host 已就绪。Guest 专属前提缺失时只影响依赖它们的指标。"""
        slot = self.slot("A", "boot")
        self.snap["plan"]["condition_policy"]["guest.ready"] = "record_only"
        slot["artifact"]["components"] = {"host": "a" * 64, "guest": "b" * 64}
        host = slot["metrics"]["latency"]
        host.update(required_components=["host"], start_event="started", end_event="host_ready",
                    allowed_observation_kinds=["point"])
        slot["metrics"]["guest"] = dict(host, required_conditions=["guest.ready"],
                                        required_components=["host", "guest"], end_event="guest_ready")
        self.snap["plan"]["slots"][0] = copy.deepcopy(slot)
        attempt = self.attempt(slot, 7, completed=False)
        attempt["actual_artifact_components"] = {"host": "a" * 64}
        host_row = self.snap["metrics"][0]
        host_row.update(start_event="started", end_event="host_ready")
        self.snap["metrics"].append(dict(host_row, metric_id="guest", value=8, end_event="guest_ready"))

        snapshot = self.save()
        plan, = report([snapshot])["plans"]
        host_row_result, guest_row_result = plan["observations"]
        self.assertEqual(host_row_result["exclusions"], [])
        self.assertEqual(guest_row_result["eligibility"], "undetermined")
        self.assertCountEqual(guest_row_result["exclusions"], ["guest.ready", "artifact_component:guest"])
        points = {s["signature"]["metric_id"]: s for s in trend([snapshot])["series"]}
        self.assertEqual(points["latency"]["points"][0]["median"]["value"], 7)
        self.assertIsNone(points["guest"]["points"][0]["median"])
        self.assertEqual(points["guest"]["signature"]["required_conditions"], ["guest.ready"])
        self.assertEqual(points["latency"]["signature"]["required_components"], ["host"])
        self.assertEqual(points["latency"]["signature"]["allowed_observation_kinds"], ["point"])
        self.assertEqual(points["latency"]["signature"]["end_event"], "host_ready")

        # 补齐 Guest 专属证据后，两个指标都继续受全局条件与总摘要约束。
        attempt["actual_artifact_components"]["guest"] = "b" * 64
        self.snap["checks"].append(dict(self.snap["checks"][0], key="guest.ready", value=True, metric_id="guest"))
        rows = list(classify_observations(self.snap))
        self.assertFalse(any(row["exclusions"] for _, row in rows))
        self.assertEqual(rows[1][0]["actual_conditions"], {"worker.mode": "same", "guest.ready": True})
        self.snap["checks"].pop(0)
        attempt["actual_artifact_sha256"] = "c" * 64
        for _, row in classify_observations(self.snap):
            self.assertCountEqual(row["exclusions"], ["worker.mode", "artifact_identity"])

    def test_declared_events_and_kinds_control_metric_eligibility(self):
        slot = self.slot("A", "boot")
        slot["metrics"]["latency"].update(start_event="begin", end_event="ready", allowed_observation_kinds=["point"])
        self.attempt(slot, 1)
        self.assertEqual(next(classify_observations(self.snap))[1]["eligibility"], "undetermined")
        self.snap["metrics"][0].update(start_event="begin", end_event="exit", observation_kind="interval",
                                       value=None, lower=0, upper=1)
        _, row = next(classify_observations(self.snap))
        self.assertEqual(row["eligibility"], "ineligible")
        self.assertCountEqual(row["exclusions"], ["end_event", "observation_kind"])

    def test_retry_cannot_supply_a_missing_first_attempt_metric(self):
        slot = self.slot("A", "b0")
        self.attempt(slot, None, completed=False)
        self.attempt(slot, 1)
        self.snap.update(state="closed")
        snapshot = self.save()
        self.assertEqual(report([snapshot])["plans"][0]["coverage"]["after_retries"]["completed"], 1)
        point, = trend([snapshot])["series"][0]["points"]
        self.assertTrue(point["failed_before_metrics"])
        self.assertEqual(point["missing_metric_slots"], 1)
        self.assertEqual(point["sample_blocks"], 0)

    def test_provisional_revision_has_descriptive_values_only(self):
        self.attempt(self.slot("A", "b0"), 11)
        snapshots = []
        for day, state in enumerate(("closed", "running", "closed"), 1):
            pid = f"p{day}"
            self.snap["plan"]["plan_id"] = pid
            self.snap.update(state=state, revision=day)
            self.snap["events"] = [dict(event_seq=1, kind="receipt", observed_at=f"2026-02-0{day}T00:00:00Z")]
            snapshots.append(self.save(pid))
        _, interim, final = trend(snapshots, "p1/A")["series"][0]["points"]
        self.assertEqual(interim["median"]["value"], 11)
        self.assertIsNone(interim["delta_vs_reference"])
        self.assertIsNone(interim["delta_vs_previous"])
        self.assertIsNone(final["delta_vs_previous"])
        self.assertEqual(final["delta_vs_reference"], 0)

    def test_overflowing_float_difference_is_an_analysis_error(self):
        for variant, value in (("A", -1e308), ("B", 1e308)):
            self.attempt(self.slot(variant, "one"), value)
        self.snap["state"] = "closed"
        snapshot = self.save()
        for command in (report, trend):
            with self.assertRaisesRegex(ValueError, "finite floating-point range"):
                command([snapshot], "A")

    def test_variant_factors_must_be_observed_without_splitting_pairs(self):
        self.snap["plan"]["condition_policy"]["guest.mode"] = "allowed_to_vary"
        for variant, mode, value in [("a", "absent", 4), ("b", "idle", 7)]:
            slot = self.slot(variant, "b1")
            for table in (self.snap, self.snap["plan"]):
                table["slots"][-1]["variant_conditions"] = {"guest.mode": mode}
            self.snap["plan"]["variants"][variant]["variant_conditions"] = {"guest.mode": mode}
            self.attempt(slot, value)
            self.snap["checks"].append(dict(self.snap["checks"][-1], key="guest.mode", value=mode))
        rows = list(classify_observations(self.snap))
        self.assertEqual(rows[0][0], rows[1][0])
        self.assertEqual([r["exclusions"] for _, r in rows], [[], []])
        self.snap["checks"][-1]["value"] = "cpu"
        self.assertIn("guest.mode", list(classify_observations(self.snap))[-1][1]["exclusions"])
        self.snap["checks"].pop()
        self.assertEqual(list(classify_observations(self.snap))[-1][1]["eligibility"], "undetermined")
