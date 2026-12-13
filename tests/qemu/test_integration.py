"""以真实 Engine 和人工工作机响应覆盖 QEMU 插件集成边界，无需模拟器和专用主机。"""
import copy
import gzip
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from xhyper_bench import isolation
from xhyper_bench.engine import Engine
from xhyper_bench.export import export_snapshot
from xhyper_bench.files import encoded, digest
from xhyper_bench.planning import Registry, resolve_plan
from xhyper_bench.qemu import artifacts, dispatch, images, launch, plugin
from xhyper_bench.qemu.regression import check
from xhyper_bench.reporting import report, trend

EXAMPLES = Path(__file__).resolve().parents[2] / "examples/qemu"


def initrd(*entries):
    raw = bytearray()
    for ino, (name, data) in enumerate((*entries, ("TRAILER!!!", b""))):
        fields = (ino, 0o100755, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0)
        raw.extend(b"070701" + b"".join(b"%08x" % i for i in fields) + name.encode() + b"\0")
        raw.extend(bytes(-len(raw) % 4) + data + bytes(-len(data) % 4))
    return gzip.compress(bytes(raw), mtime=0)


def image(config=b"CONFIG_XHYPER=y\n"):
    return (bytes(56) + b"ARMd\0Linux version 6.6-kylin test\0" + b"b"*40 + b"\0IKCFG_ST"
            + gzip.compress(config, mtime=0) + b"IKCFG_ED")


def ramdisk(kernel, helper=b"control"):
    return initrd(("guest/Image", kernel), ("sbin/crosvm", b"crosvm"), ("usr/bin/xhb-probe", b"probe"),
                  ("sbin/bench-guest-control", b"control"), ("opt/xhyper-bench/bin/tool", b"tool"),
                  ("opt/xhyper-bench/SHA256SUMS", (digest(b"tool") + "  bin/tool\n").encode()),
                  ("guest/initrd-shell.img", initrd(("sbin/bench-guest-control", helper))))


class Integration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name)
        self.engine = Engine(root / "state")
        for name, value in (("xhyper.img", b"hyp-mgr-" + image()), ("rootvm.gpkg", b"mgr"),
                            ("Image", image()), ("host-initrd.img", ramdisk(image()))):
            (root / name).write_bytes(value)
        (root / "PACK-LOCK.json").write_bytes(encoded(dict(
            profile="qemu", hyp_commit="a"*40, host_commit="b"*40, xhyper_image_sha256=digest(b"hyp-mgr-" + image()),
            rootvm_sha256=digest(b"mgr"), host_image_sha256=digest(image()))))
        argv = [launch.PROGRAM, "-m", "2g", "-smp", "2", "-cpu", "cortex-a76", "-machine", launch.MACHINE,
                "-kernel", "/old location/xhyper.img", "-initrd", "/old/host-initrd.img", "-append", launch.BOOT,
                "-nic", "none", "-nographic"]
        self.argv = ("\0".join(argv)+"\0").encode()
        (root / "qemu.argv0").write_bytes(self.argv)
        self.inv = artifacts.inventory({"reference": root, "candidate": root}, sys.executable)
        self.registry = Registry()
        plugin.register(self.registry, state_root=root / "state", inventory=self.inv)
        self.author = json.loads((EXAMPLES / "host-only.json").read_text())
        self.author.pop("suite")
        self.author["cases"] = [{"case_id": "host.boot", "case_version": 1}]
        self.environment = dict(fingerprint="fixed", issues=[], unknown=[])
        for mock in (patch.object(isolation, "_directory", return_value=root / "locks"),
                     patch.object(isolation, "other_emulators", return_value=False),
                     patch.object(dispatch.environment, "snapshot", return_value={"start_ns": 0, "end_ns": 1}),
                     patch.object(dispatch.environment, "assess", side_effect=lambda *_: copy.deepcopy(self.environment))):
            mock.start()
            self.addCleanup(mock.stop)

    def plan(self):
        return resolve_plan(self.author, self.inv, self.registry)

    def run_fake(self, request, directory):
        self.assertEqual(Path(request["argv"][10]).read_bytes(), b"hyp-mgr-" + image())
        self.assertNotEqual(Path(request["argv"][10]), self.root / "xhyper.img")
        for name in ("console.log", "events.jsonl", "stdout.txt"):
            (directory / name).write_bytes(b"measured\n")
        return dict(operation_id=request["operation_id"], payload_sha256=request["payload_sha256"],
                    actual_target_id=request["worker_id"], actual_artifact_sha256=request["actual_artifact_sha256"],
                    actual_artifact_components=request["actual_artifact_components"], completed=True,
                    cleanup_state="verified", host_boot_id=str(uuid4()), values={"host.boot.exec_to_response_ns": 1234},
                    facts={"worker.cpus": request["cpus"], "guest.mode":"absent",
                           "host.cpu.online_count":2, "host.kernel.release": "6.6-kylin", "host.driver.xhyper": True})

    def run_export(self):
        with patch.object(dispatch.worker, "run", side_effect=self.run_fake):
            snap = self.engine.run(self.plan(), self.registry.adapters)
        pid = snap["plan"]["plan_id"]
        return export_snapshot(snap, self.engine.evidence_root(pid), self.root / pid)

    def test_lifecycle(self):
        out = self.run_export()
        self.assertTrue(check(out, minimum_pairs=2)["passed"])
        self.assertFalse(check(out, minimum_pairs=3)["passed"])
        self.assertEqual(len(trend([out])["series"]), 1)

    def test_isolation_issues_and_unknown(self):
        for condition in ("issues", "unknown"):
            self.environment[condition] = ["emulator.cgroup"]
            out = self.run_export()
            self.assertFalse(check(out)["passed"])
            first = report([out])["plans"][0]["observations"][0]
            self.assertIn("worker.environment", first["exclusions"])
            self.environment[condition] = []
        self.author["analysis_set"] = "diagnostic"
        self.assertIn("diagnostic_only", check(self.run_export())["errors"])

    def test_gap_in_worker_observation_blocks_formal_scores(self):
        with patch.object(dispatch.environment, "snapshot", return_value={"start_ns": 1, "end_ns": 3_000_000_002}):
            out = self.run_export()
        self.assertFalse(check(out)["quality"]["passed"])
        row = report([out])["plans"][0]["observations"][0]
        self.assertIn("worker.environment", row["exclusions"])

    def test_examples_and_invalid_factor(self):
        for name in ("secondary-linux", "interference", "host-only", "memory-sweep"):
            self.author = json.loads((EXAMPLES / (name + ".json")).read_text())
            self.assertTrue(self.plan()["slots"])
        self.author = json.loads((EXAMPLES / "interference.json").read_text())
        self.author["variants"]["candidate"]["variant_conditions"]["guest.mode"] = "absent"
        with self.assertRaises(ValueError):
            self.plan()

    def test_executable_and_relocation(self):
        for bad in (self.argv[:-1], self.argv + b"-kernel\0bad\0", self.argv.replace(b"host ", b"shell "),
                    self.argv + b"-accel\0kvm\0"):
            with self.assertRaises(ValueError):
                launch.normalize(bad)
        (self.root / "Image").write_bytes(b"other")
        with self.assertRaises(ValueError):
            artifacts.bundle_identity(self.root, sys.executable)

    def test_damaged_build_proof_is_not_ignored(self):
        lock = json.loads((self.root / "PACK-LOCK.json").read_text())
        receipt = dict(head="b"*40, tree="c"*40, profile="production", rc=0,
                       source=dict(head="b"*40, tree="c"*40, dirty=False),
                       artifacts={"arch/arm64/boot/Image": {"sha256": digest(image())},
                                  ".config": {"sha256": digest(b"CONFIG_XHYPER=y\n")}})
        lock["host_build_identity_sha256"] = digest(encoded(receipt))
        (self.root / "PACK-LOCK.json").write_bytes(encoded(lock))
        with self.assertRaises(FileNotFoundError):
            artifacts.bundle_identity(self.root, sys.executable)
        path = self.root / "host-build-identity.json"
        path.write_bytes(encoded(receipt))
        self.assertEqual(artifacts.bundle_identity(self.root, sys.executable)[2], "6.6-kylin")
        receipt["source"]["dirty"] = True
        path.write_bytes(encoded(receipt))
        lock["host_build_identity_sha256"] = digest(encoded(receipt))
        (self.root / "PACK-LOCK.json").write_bytes(encoded(lock))
        with self.assertRaisesRegex(ValueError, "provenance"):
            artifacts.bundle_identity(self.root, sys.executable)

    def test_partial_lifecycle_retains_first_attempt_denominators(self):
        from xhyper_bench.qemu.regression import _lifecycle_coverage

        slots, attempts, evidence = [], [], []
        for i, (cycle, stage) in enumerate(((1, "READY"), (2, "REQUEST_SENT"), (2, "EXIT"))):
            slot_id = "s" + str(i)
            slots.append(dict(slot_id=slot_id, case_id="host.vm.lifecycle", variant_id="version"))
            attempts.append(dict(slot_id=slot_id, attempt_id=slot_id, attempt_no=1, authorized=True,
                                 operation_id=slot_id, host_boot_id="boot", completed=i == 2))
            endpoint = dict(stage=stage, cycle=cycle, value=0, operation_id=slot_id, host_boot_id="boot")
            body = encoded(dict(last_endpoint=endpoint))
            relative = f"attempts/{slot_id}/raw/result.json"
            path = self.root / relative
            path.parent.mkdir(parents=True)
            path.write_bytes(body)
            evidence.append(dict(path=relative, operation_id=slot_id, attempt_id=slot_id, sha256=digest(body)))
        slots.append(dict(slot_id="s3", case_id="host.vm.lifecycle", variant_id="version"))
        attempts.append(dict(attempts[0], attempt_no=2, attempt_id="retry", completed=True))
        data = _lifecycle_coverage(dict(slots=slots, attempts=attempts, evidence=evidence), self.root)
        self.assertEqual((data["planned"], data["authorized_first_attempts"]), (4, 3))
        self.assertEqual(data["confirmed"], dict(first_ready=3, first_exit=2, next_ready=1, second_exit=1, completed=1))
        self.assertEqual([r["waiting_for"] for r in data["slots"]], ["LOADED", "READY", None, None])

    def test_kernel_and_embedded_guest_identity(self):
        parts = self.inv["artifact_sets"]["reference"]["components"]
        self.assertEqual(parts["host_kernel"], parts["guest_kernel"])
        self.assertEqual(parts["host_config"], digest(b"CONFIG_XHYPER=y\n"))
        for bad in (b"CONFIG_XHYPER=m", b"CONFIG_HYPERVISOR=y"):
            with self.assertRaisesRegex(ValueError, "built-in"):
                images.kernel_identity(image(bad))
        with self.assertRaisesRegex(ValueError, "source commit"):
            images.kernel_identity(image(), "c"*40)
        with self.assertRaisesRegex(ValueError, "Klinux release"):
            images.kernel_identity(image().replace(b"6.6-kylin", b"6.5"))
        for bad in (ramdisk(b"another kernel"), ramdisk(image(), b"old control"),
                    initrd(("guest/Image", image()), ("./guest/Image", image())),
                    initrd(("opt/xhyper-bench/SHA256SUMS", (digest(b"tool") + "  bin/tool\n").encode()),
                           ("opt/xhyper-bench/bin/tool", b"modified"))):
            with self.assertRaises(ValueError):
                images.initrd_identity(bad, digest(image()))
        (self.root / "host.config").write_bytes(b"other config")
        with self.assertRaisesRegex(ValueError, "external kernel config"):
            artifacts.bundle_identity(self.root, sys.executable)

    def test_executor_identity_frozen_before_resource_claim(self):
        p = self.plan()
        adapter = self.registry.adapters["qemu"]
        self.assertEqual(p["slots"][0]["executor_sha256"], dispatch.code_identity())
        with patch.object(adapter, "executor_sha256", "d"*64), patch.object(dispatch.worker, "run") as worker:
            state = self.engine.run(p, self.registry.adapters)
        self.assertFalse(state["attempts"])
        worker.assert_not_called()
        with patch.object(dispatch, "code_identity", return_value="e"*64):
            self.assertFalse(adapter.probe(p["slots"][0])["ready"])
            with self.assertRaisesRegex(ValueError, "restart"):
                self.plan()

    def test_executor_changed_during_measurement(self):
        live = dispatch.LOADED_SHA256

        def mutate(request, directory):
            nonlocal live
            output = self.run_fake(request, directory)
            live = "e"*64
            return output

        with patch.object(dispatch, "code_identity", side_effect=lambda: live), \
                patch.object(dispatch.worker, "run", side_effect=mutate):
            state = self.engine.run(self.plan(), self.registry.adapters)
        self.assertFalse(state["metrics"])
        self.assertTrue(state["attempts"])
        self.assertFalse(any(a["completed"] for a in state["attempts"]))

    def test_foreign_host_facts_cannot_score(self):
        def fake(request, directory):
            response = self.run_fake(request, directory)
            response["facts"]["host.driver.xhyper"] = 1
            return response

        with patch.object(dispatch.worker, "run", side_effect=fake):
            snap = self.engine.run(self.plan(), self.registry.adapters)
        self.assertFalse(snap["metrics"])

    def test_frozen_order_and_margin(self):
        from xhyper_bench.qemu.experiment import experiment
        metric = "host.boot.exec_to_response_ns"
        self.author = experiment("host.boot", blocks=2, seed=123, performance_thresholds={metric: 200})
        plan = self.plan()
        self.assertEqual(plan["order_seed"], 123)
        self.author["performance_thresholds"][metric] = 0
        self.assertEqual(plan["performance_thresholds"], {metric: 200})
        with self.assertRaises(ValueError):
            self.plan()
        self.author["performance_thresholds"][metric] = 200
        self.author["blocks"][0]["variant_order"].reverse()
        with self.assertRaisesRegex(ValueError, "order"):
            self.plan()

    def test_changed_ramdisk_prevents_launch(self):
        p = self.plan()
        (self.root / "host-initrd.img").write_bytes(b"foreign")
        with patch.object(dispatch.worker, "run") as start:
            s = self.engine.run(p, self.registry.adapters)
        start.assert_not_called()
        self.assertFalse(s["metrics"])

    def test_two_roots_and_wrong_release(self):
        op, other = str(uuid4()), str(uuid4())
        claim = {"mode":"exclusive","cpus":[0]}
        self.assertTrue(isolation.acquire(op, claim, "one"))
        self.assertFalse(isolation.acquire(op, claim, "one"))
        with self.assertRaises(ValueError):
            isolation.release(op, "another")
        self.assertFalse(isolation.acquire(other, claim, "two"))
        self.assertEqual(self.engine.run(self.plan(), self.registry.adapters)["attempts"], [])
        isolation.release(op, "one")
        self.assertTrue(isolation.acquire(other, claim, "two"))

    def test_cpu_cache_and_numa_conflicts(self):
        left = dict(mode="partitioned", cpus=[0, 1], cache=[0, 1, 2], nodes=[0])
        right = dict(mode="partitioned", cpus=[4, 5], cache=[4, 5], nodes=[1])
        self.assertFalse(isolation.conflicts(left, right))
        for key in ("cpus", "cache", "nodes"):
            self.assertTrue(isolation.conflicts(left, {**right, key: left[key]}))
        with self.assertRaises(ValueError):
            isolation.reservation([max(os.sched_getaffinity(0)) + 1], "exclusive")

    def test_changed_placement_is_not_executed(self):
        plan = self.plan()
        self.inv["qemu"]["cpus"] = [min(os.sched_getaffinity(0))]
        self.assertFalse(self.registry.adapters["qemu"].probe(plan["slots"][0])["ready"])

    def test_generated_cross_uses_all_directed_pairs(self):
        from xhyper_bench.qemu.experiment import experiment
        self.author = experiment("host.cpu.integer", blocks=4, guest="cpu", cross=True)
        orders = [b["variant_order"] for b in self.author["blocks"]]
        self.assertEqual(len({(x, y) for order in orders for x, y in zip(order, order[1:])}), 12)
        with self.assertRaises(ValueError):
            self.plan()
        candidate = self.inv["artifact_sets"]["candidate"]
        candidate["components"]["image"] = "7"*64
        candidate["commits"]["xhyper"] = "7"*40
        candidate["sha256"] = digest(encoded(candidate["components"]))
        self.assertEqual(len(self.plan()["slots"]), 16)
        with self.assertRaises(ValueError):
            experiment("host.vm.lifecycle", blocks=2, guest="cpu")

    def test_abort_after_worker_exit_recovers_without_relaunch(self):
        plan = self.plan()
        plan["slots"] = plan["slots"][:1]

        def crash(request, directory):
            (directory / "console.log").write_bytes(b"last response")
            raise KeyboardInterrupt

        with patch.object(dispatch.worker, "run", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.engine.run(plan, self.registry.adapters)
        with patch.object(dispatch.worker, "run") as start:
            result = self.engine.resume(plan["plan_id"], self.registry.adapters)
            start.assert_not_called()
        self.assertEqual(result["attempts"][0]["observation_end"], "interrupted")
        self.assertFalse(result["metrics"])
        self.assertIn("console.log", [Path(row["path"]).name for row in result["evidence"]])

    def test_metadata_missing_after_authorization_retains_worker(self):
        op = str(uuid4())
        directory = self.root / "orphan"
        identity = directory / "qemu-process"
        identity.mkdir(parents=True)
        (identity / "started.json").write_text("{}")
        claim = dict(mode="exclusive", cpus=[0])
        self.assertTrue(isolation.acquire(op, claim, isolation.owner(directory)))
        self.assertEqual(dispatch.stop(directory, op, .1), "held_unknown")
        self.assertFalse(isolation.available(claim))

    def test_same_image_changed_commit_is_not_authorized(self):
        plan = self.plan()
        path = self.root / "manager-result.json"
        path.write_bytes(encoded(dict(files={"rootvm.gpkg": digest(b"mgr")},
                                      manager_commit="c"*40, abi_commit="d"*40)))
        self.assertFalse(self.registry.adapters["qemu"].probe(plan["slots"][0])["ready"])

    def test_denied_activation_of_incomplete_partition(self):
        def policy(path, *args, **kwargs):
            return {"cgroup": "0::/cpu-test", "cpuset.cpus.partition":"isolated",
                    "cpuset.cpus.effective":"1", "memory.max":"2147483648",
                    "memory.swap.max":"0", "cpuset.mems.effective":"0"}[path.name]
        with patch.object(Path, "read_text", policy), patch.object(os, "sched_getaffinity", return_value={1}), \
                patch.object(isolation, "_cpu_domain", return_value=({0, 1}, {0, 1})):
            with self.assertRaisesRegex(ValueError, "SMT"):
                isolation.reservation([1], "partitioned")

    def test_recovery_removes_private_copies_only_after_stop(self):
        operation = str(uuid4())
        directory = self.root / "interrupted"
        copies = directory / "boot-inputs"
        copies.mkdir(parents=True)
        for name in ("xhyper.img", "host-initrd.img"):
            (copies / name).write_bytes(b"private copy")
        log = directory / "console.log"
        log.write_bytes(b"keep")
        claim = dict(mode="exclusive", cpus=[0])
        self.assertTrue(isolation.acquire(operation, claim, isolation.owner(directory)))
        with patch.object(dispatch, "kill_recorded_worker", return_value="held_unknown"):
            self.assertEqual(dispatch.stop(directory, operation, 1), "held_unknown")
            self.assertTrue(copies.exists())
        self.assertEqual(dispatch.stop(directory, operation, 1), "verified")
        self.assertFalse(copies.exists())
        self.assertEqual(log.read_bytes(), b"keep")
        self.assertTrue(isolation.available(claim))
