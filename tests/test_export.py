"""通过真实账本和导出目录验证回执与离线快照的共同契约。"""
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from xhyper_bench.engine import Engine, receipts
from xhyper_bench.export import export_snapshot, read_snapshot
from xhyper_bench.files import digest, encoded


class ExportContractsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        engine = Engine(self.root / "ledger")
        slot = dict(slot_id="s", target_id="board", adapter="fixture", timeout_s=3, resources=[],
                    case_id="read", case_version=1, variant_id="main", block_id="b")
        plan = dict(schema_version=1, plan_id=str(uuid4()), slots=[slot], max_attempts_per_slot=1)
        self.receipt = dict(
            completed=True, observation_end="endpoint", start_state="confirmed",
            target_state="exited", target_exit=0, cleanup_state="verified",
            evidence={"trace": b"ok"}, checks=[dict(key="mode", value="one")],
            metrics=[dict(metric_id="size", metric_version=1, unit="B", coverage="complete",
                          reason_code="ok", observation_kind="point", value=2, lower=None, upper=None)],
        )
        adapter = SimpleNamespace(apply=lambda op: self.receipt)
        self.snap = engine.run(plan, {"fixture": adapter})
        self.raw = engine.evidence_root(plan["plan_id"])
        self.out = self.root / "export"

    def test_reject_wrong_operation_digest_and_rehashed_bindings(self):
        """相同外层文件摘要无法代替原始操作载荷的计划格与尝试归属核验。"""
        for field in ("payload_sha256", "target_id", "slot", "plan_id", "attempt_id", "operation_id", "timeout_s"):
            with self.subTest(field=field):
                changed = copy.deepcopy(self.snap)
                operation = changed["operations"][0]
                payload = operation["payload"]
                if field == "payload_sha256":
                    operation[field] = "0" * 64
                else:
                    if field == "target_id":
                        payload["slot"][field] = "another-board"
                    elif field == "slot":
                        payload["slot"]["case_version"] = True
                    else:
                        payload[field] = "other"
                    operation["payload_sha256"] = digest(encoded(payload))
                with self.assertRaisesRegex(ValueError, "payload"):
                    export_snapshot(changed, self.raw, self.out)
                self.assertFalse(self.out.exists())
        exported = read_snapshot(export_snapshot(self.snap, self.raw, self.out))
        self.assertEqual(exported["operations"], self.snap["operations"])

    def test_offline_reader_checks_bindings_even_if_manifest_is_rebuilt(self):
        directory = export_snapshot(self.snap, self.raw, self.out)
        operation = self.snap["operations"][0]
        operation["payload"]["attempt_id"] = "other"
        operation["payload_sha256"] = digest(encoded(operation["payload"]))
        path = directory / "operations.jsonl"
        before = digest(path.read_bytes())
        path.write_bytes(encoded(operation))
        sums = directory / "SHA256SUMS"
        sums.write_text(sums.read_text().replace(before, digest(path.read_bytes())))
        with self.assertRaisesRegex(ValueError, "attempt_id"):
            read_snapshot(directory)

    def test_reject_inconsistent_ownership_and_invalid_refs(self):
        for table, field, value in (
            ("operations", "variant_id", "other"), ("attempts", "block_id", "other"),
            ("checks", "instance_id", "other"), ("metrics", "case_version", True),
            ("metrics", "event_refs", [True]), ("checks", "evidence_refs", [[]]),
            ("checks", "attempt_id", []), ("evidence", "operation_refs", 1),
        ):
            with self.subTest(table=table, field=field):
                changed = copy.deepcopy(self.snap)
                changed[table][0][field] = value
                with self.assertRaises(ValueError):
                    export_snapshot(changed, self.raw, self.out)

    def test_receipts_and_exports_reject_invalid_observation_fields(self):
        for table, field, value in (
            ("checks", "stage", []), ("metrics", "window", []), ("checks", "clock_domain", 123),
            ("metrics", "metric_id", {}), ("metrics", "role", ""), ("checks", "status", {}),
            ("metrics", "start_event", []), ("metrics", "end_event", " "),
            ("metrics", "observation_index", -1), ("checks", "observation_index", True),
            ("checks", "evidence_refs", [[]]),
        ):
            with self.subTest(table=table, field=field):
                bad = copy.deepcopy(self.receipt)
                bad[table][0][field] = value
                with self.assertRaises(ValueError):
                    receipts.validate({}, bad)
                changed = copy.deepcopy(self.snap)
                changed[table][0][field] = value
                with self.assertRaises(ValueError):
                    export_snapshot(changed, self.raw, self.out)

    def test_check_index_compares_within_one_attempt(self):
        for source in (self.receipt, self.snap):
            source["checks"].append(dict(source["checks"][0], value="two", observation_index=1))
        receipts.validate({}, self.receipt)
        result = read_snapshot(export_snapshot(self.snap, self.raw, self.out))
        self.assertEqual([r["value"] for r in result["checks"]], ["one", "two"])
        for source in (self.receipt, self.snap):
            source["checks"][-1]["observation_index"] = 0
        with self.assertRaisesRegex(ValueError, "duplicate"):
            receipts.validate({}, self.receipt)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            export_snapshot(self.snap, self.raw, self.out)
