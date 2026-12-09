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
    def setUp(self):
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
        run = subprocess.run([*self.command, *args], capture_output=True, text=True, timeout=20)
        if ok:
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)
        self.assertNotEqual(run.returncode, 0)
        return run.stderr

    def plan(self, *, single=True, sha=None, timeout=None):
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
        self.call("export", self.pid, "--out", self.out)
        return [json.loads(line) for line in (self.out / "attempts.jsonl").read_text().splitlines()]

    def test_full_cli_and_offline_report(self):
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
        self.plan()
        plan = json.loads(self.frozen.read_text())
        plan["slots"][0]["timeout_s"] += 1
        self.frozen.write_text(json.dumps(plan))
        self.assertIn("plan digest mismatch", self.call("run", self.frozen, ok=False))
        self.assertFalse(self.state.exists())

    def test_wrong_artifact_and_extension_drift(self):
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
        with self.plugin.open("a") as dst:
            dst.write("\n" + hook)

    def test_calibration_mismatch_is_recorded_without_filtering_measurements(self):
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
        self.add_hook("import time\nbase_prepare = prepare\ndef prepare(slot):\n"
                      "    time.sleep(1.1)\n    base_prepare(slot)\n")
        self.plan(timeout=1)
        self.assertEqual(self.call("run", self.frozen)["slots"], {"completed": 1})

    def test_timeout_during_case(self):
        self.add_hook("def exercise(op):\n    import time\n    time.sleep(30)\n")
        self.plan(timeout=1)
        self.assertEqual(self.call("run", self.frozen)["slots"], {"exhausted": 1})
        attempt, = self.export()
        self.assertEqual((attempt["observation_end"], attempt["start_state"]), ("deadline", "confirmed"))
        self.assertFalse(attempt["completed"])

    def test_resume_after_controller_killed(self):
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
        limit = time.monotonic() + 5
        while not predicate():
            if time.monotonic() > limit:
                self.fail("timed out waiting for local receiver")
            time.sleep(.02)


if __name__ == "__main__":
    unittest.main()
