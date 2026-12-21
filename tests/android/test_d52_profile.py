"""核对手册中每个角色声明的用例与真实 D52 计划，离线运行。"""
from pathlib import Path
import re
import unittest

from xhyper_bench.android import design, plugin
from xhyper_bench.android.experiment import experiment
from xhyper_bench.files import read_json
from xhyper_bench.planning import Registry, resolve_plan

from .fixture import REPO


class D52ProfileTests(unittest.TestCase):
    def setUp(self):
        self.inventory = read_json(REPO / "examples/android/inventory.example.json")
        self.registry = Registry()
        plugin.register(self.registry, state_root=Path("."), inventory=self.inventory)
        self.manual = (REPO / "docs/profiles/d52.md").read_text(encoding="utf-8")

    def test_all_documented_role_bindings_resolve(self):
        scenes = {"host": design.HOST, "primary": design.COEXIST, "guest": design.SECONDARY}
        documented = set()
        for line in self.manual.splitlines():
            if not re.match(r"^\| `(?:memory|cpu)\.", line):
                continue
            suffix, *columns, _ = [cell.strip() for cell in line.strip("|").split("|")]
            self.assertEqual(len(columns), len(scenes), line)
            for (namespace, scene), status in zip(scenes.items(), columns):
                if status == "—":
                    continue
                name = suffix.strip("`")
                key = (f"android.{namespace}.{name}", 1)
                self.assertNotIn(key, documented)
                documented.add(key)
                with self.subTest(case=key):
                    author = experiment(self.inventory, "phone", ["base"], scene, workload=name)
                    plan = resolve_plan(author, self.inventory, self.registry)
                    for slot in plan["slots"]:
                        self.assertEqual(slot["profiles"]["host"]["id"], "android.d52")
                        self.assertEqual((slot["case_id"], slot["case_version"]), key)
                        self.assertEqual(bool(slot["missing_capabilities"]),
                                         plan["analysis_set"] == "diagnostic")
                        role = "guest" if namespace == "guest" else "host"
                        self.assertEqual({m["role"] for m in slot["metrics"].values()}, {role})
        self.assertEqual(documented, set(self.registry.cases))

    def test_memory_suites_and_profiles(self):
        for suite, version in self.registry.suites:
            self.assertIn(f"`{suite}`", self.manual)
            self.assertEqual(version, 1)
            prefix = suite.rsplit(".", 1)[0]
            self.assertEqual([row["case_id"] for row in self.registry.suites[suite, version]],
                             [f"{prefix}.memory.{s}" for s in ("first-touch", "mapping", "random", "page-stride")])
        for scene in self.registry.scenarios:
            self.assertIn(f"`{scene}`", self.manual)
        for os_name, expected in (("linux", "default"), ("openharmony", "guest.openharmony")):
            self.inventory["targets"]["phone"]["roles"]["guest"]["os"] = os_name
            plan = experiment(self.inventory, "phone", ["base"], design.SECONDARY)
            slot = resolve_plan(plan, self.inventory, self.registry)["slots"][0]
            self.assertEqual(slot["profiles"]["host"]["id"], "android.d52")
            self.assertEqual(slot["profiles"]["guest"]["id"], expected)
