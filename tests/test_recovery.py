"""验证跨会话、预设、证据和回执的组合故障。"""

import multiprocessing
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_engine import Engine, plan, receipt
from xhyper_bench.export import export_snapshot
from xhyper_bench.reporting.observations import classify_observations


def experiment():
    p = plan()
    p["independent_unit"] = "block"
    p["slots"][0].update(
        artifact={"sha256": "a" * 64},
        metrics={"count": dict(metric_version=1, unit="count", direction="neutral")},
    )
    return p


class Adapter:
    def probe(self, slot):
        return dict(actual_target_id=slot["target_id"], actual_artifact_sha256="a" * 64)

    def apply_preset(self, op, before):
        return {"ready": True}

    def run_case(self, op, state):
        return dict(receipt(), actual_target_id=op["slot"]["target_id"])

    def collect(self, op, result, state):
        return {}

    def cleanup_and_restore(self, op, state, result):
        return {"cleanup_state": "verified"}


class SessionAdapter(Adapter):
    close_ok = clean_ok = False

    def open_session(self, ctx):
        return {"job": 42}

    def close_session(self, ctx, handle):
        if not self.close_ok:
            raise RuntimeError()
        return True

    def cleanup_and_restore(self, op, state, result):
        return {"cleanup_state": "verified" if self.clean_ok else "held_unknown"}


def crash_during_cleanup(root, p):
    import os

    class Crash(Adapter):
        def collect(self, op, result, state):
            path = root / "temporary"
            path.write_bytes(b"serial output")
            return {"evidence": {"serial.raw": path}}

        def cleanup_and_restore(self, op, state, result):
            (root / "temporary").unlink()
            os._exit(37)

    Engine(root).run(p, {"test": Crash()})


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.engine = Engine(self.root)

    def test_resource_handover_requires_both_confirmations(self):
        for close_first in (False, True):
            with self.subTest(close_first=close_first):
                p, competitor = experiment(), experiment()
                adapter = SessionAdapter()
                self.engine.run(p, {"test": adapter})
                adapter.clean_ok, adapter.close_ok = not close_first, close_first
                s = self.engine.resume(p["plan_id"], {"test": adapter})
                self.assertEqual(s["state"], "draining")
                blocked = self.engine.run(competitor, {"test": Adapter()})
                self.assertFalse(blocked["attempts"])
                adapter.clean_ok = adapter.close_ok = True
                self.assertEqual(self.engine.resume(p["plan_id"], {"test": adapter})["state"], "closed")
                self.assertEqual(self.engine.resume(competitor["plan_id"], {"test": Adapter()})["state"], "closed")

    def test_negative_close_and_missing_handle(self):
        class Fail(SessionAdapter):
            clean_ok = True

            def open_session(self, ctx):
                return object()

            def close_session(self, ctx, handle):
                if handle is not None:
                    return False
                if self.close_ok:
                    return {"closed": True, "session_id": ctx["session_id"]}

        a, p = Fail(), experiment()
        self.assertEqual(self.engine.run(p, {"test": a})["state"], "draining")
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "draining")
        a.close_ok = True
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "closed")

    def test_state_does_not_alias_checkpoints_or_adapters(self):
        seen = []

        class State(Adapter):
            def set_checkpoint(self, fn):
                self.checkpoint = fn

            def apply_preset(self, op, before):
                self.checkpoint({"remote": {"job": "id"}, "applied": {"mode": {"previous": "old"}}})
                self.checkpoint({"remote": {"boot": "boot"}})
                return {"ready": True, "applied": {"mode": {"previous": "new"}}}

            def run_case(self, op, state):
                state["applied"]["mode"]["previous"] = "changed"
                return super().run_case(op, state)

            def cleanup_and_restore(self, op, state, result):
                seen.append(state.copy())
                state.clear()
                return {"cleanup_state": "held_unknown" if result else "verified"}

        p = experiment()
        self.engine.run(p, {"test": State()})
        self.engine.resume(p["plan_id"], {"test": State()})
        self.assertEqual(len(seen), 2)
        for state in seen:
            self.assertEqual(state["remote"], {"job": "id", "boot": "boot"})
            self.assertEqual(state["applied"]["mode"]["previous"], "old")

    def test_preset_target_switch_blocks_launch(self):
        a = Adapter()
        a.apply_preset = lambda *_: dict(ready=True, actual_target_id="other")
        with patch.object(a, "run_case", wraps=a.run_case) as run:
            s = self.engine.run(experiment(), {"test": a})
        run.assert_not_called()
        self.assertFalse(s["metrics"])

    def test_probe_cannot_redirect_request(self):
        a = Adapter()

        def probe(slot):
            slot["target_id"] = "other"
            return {"actual_target_id": "other"}

        a.probe = probe
        with patch.object(a, "apply_preset", wraps=a.apply_preset) as apply:
            self.engine.run(experiment(), {"test": a})
        apply.assert_not_called()

    def test_request_mutation_cannot_authorize_stale_receipt(self):
        class Stale(Adapter):
            def run_case(self, op, state):
                op["operation_id"] = "stale"
                return dict(super().run_case(op, state), operation_id="stale")

        s = self.engine.run(experiment(), {"test": Stale()})
        self.assertEqual(s["state"], "draining")
        self.assertFalse(s["metrics"])

    def test_explicit_identity_problems_survive_assembly(self):
        a = Adapter()
        a.collect = lambda *_: dict(identity_issues=["different_guest"])
        s = self.engine.run(experiment(), {"test": a})
        self.assertIn("different_guest", next(classify_observations(s))[1]["exclusions"])

    def test_cleanup_belongs_to_original_target_even_on_resume(self):
        p, a = experiment(), Adapter()
        a.cleanup_and_restore = lambda *_: dict(cleanup_state="verified", actual_target_id="other")
        self.assertEqual(self.engine.run(p, {"test": a})["state"], "draining")
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "draining")
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": Adapter()})["state"], "closed")

    def test_unreadable_evidence_still_runs_cleanup(self):
        a = Adapter()
        path = self.root / "file"
        path.touch()
        a.collect = lambda *_: dict(evidence={"log": path})
        original = Path.open

        def unreadable(file, *args, **kwargs):
            if file == path:
                raise PermissionError()
            return original(file, *args, **kwargs)

        with patch.object(a, "cleanup_and_restore", wraps=a.cleanup_and_restore) as clean:
            with patch.object(Path, "open", unreadable), self.assertRaises(PermissionError):
                self.engine.run(experiment(), {"test": a})
        clean.assert_called_once()

    def test_same_stage_conflict_keeps_both_readings(self):
        for values in (("one", "two"), ("two", "one")):
            p, a = experiment(), Adapter()
            p["condition_policy"] = {"mode": "must_match"}
            a.collect = lambda *_: dict(checks=[dict(key="mode", value=v) for v in values])
            s = self.engine.run(p, {"test": a})
            self.assertEqual([c["value"] for c in s["checks"] if c["key"] == "mode"], list(values))
            self.assertIn("mode", next(classify_observations(s))[1]["exclusions"])

    def test_preset_only_cannot_supply_measurement(self):
        a = Adapter()
        a.apply_preset = lambda *_: dict(ready=True, evidence={"config.json": b"preset"})
        a.run_case = lambda *_: dict(receipt(), actual_target_id="unit-1", evidence={})
        s = self.engine.run(experiment(), {"test": a})
        self.assertEqual(s["metrics"][0]["evidence_refs"], [])
        self.assertIn("metric_evidence", next(classify_observations(s))[1]["exclusions"])

    def test_recovery_preserves_unscored_measurement_files(self):
        p = experiment()
        child = multiprocessing.get_context("spawn").Process(target=crash_during_cleanup, args=(self.root, p))
        child.start()
        child.join(15)
        self.assertEqual(child.exitcode, 37)
        s = self.engine.resume(p["plan_id"], {"test": Adapter()})
        self.assertEqual(s["attempts"][0]["observation_end"], "interrupted")
        self.assertFalse(s["metrics"])
        out = self.root / "out"
        export_snapshot(s, self.engine.evidence_root(p["plan_id"]), out)
        self.assertEqual([f.read_bytes() for f in out.rglob("serial.raw")], [b"serial output"])

    def test_wrong_components_cannot_be_overwritten(self):
        p = experiment()
        p["slots"][0]["artifact"]["components"] = {"hyp": "a" * 64}

        class Changed(Adapter):
            def apply_preset(self, op, before):
                return dict(ready=True, actual_artifact_components={"hyp": "b" * 64})

            def run_case(self, op, state):
                state["actual_artifact_components"]["hyp"] = "a" * 64
                return dict(super().run_case(op, state), actual_artifact_components=state["actual_artifact_components"])

        s = self.engine.run(p, {"test": Changed()})
        self.assertIn("artifact_component:hyp", next(classify_observations(s))[1]["exclusions"])

    def test_contradictory_cleanup_is_not_success(self):
        a = Adapter()
        a.apply_preset = lambda *_: {"ready": True, "applied": {"mode": {"previous": 1}}}
        a.cleanup_and_restore = lambda *_: dict(cleanup_state="not_needed",
                                               checks=[dict(key="restore.mode", status="fail", value=2)])
        self.assertEqual(self.engine.run(experiment(), {"test": a})["state"], "draining")

    def test_queue_and_session_timeouts(self):
        import time

        class Delayed(SessionAdapter):
            clean_ok = True
            stage_timeouts = {"open_session_s": 0.03, "close_session_s": 0.03, "queue_s": 0.03}
            waiting = "queue"

            def wait_for_capacity(self, slot):
                if self.waiting == "queue":
                    time.sleep(1)
                return True

            def open_session(self, ctx):
                if self.waiting == "open":
                    time.sleep(1)
                return {"session_id": ctx["session_id"]}

            def close_session(self, ctx, handle):
                if self.waiting == "close":
                    time.sleep(1)
                return {"closed": True, "session_id": ctx["session_id"]}

        a, p = Delayed(), experiment()
        s = self.engine.run(p, {"test": a})
        self.assertEqual(s["slots"][0]["reason"], "capacity_unavailable")
        a.waiting = "open"
        s = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(s["slots"][0]["reason"], "session_open_error")
        self.assertEqual(s["operations"][0]["state"], "prepared")
        a.waiting = None
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "closed")
        p = experiment()
        a.waiting = "close"
        self.assertEqual(self.engine.run(p, {"test": a})["state"], "draining")
        a.waiting = None
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "closed")

    def test_case_deadline_still_collects_and_cleans(self):
        import time

        a = Adapter()
        a.run_case = lambda *_: time.sleep(3)
        p = experiment()
        p["slots"][0]["timeout_s"] = 1
        with patch.object(a, "cleanup_and_restore", wraps=a.cleanup_and_restore) as clean:
            s = self.engine.run(p, {"test": a})
        clean.assert_called_once()
        self.assertEqual(s["attempts"][0]["observation_end"], "deadline")
        self.assertEqual(s["state"], "closed")

    def test_capacity_wait_does_not_reserve_idle_device(self):
        a = SessionAdapter()
        a.wait_for_capacity = lambda slot: False
        s = self.engine.run(experiment(), {"test": a})
        self.assertEqual(s["slots"][0]["reason"], "capacity_unavailable")
        self.assertFalse(s["attempts"])
        other = self.engine.run(experiment(), {"test": Adapter()})
        self.assertEqual(other["state"], "closed")

    def test_close_proof_must_belong_to_session(self):
        a, p = SessionAdapter(), experiment()
        a.clean_ok = True
        a.close_session = lambda ctx, handle: dict(closed=True, actual_target_id="other")
        self.assertEqual(self.engine.run(p, {"test": a})["state"], "draining")
        for patch in ({"plan_id": "other"}, {"identity_issues": ["wrong_session"]}):
            a.close_session = lambda ctx, handle: dict(closed=True, **patch)
            self.assertEqual(self.engine.resume(p["plan_id"], {"test": a})["state"], "draining")
        other = self.engine.run(experiment(), {"test": Adapter()})
        self.assertFalse(other["attempts"])

    def test_checkpoint_binding_cannot_be_swallowed_by_backend(self):
        class Stale(Adapter):
            def set_checkpoint(self, fn):
                self.checkpoint = fn

            def apply_preset(self, op, before):
                self.checkpoint({"applied": {"mode": {"previous": "old"}}})
                try:
                    self.checkpoint({"operation_id": "wrong", "actual_target_id": "foreign"})
                except ValueError:
                    pass
                return {"ready": True}

        a = Stale()
        with patch.object(a, "run_case") as run, patch.object(a, "cleanup_and_restore",
                                                            wraps=a.cleanup_and_restore) as clean:
            s = self.engine.run(experiment(), {"test": a})
        self.assertEqual(s["state"], "draining")
        run.assert_not_called()
        self.assertEqual(clean.call_args.args[1]["applied"]["mode"]["previous"], "old")

    def test_cross_stage_measurement_unit_conflict_excludes_score(self):
        a = Adapter()
        a.run_case = lambda *_: dict(receipt(), actual_target_id="unit-1",
                                     host_boot_id="boot-a", guest_instance_id="guest-a")
        a.collect = lambda *_: dict(host_boot_id="boot-b", guest_instance_id="guest-b")
        s = self.engine.run(experiment(), {"test": a})
        row = next(classify_observations(s))[1]
        self.assertEqual(row["host_boot_id"], "boot-a")
        self.assertIn("cross_stage_host_boot_id_mismatch", row["exclusions"])
        self.assertIn("cross_stage_guest_instance_id_mismatch", row["exclusions"])

    def test_observation_cannot_claim_foreign_slot(self):
        for table, key in (("metrics", "slot_id"), ("checks", "instance_id"), ("metrics", "operation_id")):
            with self.subTest(table=table, key=key):
                p, a = experiment(), Adapter()
                result = a.run_case({"slot": p["slots"][0]}, {})
                result[table][0][key] = "foreign"
                a.run_case = lambda *_: result
                s = self.engine.run(p, {"test": a})
                self.assertFalse(s["metrics"])
                self.assertEqual(s["state"], "draining")
                self.engine.resume(p["plan_id"], {"test": Adapter()})

    def test_component_manifest_can_arrive_in_parts(self):
        p, a = experiment(), Adapter()
        slot = p["slots"][0]
        slot["artifact"]["components"] = {"hyp": "a" * 64, "host": "b" * 64, "guest": "c" * 64}
        metrics = slot["metrics"]
        metrics["guest"] = dict(metrics["count"], required_components=["guest"])
        metrics["count"]["required_components"] = ["host", "hyp"]
        a.apply_preset = lambda *_: dict(ready=True, actual_artifact_components={"hyp": "a" * 64})
        result = a.run_case({"slot": slot}, {})
        result["metrics"].append(dict(result["metrics"][0], metric_id="guest"))
        a.run_case = lambda *_: result
        a.collect = lambda *_: dict(actual_artifact_components={"host": "b" * 64})
        s = self.engine.run(p, {"test": a})
        rows = {row["metric_id"]: row for _, row in classify_observations(s)}
        self.assertFalse(rows["count"]["exclusions"])
        self.assertIn("artifact_component:guest", rows["guest"]["exclusions"])

    def test_recovery_rejects_foreign_artifact(self):
        a, p = Adapter(), experiment()
        a.cleanup_and_restore = lambda *_: dict(cleanup_state="held_unknown")
        self.engine.run(p, {"test": a})
        a.cleanup_and_restore = lambda *_: dict(cleanup_state="verified", actual_artifact_sha256="b" * 64)
        s = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(s["state"], "draining")
        self.assertIn("cleanup_pending", next(classify_observations(s))[1]["exclusions"])
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": Adapter()})["state"], "closed")

    def test_recovery_uses_original_cleanup_namespace(self):
        p, a = experiment(), Adapter()
        name = "device/raw.bin"
        def cleanup(op, state, result):
            return dict(cleanup_state="verified" if result is None else "held_unknown",
                        evidence={name: b"restored"},
                        checks=[dict(key="restore.mode", value="ok", evidence_refs=[name])])

        a.cleanup_and_restore = cleanup
        self.assertEqual(self.engine.run(p, {"test": a})["state"], "draining")
        s = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(s["state"], "closed")
        checks = [c for c in s["checks"] if c["key"] == "restore.mode"]
        self.assertEqual(len(checks), 1)
        self.assertTrue(checks[0]["evidence_refs"][0].endswith("raw/cleanup/device/raw.bin"))
        self.assertTrue(s["metrics"][0]["evidence_refs"][0].endswith("raw/device/raw.bin"))
        out = self.root / "out"
        export_snapshot(s, self.engine.evidence_root(p["plan_id"]), out)
        self.assertEqual({f.read_bytes() for f in out.rglob("raw.bin")}, {b"restored", b"\x00\xfe"})

    def test_control_evidence_is_not_a_measurement_source(self):
        a = Adapter()
        a.run_case = lambda *_: dict(receipt(), actual_target_id="unit-1",
                                     evidence={"lifecycle/started": b"1", "cleanup.json": b"{}",
                                               "recovery.json": b"{}"})
        s = self.engine.run(experiment(), {"test": a})
        self.assertEqual(s["metrics"][0]["evidence_refs"], [])
        self.assertIn("metric_evidence", next(classify_observations(s))[1]["exclusions"])

    def test_restore_observations_preserve_windows_and_replay_without_new_revision(self):
        a, p = Adapter(), experiment()
        def cleanup(*_):
            return dict(cleanup_state="held_unknown", checks=[
                dict(key="mode", window="before", value="ok"),
                dict(key="mode", window="after", value="ok"),
                dict(key="mode", window="after", value="changed"),
            ])

        a.cleanup_and_restore = cleanup
        first = self.engine.run(p, {"test": a})
        second = self.engine.resume(p["plan_id"], {"test": a})
        self.assertEqual(first["revision"], second["revision"])
        self.assertEqual([(c["window"], c["value"]) for c in second["checks"] if c["key"] == "mode"],
                         [("restore.before", "ok"), ("restore.after", "ok"), ("restore.after", "changed")])

    def test_unready_preset_still_requires_explicit_cleanup(self):
        a = Adapter()
        a.apply_preset = lambda *_: {"ready": False}
        a.cleanup_and_restore = lambda *_: {}
        p = experiment()
        self.assertEqual(self.engine.run(p, {"test": a})["state"], "draining")
        self.assertEqual(self.engine.resume(p["plan_id"], {"test": Adapter()})["state"], "closed")
