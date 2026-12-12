"""验证执行账本的重试、资源互斥、证据归档及强制终止后的恢复行为。

多数用例按顺序提供适配器回执。中断测试在独立子进程运行控制器，用同步到文件的
操作标识表示接收方确实启动过，供父进程恢复时核对。
"""
from contextlib import closing
import copy
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import signal
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

from xhyper_bench.engine import Engine


def plan(targets=("unit-1",), budget=1):
    """为每个目标建立一个独立区组及一个计划格，用随机 UUID 区分各次登记。

    Args:
        targets: 按计划格顺序排列的目标名。同名目标共享引擎的隐式独占资源。
        budget: 写入 max_attempts_per_slot 的每格尝试次数上限。

    Returns:
        能直接传给 Engine.run 的冻结计划字典。
    """
    return dict(schema_version=1, plan_id=str(uuid.uuid4()), scenario="test",
                pairing="independent", analysis_set="primary", condition_policy={},
                max_attempts_per_slot=budget, variants={"one": {}}, slots=[
                    dict(slot_id=f"s{i}", target_id=target, resources=[], variant_id="one",
                         block_id=f"b{i}", case_id="test", case_version=1, adapter="test",
                         timeout_s=3, parameters={}, profiles={}, artifact={})
                    for i, target in enumerate(targets)])


def receipt(completed=True):
    """生成含一条点值、一个环境检查和一份固定原始字节的回执。

    Args:
        completed: 为真时记录 endpoint 和退出码 0，为假时记录 target_exit 和退出码 33。

    Returns:
        清理已确认、数值为 7 且能通过协议校验的可修改字典。
    """
    return dict(completed=completed, observation_end="endpoint" if completed else "target_exit",
                start_state="confirmed", target_state="exited", target_exit=0 if completed else 33,
                actual_target_id="observed-unit", cleanup_state="verified",
                metrics=[dict(metric_id="count", metric_version=1, unit="count", observation_kind="point",
                              value=7, lower=None, upper=None, coverage="complete", reason_code="observed")],
                checks=[dict(key="marker", value="ok")], evidence={"device/raw.bin": b"\x00\xfe"})


class Scripted:
    """按同一预设序列响应首次执行和恢复查询，分别保存两种调用的原请求。

    Attributes:
        results: 尚待消费的回执、异常或 None 的迭代器。
        calls: 传给 apply 的请求，记录控制端实际发送次数。
        queries: 传给 inspect 的请求，用于核对恢复时的操作身份。
    """
    def __init__(self, *results):
        """准备供两个后端方法共同消费的结果序列。

        Args:
            *results: 按调用先后排列的响应，每次 apply 或 inspect 取出一项。
        """
        self.results = iter(results)
        self.calls = []
        self.queries = []

    def apply(self, op):
        """保存执行请求并消费一项预设结果，支持模拟发送后失去确认。

        Args:
            op: 由引擎提供的已发出操作请求。

        Returns:
            对应的预设回执或 None。

        Raises:
            Exception: 当前预设项是异常实例，按原样抛出。
            StopIteration: 调用次数超过预设响应数。
        """
        self.calls.append(op)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result

    def inspect(self, op):
        """保存只读查询并返回下一项结果，用于检查恢复是否重发请求。

        Args:
            op: 引擎希望核对的原操作请求。

        Returns:
            预设序列中与本次查询对应的一项。

        Raises:
            StopIteration: 预设响应已经耗尽。
        """
        self.queries.append(op)
        return next(self.results)


def blocked_controller(root, p, boundary, ready, release):
    """在子进程执行一个计划，在选定的持久化边界通知父进程并暂停。

    Args:
        root: 实验状态目录，同时容纳接收方独立记录的 starts 文件。
        p: 要运行的单格计划。
        boundary: 注入暂停的阶段，取 prepared、issued、started 或 raw_published。
        ready: 子进程到达指定阶段时设置的多进程事件。
        release: 子进程在测试边界等待的事件，等待有时限以便测试失败时退出。
    """
    # The sender may die before/after the independent receiver records a start.
    from xhyper_bench.engine import attempts, evidence

    class Receiver:
        """模拟接收方，把实际启动写入独立文件，使父进程可从启动事实与账本交叉核验。"""
        def apply(self, op):
            """在启动前或启动后停住，按选定边界让父进程终止控制端。

            Args:
                op: 待执行请求，其 operation_id 被写入并同步到 starts 文件。

            Returns:
                若正常越过暂停点，返回一份成功回执。
            """
            if boundary == "issued":
                ready.set()
                release.wait(15)
            with (Path(root) / "starts").open("a") as f:
                f.write(op["operation_id"] + "\n")
                f.flush()
                os.fsync(f.fileno())
            if boundary == "started":
                ready.set()
                release.wait(15)
            return receipt()

    issue = attempts.issue
    publish = evidence.publish_file

    def issue_and_pause(db, attempt, operation):
        """在 prepared 已持久化而 issue 尚未开始时注入暂停，再委托原 issue。

        Args:
            db: 尝试所属账本连接。
            attempt: 已登记的尝试字典。
            operation: 该尝试的 prepared 操作。
        """
        if boundary == "prepared":
            ready.set()
            release.wait(15)
        issue(db, attempt, operation)

    def publish_and_pause(path, data):
        """在证据字节已发布而索引尚未提交时设置暂停点。

        Args:
            path: 将传给原发布函数的文件路径，仅对名为 raw.bin 的目标注入暂停。
            data: 原函数按原样发布的字节。
        """
        publish(path, data)
        if boundary == "raw_published" and path.name == "raw.bin":
            ready.set()
            release.wait(15)

    with patch.object(attempts, "issue", issue_and_pause), patch.object(evidence, "publish_file", publish_and_pause):
        Engine(root).run(p, {"test": Receiver()})


class EngineTests(unittest.TestCase):
    """使用真实临时账本、文件锁和证据目录检验执行状态及恢复结果。

    Attributes:
        root: 每个测试独有的临时状态根目录。
        engine: 在此目录初始化的执行引擎。
    """
    def setUp(self):
        """为每个用例新建临时目录和引擎，测试结束时自动清理。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.engine = Engine(self.root)

    def test_retries_preserve_attempts_and_exit_and_do_not_reopen_closed(self):
        """令首试以 33 退出、重试以 0 退出，核验两次尝试的编号、归属、退出码和证据。

        检查事件、散列和文件长度，重复 run 或 resume 应返回原快照。同一 UUID 改计划应报错，
        另一个只允许一次尝试的计划发生相同失败时应进入 exhausted。
        """
        p = plan(budget=2)
        a = Scripted(receipt(False), receipt())
        s = self.engine.run(p, {"test": a})
        self.assertEqual(s["state"], "closed")
        self.assertEqual(s["slots"][0]["state"], "completed")
        a1, a2 = s["attempts"]
        self.assertEqual(a2["retry_of"], a1["attempt_id"])
        self.assertEqual([a1["target_exit"], a2["target_exit"]], [33, 0])
        self.assertEqual(a2["actual_target_id"], "observed-unit")
        self.assertEqual([a1["attempt_no"], a2["attempt_no"]], [1, 2])
        self.assertEqual(self.engine.resume(p["plan_id"], {}), s)
        self.assertEqual(self.engine.run(p, {}), s)
        self.assertEqual(len(s["evidence"]), 2)
        for evidence in s["evidence"]:
            data = (self.root / "runs" / p["plan_id"] / evidence["path"]).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), evidence["sha256"])
            self.assertEqual(len(data), evidence["size"])
        by_a = {r["attempt_id"]: r for r in s["evidence"]}
        for row in s["metrics"] + s["checks"]:
            self.assertEqual(row["evidence_refs"], [by_a[row["attempt_id"]]["path"]])
            event = s["events"][row["event_refs"][0] - 1]
            self.assertEqual(event["operation_id"], row["operation_id"])
        p["scenario"] = "different"
        with self.assertRaisesRegex(ValueError, "different content"):
            self.engine.run(p, {})
        p2 = plan()
        s = self.engine.run(p2, {"test": Scripted(receipt(False))})
        self.assertEqual(s["slots"][0]["state"], "exhausted")

    def test_ack_loss_keeps_claims_reconciles_without_send_and_preserves_independent_work(self):
        """注入回执丢失，并让第二个计划竞争同一资源，检查未知操作如何阻挡后继。

        独立格仍应完成，竞争方不应取得部分资源。原操作在两次 inspect 中收到 None 和有效回执，
        均使用原请求，且不会再次 apply。互斥资源释放后，竞争计划可以完成。
        """
        p = plan(("first", "independent"))
        p["slots"][0]["resources"] = ["peer"]
        a = Scripted(ConnectionError("local secret"), receipt())
        s = self.engine.run(p, {"test": a})
        self.assertEqual([r["state"] for r in s["slots"]], ["held_unknown", "completed"])
        self.assertIsNone(s["attempts"][0]["target_exit"])
        self.assertNotIn("local secret", str(s))
        p2 = plan(("other", "free"))
        p2["slots"][0]["resources"] = ["also-free", "peer"]
        other = self.engine.run(p2, {"test": Scripted(receipt())})
        self.assertEqual([r["state"] for r in other["slots"]], ["waiting", "completed"])
        self.assertEqual(len(other["attempts"]), 1)
        with closing(sqlite3.connect(self.root / "state.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM claims WHERE name='also-free'").fetchone()[0], 0)
        b = Scripted(None, receipt())
        s = self.engine.resume(p["plan_id"], {"test": b})
        self.assertEqual(s["state"], "draining")
        s = self.engine.resume(p["plan_id"], {"test": b})
        self.assertEqual(s["state"], "closed")
        self.assertEqual(len(b.calls), 0)
        self.assertEqual(a.calls[0], b.queries[0])
        self.assertEqual(b.queries[0], b.queries[1])
        other = self.engine.resume(p2["plan_id"], {"test": Scripted(receipt())})
        self.assertEqual(other["state"], "closed")

    def test_block_order_and_shared_resources_do_not_allow_overtaking(self):
        """用未确认操作占住首格目标，验证同区组及共享磁盘的后续格等待，独立格继续。

        释放占用后恢复计划，检查剩余目标按冻结顺序执行且计划关闭。
        """
        owner = plan(("taken",))
        self.engine.run(owner, {"test": Scripted(None)})
        p = plan(("taken", "next", "shared", "independent"))
        p["slots"][0]["resources"] = ["disk-a"]
        p["slots"][1]["block_id"] = p["slots"][0]["block_id"]
        p["slots"][2]["resources"] = ["disk-a"]
        a = Scripted(receipt())
        s = self.engine.run(p, {"test": a})
        self.assertEqual([r["reason"] for r in s["slots"]],
                         ["resource_busy", "predecessor_unresolved", "predecessor_unresolved", None])
        self.assertEqual([r["slot"]["target_id"] for r in a.calls], ["independent"])
        self.engine.resume(owner["plan_id"], {"test": Scripted(receipt())})
        a = Scripted(receipt(), receipt(), receipt())
        s = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual([r["slot"]["target_id"] for r in a.calls], ["taken", "next", "shared"])
        self.assertEqual(s["state"], "closed")

    def test_receipt_artifact_hash_is_validated_separately_from_measurements(self):
        """分别提供合法、非法和缺失的实际产物散列，检查身份记录和数值证据。

        合法值应保留，非法值应置空并记录原因，缺失值保持未知。三种情况下合法测量均为 7。
        """
        for expected, claimed in [("a" * 64, "a" * 64), (None, "Z" * 64), (None, None)]:
            with self.subTest(claimed=claimed):
                p = plan()
                r = receipt()
                if claimed is not None:
                    r["actual_artifact_sha256"] = claimed
                s = self.engine.run(p, {"test": Scripted(r)})
                self.assertEqual(s["attempts"][0]["actual_artifact_sha256"], expected)
                if claimed and expected is None:
                    self.assertIn("invalid_actual_artifact_sha256", s["attempts"][0]["identity_issues"])
                self.assertEqual(s["metrics"][0]["value"], 7)

    def test_late_cleanup_preserves_observations(self):
        """先提交清理未知的回执，重放相同回执并检查修订号，随后确认清理。

        最终计划应关闭，补充清理事实前后的指标、检查和证据索引应逐项相同。
        """
        first = receipt()
        first["cleanup_state"] = "held_unknown"
        p = plan()
        a = Scripted(first, copy.deepcopy(first), receipt())
        snap = self.engine.run(p, {"test": a})
        self.assertEqual(snap["revision"], self.engine.resume(p["plan_id"], {"test": a})["revision"])
        after = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(after["state"], "closed")
        self.assertEqual(after["metrics"], snap["metrics"])
        self.assertEqual(after["checks"], snap["checks"])
        self.assertEqual(after["evidence"], snap["evidence"])

    def test_conflicting_raw_bytes_cannot_overwrite_evidence_or_release_resources(self):
        """在恢复查询中修改同名证据字节，验证原件和冲突副本都可读取。

        检查格的 raw_evidence_conflict 原因、计划的 draining 状态、原有指标和两个文件的关联，
        再重放相同冲突以验证账本快照保持稳定。
        """
        p = plan()
        old = dict(receipt(), cleanup_state="held_unknown")
        updated = dict(receipt(), evidence={"device/raw.bin": b"changed"})
        a = Scripted(old, updated, updated)
        original = self.engine.run(p, {"test": a})
        after = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(after["metrics"], original["metrics"])
        self.assertEqual(after["slots"][0]["reason"], "raw_evidence_conflict")
        self.assertEqual(after["state"], "draining")
        old_ref, new_ref = after["evidence"]
        run = self.root / "runs" / p["plan_id"]
        self.assertEqual(new_ref["conflicts_with_path"], old_ref["path"])
        self.assertEqual((run / old_ref["path"]).read_bytes(), b"\x00\xfe")
        self.assertEqual((run / new_ref["path"]).read_bytes(), b"changed")
        self.assertEqual(after, self.engine.resume(p["plan_id"], {"test": a}))

    def test_invalid_receipts_are_quarantined_and_can_reconcile(self):
        """逐一提供损坏的回执，再通过 inspect 返回合法回执。

        逐例检查首轮保留 held_unknown 且未登记证据，恢复后计划可关闭，apply 总次数仍为一次。
        """
        def invalids():
            """构造覆盖数值、唯一性、路径、身份、退出状态、清理状态和引用约束的回执。

            Yields:
                每次从有效模板生成一份只针对某种非法输入的测试样本。
            """
            for n in (float("nan"), True, "7"):
                r = receipt()
                r["metrics"][0]["value"] = n
                yield r
            r = receipt()
            del r["metrics"][0]["upper"]  # Live receipts explicitly carry null bounds.
            yield r
            for field in ("checks", "metrics"):
                r = receipt()
                r[field].append(copy.deepcopy(r[field][0]))
                yield r
            for key in ("../outside", "/root", "x//a", "x/./a"):
                yield dict(receipt(), evidence={key: b"old"})
            yield dict(receipt(), operation_id="wrong")
            yield dict(receipt(), target_exit=False)
            yield dict(receipt(), cleanup_state="bad")
            r = receipt()
            r["metrics"][0]["evidence_refs"] = ["missing"]
            yield r

        for i, invalid in enumerate(invalids()):
            with self.subTest(i=i):
                p = plan()
                a = Scripted(invalid, receipt())
                s = self.engine.run(p, {"test": a})
                self.assertEqual(s["slots"][0]["state"], "held_unknown")
                self.assertEqual(s["evidence"], [])
                self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "closed")
                self.assertEqual(len(a.calls), 1)

    def test_unknown_exit_is_not_a_success_or_inferred_from_endpoint(self):
        """让工作负载达到终点但目标继续运行，并省略实际目标身份。

        检查完成标记为真，而 target_exit 与 actual_target_id 均保留 None。
        """
        p = plan()
        r = dict(receipt(), target_state="running", target_exit=None)
        r.pop("actual_target_id")
        s = self.engine.run(p, {"test": Scripted(r)})
        self.assertTrue(s["attempts"][0]["completed"])
        self.assertIsNone(s["attempts"][0]["target_exit"])
        self.assertIsNone(s["attempts"][0]["actual_target_id"])

    def test_independent_controller_crashes_at_commit_boundaries(self):
        """在四个持久化边界分别强制终止控制子进程，并从同一账本恢复。

        暂停期间核验并行读取、计划锁和跨计划占用。恢复后检查操作标识保持相同。仅已发出且接收方
        未留启动记录时保持未知。其余边界恰好启动一次，完成后的再次恢复应返回同一快照。
        """
        ctx = multiprocessing.get_context("fork")
        for boundary in ("prepared", "issued", "started", "raw_published"):
            with self.subTest(boundary=boundary):
                root = self.root / boundary
                e = Engine(root)
                p = plan()
                ready, release = ctx.Event(), ctx.Event()
                child = ctx.Process(target=blocked_controller, args=(root, p, boundary, ready, release))
                child.start()
                try:
                    self.assertTrue(ready.wait(8), "child missed the injection boundary")
                    pre = e.snapshot(p["plan_id"])
                    self.assertEqual(len(pre["attempts"]), 1)
                    with self.assertRaisesRegex(RuntimeError, "plan lock"):
                        e.resume(p["plan_id"], {})
                    other = plan()
                    self.assertEqual(e.run(other, {"test": Scripted()})["slots"][0]["state"], "waiting")
                finally:
                    child.kill()
                    child.join(5)
                self.assertEqual(child.exitcode, -signal.SIGKILL)
                starts = root / "starts"

                class Receiver:
                    """恢复阶段读取独立的启动记录，并支持首次交付尚处于 prepared 的操作。"""
                    def inspect(self, op):
                        """按同一操作标识查找已落盘的接收方启动事实。

                        Args:
                            op: 控制器恢复后交付的查询请求。

                        Returns:
                            启动记录中找到 operation_id 时返回回执，其他情况返回 None。
                        """
                        return receipt() if starts.exists() and op["operation_id"] in starts.read_text().splitlines() else None

                    def apply(self, op):
                        """处理恢复后的首次交付，将其标识追加到启动文件以便统计重复启动。

                        Args:
                            op: 引擎本次交付的操作请求。

                        Returns:
                            与测试用例约定一致的完成回执。
                        """
                        with starts.open("a") as f:
                            f.write(op["operation_id"] + "\n")
                        return receipt()

                after = e.resume(p["plan_id"], {"test": Receiver()})
                self.assertEqual(after["operations"][0]["operation_id"], pre["operations"][0]["operation_id"])
                if boundary == "issued":
                    self.assertFalse(starts.exists())
                    self.assertEqual(after["slots"][0]["state"], "held_unknown")
                else:
                    self.assertEqual(starts.read_text().splitlines(), [pre["operations"][0]["operation_id"]])
                    self.assertEqual(after["state"], "closed")
                    self.assertEqual(len(after["evidence"]), 1)
                self.assertEqual(e.resume(p["plan_id"], {"test": Receiver()}), after)

    def test_staged_lifecycle_order_and_guaranteed_restore(self):
        """验证五阶段适配器的调用顺序、预设前值持久化，以及异常与预检失败时的必达清理还原。"""
        events = []

        class StagedFixture:
            def __init__(self, *, ready=True, crash_run=False, cleanup_state="verified"):
                self.ready = ready
                self.crash_run = crash_run
                self.cleanup_state = cleanup_state
                self.restored_with = []

            def probe(self, slot):
                events.append("probe")
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64, "facts": {}}

            def apply_preset(self, op, before):
                events.append("apply_preset")
                return {
                    "ready": self.ready,
                    "applied": {"host.gov": {"previous": "schedutil", "applied": "performance"}},
                    "checks": [{"key": "host.gov", "value": "performance", "status": "verified"}],
                    "actual_target_id": op["slot"]["target_id"],
                    "actual_artifact_sha256": "a" * 64,
                }

            def run_case(self, op, preset_state):
                events.append("run_case")
                if self.crash_run:
                    raise RuntimeError("transient device error")
                return {
                    "completed": True,
                    "observation_end": "endpoint",
                    "start_state": "confirmed",
                    "target_state": "exited",
                    "target_exit": 0,
                    "host_boot_id": "boot-42",
                }

            def collect(self, op, run_result, preset_state):
                events.append("collect")
                return {
                    "metrics": ([] if not run_result["completed"] else [{
                        "metric_id": "count", "metric_version": 1, "unit": "count",
                        "observation_kind": "point", "value": 9, "lower": None, "upper": None,
                        "coverage": "complete", "reason_code": "observed",
                    }]),
                    "checks": [],
                    "evidence": {"case.log": b"ok\n"},
                }

            def cleanup_and_restore(self, op, preset_state, run_result):
                events.append("cleanup_and_restore")
                self.restored_with.append(preset_state)
                return {
                    "cleanup_state": self.cleanup_state,
                    "checks": [{"key": "host.gov", "value": "schedutil", "status": "verified"}],
                    "evidence": {"cleanup.log": b"restored\n"},
                }

        # 1. Normal path: all 5 stages in exact order + preset_applied event persisted.
        p1 = plan()
        f1 = StagedFixture()
        s1 = self.engine.run(p1, {"test": f1})
        self.assertEqual(events, ["probe", "apply_preset", "run_case", "collect", "cleanup_and_restore"])
        self.assertEqual(s1["state"], "closed")
        self.assertEqual(s1["attempts"][0]["host_boot_id"], "boot-42")
        self.assertEqual(s1["operations"][0]["preset_state"]["applied"]["host.gov"]["previous"], "schedutil")
        self.assertIn("preset_applied", [e["kind"] for e in s1["events"]])

        # 2. run_case exception: collect and cleanup_and_restore still execute.
        events.clear()
        p2 = plan()
        f2 = StagedFixture(crash_run=True)
        s2 = self.engine.run(p2, {"test": f2})
        self.assertEqual(events, ["probe", "apply_preset", "run_case", "collect", "cleanup_and_restore"])
        self.assertEqual(s2["slots"][0]["state"], "exhausted")
        self.assertEqual(s2["attempts"][0]["observation_end"], "interrupted")
        self.assertEqual(len(f2.restored_with), 1)

        # 3. Preflight mismatch: run_case skipped, cleanup_and_restore still runs to revert partial presets.
        events.clear()
        p3 = plan()
        f3 = StagedFixture(ready=False, cleanup_state="partial")
        s3 = self.engine.run(p3, {"test": f3})
        self.assertEqual(events, ["probe", "apply_preset", "cleanup_and_restore"])
        self.assertEqual(s3["attempts"][0]["observation_end"], "prerequisite")
        self.assertEqual(s3["attempts"][0]["cleanup_state"], "partial")
        self.assertEqual(s3["state"], "closed")

    def test_staged_slot_boundary_recovery_after_crash_advances_plan(self):
        """控制端在五阶段尝试的 run_case 期间崩溃后，resume 在 Slot 边界清理并还原预设，不计残缺分并推进后续格。"""
        ctx = multiprocessing.get_context("fork")
        root = self.root / "staged-crash"
        p = plan(("unit-1", "unit-1"), budget=1)
        ready, release = ctx.Event(), ctx.Event()

        def run_until_mid_case():
            class CrashingStaged:
                def probe(self, slot):
                    return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64, "facts": {}}

                def apply_preset(self, op, before):
                    return {
                        "ready": True,
                        "applied": {"host.mode": {"previous": "idle", "applied": "bench"}},
                        "checks": [],
                        "actual_target_id": op["slot"]["target_id"],
                        "actual_artifact_sha256": "a" * 64,
                    }

                def run_case(self, op, preset_state):
                    ready.set()
                    release.wait(15)
                    return {}

                def collect(self, op, run_result, preset_state):
                    return {}

                def cleanup_and_restore(self, op, preset_state, run_result):
                    return {"cleanup_state": "verified"}

            Engine(root).run(p, {"test": CrashingStaged()})

        child = ctx.Process(target=run_until_mid_case)
        child.start()
        try:
            self.assertTrue(ready.wait(8), "child did not reach run_case")
        finally:
            child.kill()
            child.join(5)
        self.assertEqual(child.exitcode, -signal.SIGKILL)

        restored_snapshots = []

        class RecoveryStaged:
            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64, "facts": {}}

            def apply_preset(self, op, before):
                return {
                    "ready": True,
                    "applied": {},
                    "checks": [],
                    "actual_target_id": op["slot"]["target_id"],
                    "actual_artifact_sha256": "a" * 64,
                }

            def run_case(self, op, preset_state):
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                }

            def collect(self, op, run_result, preset_state):
                return {
                    "metrics": [{
                        "metric_id": "count", "metric_version": 1, "unit": "count",
                        "observation_kind": "point", "value": 42, "lower": None, "upper": None,
                        "coverage": "complete", "reason_code": "observed",
                    }],
                    "checks": [],
                    "evidence": {"slot2.log": b"done\n"},
                }

            def cleanup_and_restore(self, op, preset_state, run_result):
                if run_result is None:
                    restored_snapshots.append(preset_state)
                return {"cleanup_state": "verified", "target_state": "exited"}

        after = Engine(root).resume(p["plan_id"], {"test": RecoveryStaged()})
        self.assertEqual(after["state"], "closed")
        self.assertEqual([s["state"] for s in after["slots"]], ["exhausted", "completed"])
        self.assertEqual(len(restored_snapshots), 1)
        self.assertEqual(restored_snapshots[0]["applied"]["host.mode"]["previous"], "idle")
        self.assertEqual(after["attempts"][0]["observation_end"], "interrupted")
        self.assertFalse(after["attempts"][0]["completed"])
        self.assertEqual(len(after["metrics"]), 1)
        self.assertEqual(after["metrics"][0]["value"], 42)

    def test_staged_delayed_cleanup_recovery_preserves_evidence_refs_identity_issues_and_restore_checks(self):
        """五阶段适配器首轮 cleanup_state=held_unknown 且含显式 evidence_refs 与 identity_issues 时，resume 须无冲突闭环。"""
        class DelayedCleanupStaged:
            def __init__(self):
                self.cleanup_calls = 0

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "NOT_A_SHA", "facts": {}}

            def apply_preset(self, op, before):
                return {
                    "ready": True,
                    "applied": {"host.mode": {"previous": "a", "applied": "b"}},
                    "checks": [{
                        "key": "host.mode", "value": "b", "status": "verified",
                        "evidence_refs": ["preflight.json"],
                    }],
                    "evidence": {"preflight.json": b'{"ok":true}\n'},
                }

            def run_case(self, op, preset_state):
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                }

            def collect(self, op, run_result, preset_state):
                return {
                    "metrics": [{
                        "metric_id": "count", "metric_version": 1, "unit": "count",
                        "observation_kind": "point", "value": 12, "lower": None, "upper": None,
                        "coverage": "complete", "reason_code": "observed",
                        "evidence_refs": ["case.log"],
                    }],
                    "checks": [],
                    "evidence": {"case.log": b"metric=12\n"},
                }

            def cleanup_and_restore(self, op, preset_state, run_result):
                self.cleanup_calls += 1
                if self.cleanup_calls == 1:
                    return {
                        "cleanup_state": "held_unknown",
                        "checks": [],
                        "evidence": {"cleanup/attempt1.json": b'{"state":"held_unknown"}\n'},
                    }
                return {
                    "cleanup_state": "verified",
                    "checks": [{"key": "restore.done", "value": True, "status": "verified"}],
                    "evidence": {"cleanup/attempt2.json": b'{"state":"verified"}\n'},
                }

        p = plan()
        adapter = DelayedCleanupStaged()
        first = self.engine.run(p, {"test": adapter})
        self.assertEqual(first["state"], "draining")
        self.assertEqual(first["slots"][0]["state"], "held_unknown")
        self.assertIn("invalid_actual_artifact_sha256", first["attempts"][0]["identity_issues"])

        after = self.engine.resume(p["plan_id"], {"test": adapter})
        self.assertEqual(after["state"], "closed")
        self.assertEqual(after["slots"][0]["state"], "completed")
        self.assertEqual(after["attempts"][0]["cleanup_state"], "verified")
        self.assertIn("invalid_actual_artifact_sha256", after["attempts"][0]["identity_issues"])
        self.assertEqual([c["key"] for c in after["checks"]], ["host.mode", "restore.done"])
        self.assertEqual(after["checks"][1]["window"], "restore")
        self.assertEqual(after["metrics"][0]["value"], 12)

    def test_apply_preset_exception_and_wal_checkpoint_prevent_silent_unlock(self):
        """apply_preset 抛异常且未证实零副作用时不得以 not_needed 放锁；通过 checkpoint 记录前值后可正常回滚放锁。"""
        class SilentFailPreset:
            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                raise RuntimeError("boom midway")

            def run_case(self, op, preset_state):
                return {}

            def collect(self, op, run_result, preset_state):
                return {}

            def cleanup_and_restore(self, op, preset_state, run_result):
                return {"cleanup_state": "not_needed"}

        p1 = plan(("unit-1",))
        s1 = self.engine.run(p1, {"test": SilentFailPreset()})
        self.assertEqual(s1["slots"][0]["state"], "held_unknown")
        self.assertEqual(s1["attempts"][0]["cleanup_state"], "held_unknown")
        self.assertEqual(s1["attempts"][0]["reason_code"], "apply_preset_error")
        # Exclusive lock on unit-1 remains held; a competing plan on unit-1 must wait.
        competing = self.engine.run(plan(("unit-1",)), {"test": SilentFailPreset()})
        self.assertEqual(competing["slots"][0]["state"], "waiting")

        class CheckpointedFailPreset:
            def __init__(self):
                self._cp = None
                self.seen_in_cleanup = None

            def set_checkpoint(self, fn):
                self._cp = fn

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                self._cp({"applied": {"dev.freq": {"previous": "1000", "applied": "2000"}}})
                raise RuntimeError("calibrate failed after prepare")

            def run_case(self, op, preset_state):
                return {}

            def collect(self, op, run_result, preset_state):
                return {}

            def cleanup_and_restore(self, op, preset_state, run_result):
                self.seen_in_cleanup = preset_state
                return {"cleanup_state": "verified"}

        p2 = plan(("unit-2",))
        adapter2 = CheckpointedFailPreset()
        s2 = self.engine.run(p2, {"test": adapter2})
        self.assertEqual(adapter2.seen_in_cleanup["applied"]["dev.freq"]["previous"], "1000")
        self.assertEqual(s2["attempts"][0]["cleanup_state"], "verified")
        self.assertEqual(s2["slots"][0]["state"], "exhausted")
        self.assertEqual(s2["state"], "closed")

    def test_probe_error_waits_without_burning_budget_and_target_mismatch_records(self):
        """只读 probe 异常保持 prepared/waiting 不消耗尝试预算；目标身份不符则记录 target_identity_mismatch。"""
        class FlakyProbe:
            def __init__(self):
                self.probes = 0

            def probe(self, slot):
                self.probes += 1
                if self.probes == 1:
                    raise ConnectionError("adb transient hiccup")
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True, "applied": {}, "checks": []}

            def run_case(self, op, preset_state):
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                }

            def collect(self, op, run_result, preset_state):
                return {
                    "metrics": [{
                        "metric_id": "count", "metric_version": 1, "unit": "count",
                        "observation_kind": "point", "value": 5, "lower": None, "upper": None,
                        "coverage": "complete", "reason_code": "observed",
                    }],
                    "checks": [],
                    "evidence": {"run.log": b"ok\n"},
                }

            def cleanup_and_restore(self, op, preset_state, run_result):
                return {"cleanup_state": "verified"}

        p = plan(budget=1)
        flaky = FlakyProbe()
        first = self.engine.run(p, {"test": flaky})
        self.assertEqual(first["state"], "running")
        self.assertEqual(first["slots"][0]["state"], "waiting")
        self.assertEqual(first["slots"][0]["reason"], "probe_error")
        self.assertEqual(first["operations"][0]["state"], "prepared")
        self.assertEqual(len(first["attempts"]), 1)

        after = self.engine.resume(p["plan_id"], {"test": flaky})
        self.assertEqual(after["state"], "closed")
        self.assertEqual(after["slots"][0]["state"], "completed")
        self.assertEqual(len(after["attempts"]), 1)
        self.assertEqual(after["attempts"][0]["attempt_no"], 1)

        # Target identity mismatch records prerequisite failure without calling apply_preset.
        class WrongTarget(FlakyProbe):
            def probe(self, slot):
                return {"actual_target_id": "wrong-board", "artifact_sha256": "a" * 64}

        p2 = plan(budget=1)
        s2 = self.engine.run(p2, {"test": WrongTarget()})
        self.assertEqual(s2["attempts"][0]["reason_code"], "target_identity_mismatch")
        self.assertEqual(s2["attempts"][0]["observation_end"], "prerequisite")
        self.assertEqual(s2["attempts"][0]["start_state"], "not_started")

    def test_collect_error_interrupts_attempt_and_merge_checks_preserves_runtime_drift(self):
        """collect 异常标为 observation_end=interrupted；跨阶段同键检查保留冲突行并附加阶段窗口。"""
        class DriftAndCollectError:
            def __init__(self, *, fail_collect=False):
                self.fail_collect = fail_collect

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {
                    "ready": True, "applied": {},
                    "checks": [
                        {"key": "host.gov", "value": "performance", "status": "verified"},
                        {"key": "host.only_pre", "value": "ok", "status": "verified"},
                    ],
                }

            def run_case(self, op, preset_state):
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                    "checks": [{"key": "host.gov", "value": "powersave", "status": "mismatch"}],
                }

            def collect(self, op, run_result, preset_state):
                if self.fail_collect:
                    raise OSError("trace pull failed")
                return {
                    "metrics": [],
                    "checks": [{"key": "host.gov", "value": "powersave", "status": "mismatch"}],
                    "evidence": {"raw.log": b"x\n"},
                }

            def cleanup_and_restore(self, op, preset_state, run_result):
                return {
                    "cleanup_state": "verified",
                    "checks": [{"key": "restore.only", "value": True, "status": "verified"}],
                }

        s_err = self.engine.run(plan(), {"test": DriftAndCollectError(fail_collect=True)})
        self.assertFalse(s_err["attempts"][0]["completed"])
        self.assertEqual(s_err["attempts"][0]["observation_end"], "interrupted")
        self.assertEqual(s_err["attempts"][0]["reason_code"], "collect_error")

        s_drift = self.engine.run(plan(), {"test": DriftAndCollectError(fail_collect=False)})
        by_key = [(c["key"], c.get("window"), c["status"]) for c in s_drift["checks"]]
        self.assertIn(("host.gov", "preflight", "verified"), by_key)
        self.assertIn(("host.gov", "runtime", "mismatch"), by_key)
        self.assertIn(("host.gov", "collect", "mismatch"), by_key)
        self.assertIn(("host.only_pre", None, "verified"), by_key)
        self.assertIn(("restore.only", "restore", "verified"), by_key)

    def test_streaming_path_evidence_actual_components_and_host_boot_fallback(self):
        """验证 Path 流式大文件证据、actual_artifact_components 及 preset_state.host_boot_id 回退透传。"""
        trace_file = self.root / "big.trace"
        payload = b"0123456789abcdef" * 8192
        trace_file.write_bytes(payload)
        comps = {"hyp": "1" * 64, "kernel": "2" * 64}

        class StreamingStaged:
            def probe(self, slot):
                return {
                    "actual_target_id": slot["target_id"],
                    "artifact_sha256": "a" * 64,
                    "actual_artifact_components": comps,
                    "host_boot_id": "boot-99",
                }

            def apply_preset(self, op, before):
                return {"ready": True, "applied": {}, "checks": [], "host_boot_id": "boot-99"}

            def run_case(self, op, preset_state):
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                }

            def collect(self, op, run_result, preset_state):
                return {
                    "metrics": [], "checks": [],
                    "evidence": {"trace/big.trace": trace_file},
                    "host_boot_id": None,  # explicit None must not mask preset_state["host_boot_id"]
                }

            def cleanup_and_restore(self, op, preset_state, run_result):
                return {"cleanup_state": "verified"}

        p = plan()
        s = self.engine.run(p, {"test": StreamingStaged()})
        self.assertEqual(s["state"], "closed")
        self.assertEqual(s["attempts"][0]["host_boot_id"], "boot-99")
        self.assertEqual(s["attempts"][0]["actual_artifact_components"], comps)
        ev, = s["evidence"]
        self.assertEqual(ev["size"], len(payload))
        self.assertEqual(ev["sha256"], hashlib.sha256(payload).hexdigest())
        stored = self.root / "runs" / p["plan_id"] / ev["path"]
        self.assertEqual(stored.read_bytes(), payload)

    def test_draining_to_running_transition_session_hooks_and_closed_drift_idempotency(self):
        """验证 draining->running 状态切换、按 (block, variant) 复用会话、已关闭计划不写漂移及 inspect 去重。"""
        from xhyper_bench.adapters import inspect_targets

        # 1. draining -> running: single slot budget=2 held_unknown -> draining;
        # resume recovers attempt 1 (completed=False) -> retry hits probe_error (waiting) -> plan returns to running.
        class DrainThenProbeFail:
            def __init__(self):
                self.stage = 0

            def probe(self, slot):
                self.stage += 1
                if self.stage >= 2:
                    raise RuntimeError("temporary probe outage")
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True, "applied": {}, "checks": []}

            def run_case(self, op, preset_state):
                return {
                    "completed": False, "observation_end": "target_exit",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 1,
                }

            def collect(self, op, run_result, preset_state):
                return {"metrics": [], "checks": [], "evidence": {"a.log": b"fail\n"}}

            def cleanup_and_restore(self, op, preset_state, run_result):
                if run_result is not None:
                    return {"cleanup_state": "held_unknown", "evidence": {"c1.json": b"1"}}
                return {"cleanup_state": "verified", "evidence": {"c2.json": b"2"}}

        p_tr = plan(("unit-tr",), budget=2)
        tr_adapter = DrainThenProbeFail()
        snap_drain = self.engine.run(p_tr, {"test": tr_adapter})
        self.assertEqual(snap_drain["state"], "draining")
        snap_run = self.engine.resume(p_tr["plan_id"], {"test": tr_adapter})
        self.assertEqual(snap_run["state"], "running")
        self.assertEqual(snap_run["slots"][0]["state"], "waiting")

        # 2. Session hooks open/close once per (block_id, variant_id).
        session_events = []

        class SessionStaged:
            def open_session(self, ctx):
                key = (ctx["block_id"], ctx["variant_id"])
                session_events.append(("open", key))
                return key

            def close_session(self, ctx, handle):
                session_events.append(("close", handle))

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True, "applied": {}, "checks": []}

            def run_case(self, op, preset_state):
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                }

            def collect(self, op, run_result, preset_state):
                return {"metrics": [], "checks": [], "evidence": {f"{op['slot']['slot_id']}.log": b"ok"}}

            def cleanup_and_restore(self, op, preset_state, run_result):
                return {"cleanup_state": "verified"}

        p_sess = plan(("u1", "u1", "u1"))
        p_sess["slots"][0].update(block_id="b0", variant_id="v1", case_id="c1")
        p_sess["slots"][1].update(block_id="b0", variant_id="v1", case_id="c2")
        p_sess["slots"][2].update(block_id="b0", variant_id="v2", case_id="c1")
        sess_adapter = SessionStaged()
        snap_sess = self.engine.run(p_sess, {"test": sess_adapter})
        self.assertEqual(snap_sess["state"], "closed")
        self.assertEqual(
            session_events,
            [("open", ("b0", "v1")), ("close", ("b0", "v1")), ("open", ("b0", "v2")), ("close", ("b0", "v2"))],
        )

        # 3. Closed plan resume with extension_drifts must NOT bump revision; unknown plan raises ValueError.
        rev_before = snap_sess["revision"]
        drift = [{"file": "plugin.py", "expected_sha256": "0" * 64, "actual_sha256": "1" * 64}]
        after_closed = self.engine.resume(p_sess["plan_id"], {"test": sess_adapter}, extension_drifts=drift)
        self.assertEqual(after_closed["revision"], rev_before)
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.engine.resume(str(uuid.uuid4()), {}, extension_drifts=drift)

        # 4. _frozen_slots rejects invalid instance_id; inspect_targets deduplicates probe per (adapter, target_id).
        bad_inst = plan()
        bad_inst["slots"][0]["instance_id"] = ""
        with self.assertRaisesRegex(ValueError, "invalid or duplicate frozen slot"):
            self.engine.run(bad_inst, {})

        probe_calls = []

        class CountingProbe:
            def probe(self, slot):
                probe_calls.append(slot["target_id"])
                return {"actual_target_id": slot["target_id"]}

        p_insp = plan(("same-t", "same-t", "other-t"))
        for slot in p_insp["slots"]:
            slot["artifact"] = {"sha256": "a" * 64}
        inspect_targets(p_insp, {"test": CountingProbe()})
        self.assertEqual(probe_calls, ["same-t", "other-t"])

    def test_supervisor_orphan_grandchild_kill_and_null_start_ticks_guard(self):
        """组长先退出后须清除同组孤儿孙进程；start_ticks=None 时禁止按裸 PID 误杀无关进程。"""
        import subprocess
        import sys
        import time
        from xhyper_bench.files import encoded, publish
        from xhyper_bench.local.supervisor import kill_recorded_worker, proc_identity, proc_start_ticks

        # 1. Leader spawns grandchild in same PGID and exits immediately -> kill_recorded_worker kills grandchild.
        d1 = self.root / "orphan"
        d1.mkdir()
        gc_pid_file = d1 / "gc.pid"
        leader = subprocess.Popen(
            [
                sys.executable, "-c",
                "import os, subprocess, sys, time; "
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
                f"open({str(gc_pid_file)!r}, 'w').write(str(gc.pid)); "
                "os._exit(0)",
            ],
            start_new_session=True,
        )
        leader_id = proc_identity(leader.pid)
        self.assertIsNotNone(leader_id)
        deadline = time.monotonic() + 5
        while not gc_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(gc_pid_file.exists())
        gc_pid = int(gc_pid_file.read_text().strip())
        leader.wait(timeout=5)
        try:
            publish(d1 / "worker.json", encoded({
                "pid": leader.pid, "pgid": leader.pid, "start_ticks": leader_id[1],
            }))
            self.assertIsNotNone(proc_start_ticks(gc_pid))
            self.assertEqual(kill_recorded_worker(d1), "verified")
            self.assertIsNone(proc_start_ticks(gc_pid))
        finally:
            try:
                os.kill(gc_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        # 2. start_ticks=None must NOT signal a live unrelated process; a receipt cannot prove the session is empty.
        d2 = self.root / "null_ticks"
        d2.mkdir()
        innocent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
        try:
            publish(d2 / "worker.json", encoded({
                "pid": innocent.pid, "pgid": innocent.pid, "start_ticks": None,
            }))
            self.assertEqual(kill_recorded_worker(d2), "held_unknown")
            self.assertIsNone(innocent.poll())  # innocent process untouched!
            publish(d2 / "receipt.json", encoded({"completed": True}))
            self.assertEqual(kill_recorded_worker(d2), "held_unknown")
            self.assertIsNone(innocent.poll())
        finally:
            innocent.kill()
            innocent.wait(timeout=5)

    def test_session_claims_prevent_cross_plan_hijack_and_close_session_error_is_isolated(self):
        """验证 open_session 在取得独占锁前绝不调用、跨格会话期间持续持有锁，且 close_session 异常仅调用一次并隔离故障。"""
        # 1. Plan A holds target:t1; Plan B with session adapter must NOT call open_session or close_session.
        plan_a = plan(("t1",))
        self.engine.run(plan_a, {"test": Scripted(None)})
        b_events = []

        class GuardedSessionAdapter:
            def __init__(self, log, *, fail_close=False, on_between=None):
                self.log = log
                self.fail_close = fail_close
                self.on_between = on_between
                self.runs = 0

            def open_session(self, ctx):
                key = (ctx["block_id"], ctx["variant_id"], ctx["target_id"])
                self.log.append(("open", key))
                return key

            def close_session(self, ctx, handle):
                self.log.append(("close", handle))
                if self.fail_close:
                    raise ConnectionError("session close failed")

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True, "applied": {}, "checks": []}

            def run_case(self, op, preset_state):
                self.runs += 1
                if self.on_between is not None and self.runs == 1:
                    self.on_between()
                return {
                    "completed": True, "observation_end": "endpoint",
                    "start_state": "confirmed", "target_state": "exited", "target_exit": 0,
                }

            def collect(self, op, run_result, preset_state):
                return {"metrics": [], "checks": [], "evidence": {f"{op['slot']['slot_id']}.log": b"ok"}}

            def cleanup_and_restore(self, op, preset_state, run_result):
                return {"cleanup_state": "verified"}

        plan_b = plan(("t1",))
        snap_b = self.engine.run(plan_b, {"test": GuardedSessionAdapter(b_events)})
        self.assertEqual(snap_b["slots"][0]["state"], "waiting")
        self.assertEqual(snap_b["slots"][0]["reason"], "resource_busy")
        self.assertEqual(b_events, [])

        # 2. Between two consecutive slots of the same (block_id, variant_id) session, claims remain held!
        c_events = []
        mid_check_seen = []

        def check_locked_mid_session():
            other = plan(("t2",))
            res = self.engine.run(other, {"test": GuardedSessionAdapter([])})
            mid_check_seen.append((res["slots"][0]["state"], res["slots"][0]["reason"]))

        plan_c = plan(("t2", "t2"))
        plan_c["slots"][0].update(block_id="b0", variant_id="v1", case_id="c1")
        plan_c["slots"][1].update(block_id="b0", variant_id="v1", case_id="c2")
        snap_c = self.engine.run(plan_c, {"test": GuardedSessionAdapter(c_events, on_between=check_locked_mid_session)})
        self.assertEqual(snap_c["state"], "closed")
        self.assertEqual(mid_check_seen, [("waiting", "resource_busy")])
        self.assertEqual(c_events, [("open", ("b0", "v1", "t2")), ("close", ("b0", "v1", "t2"))])
        ev_kinds = [e["kind"] for e in snap_c["events"]]
        self.assertIn("session_opened", ev_kinds)
        self.assertIn("session_closed", ev_kinds)
        # After session closes, target:t2 claims are released cleanly.
        after_c = self.engine.run(plan(("t2",)), {"test": Scripted(receipt())})
        self.assertEqual(after_c["state"], "closed")

        # 3. close_session exception: called ONCE (not twice), logs session_close_error, unrelated slot still completes!
        d_events = []
        plan_d = plan(("t3", "t3", "t4"))
        plan_d["slots"][0].update(block_id="b0", variant_id="v1", case_id="c1")
        plan_d["slots"][1].update(block_id="b0", variant_id="v2", case_id="c1")
        plan_d["slots"][2].update(block_id="b1", variant_id="v1", case_id="c1")
        snap_d = self.engine.run(plan_d, {"test": GuardedSessionAdapter(d_events, fail_close=True)})
        self.assertEqual(
            d_events,
            [
                ("open", ("b0", "v1", "t3")),
                ("close", ("b0", "v1", "t3")),
                ("open", ("b1", "v1", "t4")),
                ("close", ("b1", "v1", "t4")),
            ],
        )
        self.assertEqual([s["state"] for s in snap_d["slots"]], ["completed", "waiting", "completed"])
        self.assertEqual(snap_d["slots"][1]["reason"], "predecessor_unresolved")
        self.assertIn("session_close_error", [e["kind"] for e in snap_d["events"]])

    def test_apply_preset_error_resume_rejects_not_needed_custom_restore_window_and_whitespace_boot_id(self):
        """apply_preset 失败后 resume 拒绝 not_needed 放锁；非 restore 前缀恢复窗自动规范化；空白 boot_id 被拒收。"""
        # 1. apply_preset_error resume stays held_unknown on not_needed, releases only on explicit verified.
        class PresetErrRecovery:
            def __init__(self):
                self.cleanup_returns = iter([
                    {"cleanup_state": "not_needed"},
                    {"cleanup_state": "not_needed"},
                    {
                        "cleanup_state": "verified",
                        "checks": [{"key": "post.check", "value": True, "status": "verified", "window": "post_cleanup"}],
                        "evidence": {"cleanup/final.json": b'{"ok":true}\n'},
                    },
                ])

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                raise RuntimeError("boom")

            def run_case(self, op, preset_state):
                return {}

            def collect(self, op, run_result, preset_state):
                return {}

            def cleanup_and_restore(self, op, preset_state, run_result):
                return next(self.cleanup_returns)

        p = plan(("u-preset-rec",))
        ad = PresetErrRecovery()
        s1 = self.engine.run(p, {"test": ad})
        self.assertEqual(s1["slots"][0]["state"], "held_unknown")
        s2 = self.engine.resume(p["plan_id"], {"test": ad})
        self.assertEqual(s2["slots"][0]["state"], "held_unknown")
        s3 = self.engine.resume(p["plan_id"], {"test": ad})
        self.assertEqual(s3["state"], "closed")
        self.assertEqual(s3["slots"][0]["state"], "exhausted")
        self.assertEqual(s3["checks"][-1]["window"], "restore.post_cleanup")

        # 2. Whitespace-only host_boot_id / guest_instance_id rejected by receipts.validate.
        for field in ("host_boot_id", "guest_instance_id"):
            with self.subTest(field=field):
                bad = dict(receipt(), **{field: "   \t "})
                p_ws = plan((f"ws-{field}",))
                s_ws = self.engine.run(p_ws, {"test": Scripted(bad)})
                self.assertEqual(s_ws["slots"][0]["state"], "held_unknown")
                self.assertEqual(s_ws["slots"][0]["reason"], "invalid_or_conflicting_receipt")

    def test_streaming_path_evidence_conflict_single_read_and_nested_sigalrm_preserves_wal(self):
        """流式 Path 证据冲突复用已同步临时文件防内容漂移；嵌套 stage_timeouts.preset_s 慢 fsync 不击穿 WAL。"""
        import time
        from xhyper_bench.engine import evidence as ev_mod
        from xhyper_bench.local import LocalAdapter

        # 1. Path conflict publishes conflict copy whose bytes match conflict sha256 without re-reading source_path.
        src = self.root / "mutating.trace"
        src.write_bytes(b"first-version")
        base = {
            "plan_id": str(uuid.uuid4()), "slot_id": "s0", "block_id": "b0",
            "variant_id": "one", "case_id": "test", "case_version": 1,
            "instance_id": "test", "attempt_id": str(uuid.uuid4()), "operation_id": str(uuid.uuid4()),
        }
        run_dir = self.root / "stream_conflict_run"
        ev_mod.publish_raw(run_dir, base, {"trace.bin": src})
        src.write_bytes(b"second-version")
        read_count = 0
        orig_open = Path.open

        def counting_open(self_path, *args, **kwargs):
            nonlocal read_count
            if self_path == src:
                read_count += 1
            return orig_open(self_path, *args, **kwargs)

        with patch.object(Path, "open", counting_open):
            with self.assertRaises(ev_mod.EvidenceConflict) as ctx:
                ev_mod.publish_raw(run_dir, base, {"trace.bin": src})
        self.assertEqual(read_count, 1)
        conflict_bytes = (run_dir / ctx.exception.entry["path"]).read_bytes()
        self.assertEqual(conflict_bytes, b"second-version")
        self.assertEqual(hashlib.sha256(conflict_bytes).hexdigest(), ctx.exception.entry["sha256"])

        # 2. Nested stage_timeouts.preset_s + slow fsync in apply_preset finally MUST persist WAL & restore env.
        ext = self.root / "slow_preset_ext.py"
        ext.write_text(
            "import os, time\n"
            "def probe(slot):\n"
            "    return {'actual_target_id': slot['target_id'], 'artifact_sha256': 'a'*64, 'facts': {}, 'capabilities': []}\n"
            "def prepare(slot, *, checkpoint):\n"
            "    os.environ['XHYPER_NESTED_WAL_TEST'] = 'dirty_val'\n"
            "    time.sleep(5)\n"
            "def restore(slot, applied):\n"
            "    return {'cleanup_state': 'not_needed', 'checks': []}\n"
            "def exercise(op):\n"
            "    return {'completed': True, 'metrics': []}\n",
            encoding="utf-8",
        )
        p_wal = plan(("u-wal",))
        p_wal["slots"][0]["artifact"] = {"sha256": "a" * 64}
        p_wal["slots"][0]["stage_timeouts"] = {"preset_s": 0.2}
        adapter = LocalAdapter(self.root, ext, prepare_timeout_s=0.2)
        orig_fsync = os.fsync

        def slow_fsync(fd):
            time.sleep(0.02)
            return orig_fsync(fd)

        os.environ.pop("XHYPER_NESTED_WAL_TEST", None)
        try:
            with patch("os.fsync", slow_fsync):
                s_wal = self.engine.run(p_wal, {"test": adapter})
            # Env must be restored cleanly (no leak!) and WAL persisted both in DB and on disk.
            self.assertIsNone(os.environ.get("XHYPER_NESTED_WAL_TEST"))
            self.assertEqual(s_wal["attempts"][0]["reason_code"], "apply_preset_error")
            preset_state = s_wal["operations"][0]["preset_state"]
            self.assertIn("XHYPER_NESTED_WAL_TEST", preset_state["env_keys"])
            self.assertNotIn("env_changes", preset_state)
            self.assertNotIn("dirty_val", json.dumps(preset_state))
            self.assertNotIn("dirty_val", json.dumps(s_wal["operations"]))
            self.assertNotIn("dirty_val", json.dumps(s_wal))
            op_id = s_wal["operations"][0]["operation_id"]
            preset_file = self.root / "receivers" / op_id / "preset_state.json"
            self.assertTrue(preset_file.is_file())
            self.assertNotIn("dirty_val", preset_file.read_text(encoding="utf-8"))
        finally:
            os.environ.pop("XHYPER_NESTED_WAL_TEST", None)

    def test_p0_1_checkpoint_deep_merge_preserves_first_previous_and_final_ready(self):
        """P0-1: 增量 _checkpoint 深度合并 applied 且不覆盖首次 previous，最终 {ready: True} 保留已落盘 applied。"""
        seen_run_state = []
        seen_cleanup_state = []

        class CheckpointAdapter:
            def __init__(self):
                self._cp = None

            def set_checkpoint(self, fn):
                self._cp = fn

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                self._cp({"applied": {"freq": {"previous": "1000", "current": "2000"}}})
                self._cp({
                    "applied": {
                        "freq": {"previous": "2000", "current": "3000"},
                        "gov": {"previous": "schedutil", "current": "performance"},
                    }
                })
                return {"ready": True}

            def run_case(self, op, state):
                seen_run_state.append(copy.deepcopy(state))
                r = receipt()
                r.update(self.probe(op["slot"]))
                return r

            def collect(self, op, result, state):
                return {}

            def cleanup_and_restore(self, op, state, result):
                seen_cleanup_state.append(copy.deepcopy(state))
                return {"cleanup_state": "verified"}

        p = plan(("u-cp",))
        p["slots"][0]["artifact"] = {"sha256": "a" * 64}
        s = self.engine.run(p, {"test": CheckpointAdapter()})
        self.assertEqual(s["state"], "closed")
        for st in (seen_run_state[0], seen_cleanup_state[0], s["operations"][0]["preset_state"]):
            self.assertTrue(st["ready"])
            self.assertEqual(st["applied"]["freq"]["previous"], "1000")
            self.assertEqual(st["applied"]["freq"]["current"], "3000")
            self.assertEqual(st["applied"]["gov"], {"previous": "schedutil", "current": "performance"})

    def test_p0_2_session_fixed_resource_union_deepcopy_and_close_failure_holds_claims(self):
        """P0-2: 会话跨连续 slot 锁定固定资源并集，open_session 获深拷贝，close_session 异常保持 draining 与占位。"""
        import sqlite3 as _sqlite3

        seen_slot_params = []
        slot2_claims = []

        class SessionAdapter:
            def __init__(self, root, fail_close=False):
                self.root = root
                self.fail_close = fail_close
                self.opens = 0
                self.closes = 0

            def open_session(self, ctx):
                self.opens += 1
                ctx["slot"]["parameters"]["mutated"] = "yes"
                return {"sid": self.opens}

            def close_session(self, ctx, handle):
                self.closes += 1
                if self.fail_close:
                    raise RuntimeError("close_session boom")

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                seen_slot_params.append(copy.deepcopy(op["slot"]["parameters"]))
                return {"ready": True}

            def run_case(self, op, state):
                if op["slot"]["slot_id"] == "s1":
                    with closing(_sqlite3.connect(self.root / "state.sqlite3")) as conn:
                        rows = conn.execute("SELECT name FROM claims WHERE released=0 ORDER BY name").fetchall()
                        slot2_claims.extend(r[0] for r in rows)
                r = receipt()
                r.update(self.probe(op["slot"]))
                return r

            def collect(self, op, result, state):
                return {}

            def cleanup_and_restore(self, op, state, result):
                return {"cleanup_state": "verified"}

        p = plan(("u-sess", "u-sess"))
        for slot in p["slots"]:
            slot["block_id"] = "b-shared"
            slot["artifact"] = {"sha256": "a" * 64}
        p["slots"][0]["resources"] = ["res-a"]
        p["slots"][1]["resources"] = ["res-b"]

        ad_ok = SessionAdapter(self.root, fail_close=False)
        s_ok = self.engine.run(p, {"test": ad_ok})
        self.assertEqual(s_ok["state"], "closed")
        self.assertEqual(ad_ok.opens, 1)
        self.assertEqual(ad_ok.closes, 1)
        self.assertNotIn("mutated", seen_slot_params[0])
        self.assertNotIn("mutated", seen_slot_params[1])
        self.assertIn("res-a", slot2_claims)
        self.assertIn("res-b", slot2_claims)

        # close_session failure holds claims and blocks competing plan with resource_busy
        p_fail = plan(("u-sess-fail",))
        p_fail["slots"][0]["artifact"] = {"sha256": "a" * 64}
        p_fail["slots"][0]["resources"] = ["res-hold"]
        ad_fail = SessionAdapter(self.root, fail_close=True)
        s_fail = self.engine.run(p_fail, {"test": ad_fail})
        self.assertEqual(s_fail["state"], "draining")

        p_comp = plan(("u-other",))
        p_comp["slots"][0]["artifact"] = {"sha256": "a" * 64}
        p_comp["slots"][0]["resources"] = ["res-hold"]
        s_comp = self.engine.run(p_comp, {"test": SessionAdapter(self.root, fail_close=False)})
        self.assertEqual(s_comp["state"], "running")
        self.assertEqual(s_comp["slots"][0]["state"], "waiting")
        self.assertEqual(s_comp["slots"][0]["reason"], "resource_busy")

    def test_p0_3_p1_4_stage_timeout_thread_guard_swallowed_timeout_and_itimer_restore(self):
        """P0-3/P1-4: 非主线程有限超时拒绝；吞掉 TimeoutError 仍由 deadline_ns 捕获；外层 ITIMER_REAL 周期保留。"""
        import threading
        import time
        from xhyper_bench.adapters import StageTimeoutUnsupportedError, call_with_timeout

        # 1. Non-main thread raises StageTimeoutUnsupportedError
        thread_errors = []

        def worker():
            try:
                call_with_timeout(0.1, lambda: "nope")
            except Exception as exc:
                thread_errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5)
        self.assertEqual(len(thread_errors), 1)
        self.assertIsInstance(thread_errors[0], StageTimeoutUnsupportedError)

        # 2. Swallowed TimeoutError still caught via deadline_ns
        def swallow_timeout():
            deadline = time.monotonic() + 0.12
            while time.monotonic() < deadline:
                try:
                    time.sleep(0.05)
                except TimeoutError:
                    pass
            return "swallowed"

        with self.assertRaises(TimeoutError):
            call_with_timeout(0.04, swallow_timeout)

        # 3. Outer ITIMER_REAL interval preserved and restored
        prev_handler = signal.getsignal(signal.SIGALRM)
        try:
            signal.signal(signal.SIGALRM, lambda _s, _f: None)
            signal.setitimer(signal.ITIMER_REAL, 2.0, 0.5)
            self.assertEqual(call_with_timeout(0.2, lambda: "fast"), "fast")
            rem, interval = signal.getitimer(signal.ITIMER_REAL)
            self.assertGreater(rem, 0.5)
            self.assertAlmostEqual(interval, 0.5, places=2)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0.0, 0.0)
            signal.signal(signal.SIGALRM, prev_handler)

    def test_p0_4_5_6_control_plane_matrix_and_stage_guards(self):
        """P0-4/5/6: 六场景控制面矩阵 + ready/completed 非布尔拒绝 + set_checkpoint(None) 异常不跳过清理 + 跨阶段同名证据命名空间隔离。"""
        from xhyper_bench.reporting.observations import classify_observations

        class MatrixAdapter:
            def __init__(self, case):
                self.case = case

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                if self.case == "collision":
                    return {
                        "ready": True,
                        "checks": [{"key": "mode", "window": "measure", "value": "one"}],
                        "evidence": {"trace": b"old"},
                    }
                if self.case == "bad_ready":
                    return {"ready": "false"}
                return {"ready": True}

            def run_case(self, op, state):
                r = receipt()
                r.update(self.probe(op["slot"]))
                r["metrics"][0]["window"] = "measure"
                if self.case == "old":
                    r.update(operation_id="old", payload_sha256="invalid", completed="false")
                elif self.case == "bad_completed":
                    r["completed"] = "no"
                elif self.case == "no_source":
                    r["evidence"] = {}
                return r

            def collect(self, op, result, state):
                if self.case == "collision":
                    return {
                        "checks": [{"key": "mode", "window": "measure", "value": "two"}],
                        "evidence": {"trace": b"new"},
                    }
                return {}

            def cleanup_and_restore(self, op, state, result):
                if self.case == "empty":
                    return {}
                if self.case == "mismatch":
                    return {"checks": [{"key": "restore.mode", "value": "bad", "status": "mismatch"}]}
                return {"cleanup_state": "verified"}

        def run_case(case):
            with tempfile.TemporaryDirectory(dir="/tmp") as root:
                p = plan()
                p["independent_unit"] = "block"
                p["slots"][0].update(
                    artifact={"sha256": "a" * 64},
                    metrics={"count": {"metric_version": 1, "unit": "count", "direction": "neutral"}},
                )
                if case == "collision":
                    p["condition_policy"] = {"mode": "must_match"}
                s = Engine(root).run(p, {"test": MatrixAdapter(case)})
                return s, list(classify_observations(s))

        # 1. control
        s_ctrl, obs_ctrl = run_case("control")
        self.assertEqual(s_ctrl["state"], "closed")
        self.assertTrue(s_ctrl["attempts"][0]["completed"])
        self.assertEqual(s_ctrl["attempts"][0]["cleanup_state"], "verified")
        self.assertEqual([(r["eligibility"], r["exclusions"]) for _, r in obs_ctrl], [("eligible", [])])

        # 2. old
        s_old, obs_old = run_case("old")
        self.assertEqual(s_old["state"], "draining")
        self.assertFalse(s_old["attempts"][0]["completed"])
        self.assertEqual(s_old["attempts"][0]["cleanup_state"], "held_unknown")
        self.assertEqual(obs_old, [])

        # 3. empty & mismatch hold claims
        for case in ("empty", "mismatch"):
            s_c, _ = run_case(case)
            self.assertEqual(s_c["state"], "draining")
            self.assertEqual(s_c["attempts"][0]["cleanup_state"], "held_unknown")

        # 4. collision preserves BOTH mode values, flags ineligible, and namespaces cross-stage trace evidence
        s_col, obs_col = run_case("collision")
        self.assertEqual(s_col["state"], "closed")
        self.assertEqual([c["value"] for c in s_col["checks"] if c["key"] == "mode"], ["one", "two"])
        self.assertEqual([(r["eligibility"], r["exclusions"]) for _, r in obs_col], [("ineligible", ["mode"])])
        by_suffix = {e["path"].split("/raw/", 1)[1]: e for e in s_col["evidence"]}
        self.assertIn("trace", by_suffix)
        self.assertIn("collect/trace", by_suffix)
        self.assertEqual(by_suffix["trace"]["sha256"], hashlib.sha256(b"old").hexdigest())
        self.assertEqual(by_suffix["collect/trace"]["sha256"], hashlib.sha256(b"new").hexdigest())

        # 5. no_source marks undetermined metric_evidence
        s_ns, obs_ns = run_case("no_source")
        self.assertEqual(s_ns["state"], "closed")
        self.assertEqual(
            [(r["eligibility"], r["exclusions"]) for _, r in obs_ns],
            [("undetermined", ["metric_evidence"])],
        )

        # 6. ready="false" and completed="no" rejected
        for bad_case in ("bad_ready", "bad_completed"):
            s_bad, obs_bad = run_case(bad_case)
            self.assertEqual(s_bad["state"], "draining")
            self.assertFalse(s_bad["attempts"][0]["completed"])
            self.assertEqual(s_bad["attempts"][0]["cleanup_state"], "held_unknown")
            self.assertEqual(obs_bad, [])

        # 7. set_checkpoint(None) raising does not skip cleanup_and_restore
        cleaned = []

        class FailingUnbindCheckpointAdapter:
            def set_checkpoint(self, fn):
                if fn is None:
                    raise RuntimeError("unbind failed")

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True}

            def run_case(self, op, state):
                r = receipt()
                r.update(self.probe(op["slot"]))
                return r

            def collect(self, op, result, state):
                return {}

            def cleanup_and_restore(self, op, state, result):
                cleaned.append(True)
                return {"cleanup_state": "verified"}

        p_unbind = plan(("u-unbind",))
        p_unbind["slots"][0]["artifact"] = {"sha256": "a" * 64}
        s_unbind = self.engine.run(p_unbind, {"test": FailingUnbindCheckpointAdapter()})
        self.assertEqual(cleaned, [True])
        self.assertEqual(s_unbind["state"], "closed")
        self.assertEqual(s_unbind["attempts"][0]["cleanup_state"], "verified")

    def test_p1_5_repeated_resume_held_unknown_is_idempotent_and_p1_6_collect_path_survives_cleanup(self):
        """P1-5: 重复 resume 返回相同 held_unknown 不增检查也不增 revision；P1-6: collect Path 证据在 cleanup 删除源目录后仍可归档。"""
        # P1-5
        class StuckCleanupAdapter:
            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True}

            def run_case(self, op, state):
                r = receipt()
                r.update(self.probe(op["slot"]))
                return r

            def collect(self, op, result, state):
                return {}

            def cleanup_and_restore(self, op, state, result):
                return {
                    "cleanup_state": "held_unknown",
                    "checks": [{"key": "restore.lock", "value": "still_busy", "status": "mismatch"}],
                }

        p_stuck = plan(("u-stuck",))
        p_stuck["slots"][0]["artifact"] = {"sha256": "a" * 64}
        ad_stuck = StuckCleanupAdapter()
        s1 = self.engine.run(p_stuck, {"test": ad_stuck})
        self.assertEqual(s1["state"], "draining")
        rev1 = s1["revision"]
        checks1 = len(s1["checks"])

        s2 = self.engine.resume(p_stuck["plan_id"], {"test": ad_stuck})
        self.assertEqual(s2["state"], "draining")
        self.assertEqual(s2["revision"], rev1)
        self.assertEqual(len(s2["checks"]), checks1)

        # P1-6: collect returns a Path inside a temp dir that cleanup_and_restore deletes
        class EphemeralCollectAdapter:
            def __init__(self, tmp_parent):
                self.tmp_dir = tmp_parent / "ephemeral_collect_dir"

            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True}

            def run_case(self, op, state):
                r = receipt()
                r.update(self.probe(op["slot"]))
                return r

            def collect(self, op, result, state):
                self.tmp_dir.mkdir(parents=True, exist_ok=True)
                p_file = self.tmp_dir / "collected.bin"
                p_file.write_bytes(b"ephemeral-evidence-payload")
                return {"evidence": {"collected.bin": p_file}}

            def cleanup_and_restore(self, op, state, result):
                import shutil
                if self.tmp_dir.exists():
                    shutil.rmtree(self.tmp_dir)
                return {"cleanup_state": "verified"}

        p_eph = plan(("u-eph",))
        p_eph["slots"][0]["artifact"] = {"sha256": "a" * 64}
        ad_eph = EphemeralCollectAdapter(self.root)
        s_eph = self.engine.run(p_eph, {"test": ad_eph})
        self.assertEqual(s_eph["state"], "closed")
        self.assertFalse(ad_eph.tmp_dir.exists())
        collected_entries = [e for e in s_eph["evidence"] if e["path"].endswith("/collected.bin")]
        self.assertEqual(len(collected_entries), 1)
        archived = self.engine.evidence_root(p_eph["plan_id"]) / collected_entries[0]["path"]
        self.assertEqual(archived.read_bytes(), b"ephemeral-evidence-payload")

    def test_p1_9_extension_git_drift_and_resume_protocol_mismatch(self):
        """P1-9: 入口字节相同但 git commit/dirty 变化记录 drift；resume 时 staged/legacy 协议失配保持 held_unknown (protocol_mismatch)。"""
        from xhyper_bench.extensions import load_extension

        ext_file = self.root / "drift_ext.py"
        ext_file.write_text(
            "EXTENSION_NAME = 'demo'\nEXTENSION_VERSION = '1.0.0'\n",
            encoding="utf-8",
        )
        with patch("xhyper_bench.extensions._git_identity", return_value=("aaaa1111", False)):
            _, m_base = load_extension(ext_file, include_git=True)
        self.assertNotIn("drift", m_base)

        with patch("xhyper_bench.extensions._git_identity", return_value=("aaaa1111", True)):
            _, m_dirty = load_extension(ext_file, expected=m_base, include_git=True)
        self.assertIn("drift", m_dirty)
        self.assertEqual(m_dirty["drift"]["expected_sha256"], m_dirty["drift"]["actual_sha256"])
        self.assertEqual(m_dirty["drift"]["expected_git_dirty"], False)
        self.assertEqual(m_dirty["drift"]["actual_git_dirty"], True)

        with patch("xhyper_bench.extensions._git_identity", return_value=("bbbb2222", False)):
            _, m_commit = load_extension(ext_file, expected=m_base, include_git=True)
        self.assertIn("drift", m_commit)
        self.assertEqual(m_commit["drift"]["expected_git_commit"], "aaaa1111")
        self.assertEqual(m_commit["drift"]["actual_git_commit"], "bbbb2222")

        # Protocol mismatch on resume: staged operation resumed with legacy adapter
        class HeldStagedAdapter:
            def probe(self, slot):
                return {"actual_target_id": slot["target_id"], "actual_artifact_sha256": "a" * 64}

            def apply_preset(self, op, before):
                return {"ready": True}

            def run_case(self, op, state):
                r = receipt()
                r.update(self.probe(op["slot"]))
                return r

            def collect(self, op, result, state):
                return {}

            def cleanup_and_restore(self, op, state, result):
                return {"cleanup_state": "held_unknown"}

        class LegacyOnlyAdapter:
            def submit(self, op):
                raise AssertionError("legacy submit must not be called on staged protocol_mismatch")

            def poll(self, op):
                raise AssertionError("legacy poll must not be called on staged protocol_mismatch")

        p_proto = plan(("u-proto",))
        p_proto["slots"][0]["artifact"] = {"sha256": "a" * 64}
        s_init = self.engine.run(p_proto, {"test": HeldStagedAdapter()})
        self.assertEqual(s_init["state"], "draining")
        self.assertEqual(s_init["attempts"][0]["cleanup_state"], "held_unknown")

        s_resumed = self.engine.resume(p_proto["plan_id"], {"test": LegacyOnlyAdapter()})
        self.assertEqual(s_resumed["state"], "draining")
        self.assertEqual(s_resumed["attempts"][0]["cleanup_state"], "held_unknown")
        self.assertTrue(
            any(ev.get("reason") == "protocol_mismatch" or ev.get("reason_code") == "protocol_mismatch"
                for ev in s_resumed["events"]),
            s_resumed["events"],
        )

    def test_p1_11_receipts_rejects_non_string_clock_domain(self):
        """P1-11: receipts.validate 拒绝指标或检查中的非字符串 clock_domain=1。"""
        from xhyper_bench.engine import receipts

        req = {
            "operation_id": "op-1",
            "payload_sha256": "b" * 64,
            "slot": {"target_id": "u-1", "artifact": {"sha256": "a" * 64}},
        }
        r_metric = receipt()
        r_metric.update(
            operation_id="op-1",
            payload_sha256="b" * 64,
            actual_target_id="u-1",
            actual_artifact_sha256="a" * 64,
        )
        r_metric["metrics"][0]["clock_domain"] = 1
        with self.assertRaises(ValueError):
            receipts.validate(req, r_metric)

        r_check = receipt()
        r_check.update(
            operation_id="op-1",
            payload_sha256="b" * 64,
            actual_target_id="u-1",
            actual_artifact_sha256="a" * 64,
        )
        r_check["checks"][0]["clock_domain"] = 1
        with self.assertRaises(ValueError):
            receipts.validate(req, r_check)

    def test_p2_3_inspect_targets_probes_distinct_artifacts_and_variants_separately(self):
        """P2-3: inspect_targets 对同一 target_id 上不同 artifact 或 variant 分别探测，相同配置复用缓存。"""
        from xhyper_bench.adapters import inspect_targets

        probed = []

        class CountingProbeAdapter:
            def probe(self, slot):
                key = (slot["target_id"], slot["variant_id"], slot["artifact"].get("sha256"))
                probed.append(key)
                return {"actual_target_id": slot["target_id"], "variant": slot["variant_id"],
                        "actual_artifact_sha256": slot["artifact"].get("sha256")}

        p = plan(("u-same", "u-same", "u-same", "u-same"))
        p["variants"] = {"v1": {}, "v2": {}}
        p["slots"][0].update(variant_id="v1", artifact={"sha256": "a" * 64})
        p["slots"][1].update(variant_id="v2", artifact={"sha256": "a" * 64})
        p["slots"][2].update(variant_id="v1", artifact={"sha256": "b" * 64})
        p["slots"][3].update(variant_id="v1", artifact={"sha256": "a" * 64})

        res = inspect_targets(p, {"test": CountingProbeAdapter()})
        self.assertEqual(len(probed), 3)
        self.assertEqual(probed, [
            ("u-same", "v1", "a" * 64),
            ("u-same", "v2", "a" * 64),
            ("u-same", "v1", "b" * 64),
        ])
        self.assertEqual(res["slots"][0]["observed"]["variant"], "v1")
        self.assertEqual(res["slots"][1]["observed"]["variant"], "v2")
        self.assertEqual(res["slots"][2]["observed"]["actual_artifact_sha256"], "b" * 64)
        self.assertEqual(res["slots"][3]["observed"], res["slots"][0]["observed"])
