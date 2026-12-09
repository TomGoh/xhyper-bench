"""验证执行账本的重试、资源互斥、证据归档及强制终止后的恢复行为。

多数用例按顺序提供适配器回执。中断测试在独立子进程运行控制器，用同步到文件的
操作标识表示接收方确实启动过，供父进程恢复时核对。
"""
from contextlib import closing
import copy
import hashlib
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
