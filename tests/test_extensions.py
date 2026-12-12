"""在入口字节和仓库状态相同的条件下独立验证扩展身份。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xhyper_bench.extensions import load_extension
from xhyper_bench.files import digest


class ExtensionIdentityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.entry = self.root / "plugin.py"
        self.entry.write_text("EXTENSION_NAME = 'fixture'\n")
        git = patch("xhyper_bench.extensions._git_identity", return_value=("a" * 40, True))
        git.start()
        self.addCleanup(git.stop)

    def test_changed_version_with_unchanged_entry(self):
        self.entry.write_text("import os\nEXTENSION_VERSION = os.environ['FIXTURE_VERSION']\n")
        with patch.dict(os.environ, FIXTURE_VERSION="1.2.3"):
            _, frozen = load_extension(self.entry)
        with patch.dict(os.environ, FIXTURE_VERSION="1.3.0"):
            _, actual = load_extension(self.entry, frozen)
            self.assertEqual(actual["drift"]["expected_version"], "1.2.3")
            self.assertEqual(actual["drift"]["actual_version"], "1.3.0")
            with self.assertRaisesRegex(ValueError, "extension changed"):
                load_extension(self.entry, frozen, strict=True)

    def test_dirty_to_dirty_sibling_content_and_removal(self):
        sibling = self.root / "helper.py"
        sibling.write_text("v = 1\n")
        _, frozen = load_extension(self.entry)
        self.assertEqual(frozen["dependencies"], {"helper.py": digest(sibling.read_bytes())})
        self.assertNotIn("drift", load_extension(self.entry, frozen)[1])
        sibling.write_text("v = 2\n")
        _, actual = load_extension(self.entry, frozen)
        self.assertEqual(actual["drift"]["expected_dependencies"], frozen["dependencies"])
        self.assertEqual(actual["drift"]["actual_dependencies"], {"helper.py": digest(sibling.read_bytes())})
        with self.assertRaisesRegex(ValueError, "extension changed"):
            load_extension(self.entry, frozen, strict=True)
        sibling.unlink()
        self.assertEqual(load_extension(self.entry, frozen)[1]["drift"]["actual_dependencies"], {})

    def test_declared_dependencies_and_legacy_identity(self):
        self.entry.write_text("EXTENSION_DEPENDENCIES = ['probes/definition.txt']\n")
        dep = self.root / "probes" / "definition.txt"
        dep.parent.mkdir()
        dep.write_text("input")
        _, frozen = load_extension(self.entry)
        legacy = {key: val for key, val in frozen.items() if key != "dependencies"}
        (self.root / "unrelated.py").write_text("x = 1")
        self.assertNotIn("drift", load_extension(self.entry, frozen)[1])
        dep.write_text("changed")
        self.assertIn("drift", load_extension(self.entry, frozen)[1])
        self.assertNotIn("drift", load_extension(self.entry, legacy)[1])
        self.assertNotIn("drift", load_extension(self.entry, legacy["sha256"], include_git=False)[1])

    def test_worker_checks_registered_dependencies_before_loading(self):
        marker = self.root / "loaded"
        self.entry.write_text("from pathlib import Path\nPath(__file__).with_name('loaded').touch()\n")
        sibling = self.root / "helper.py"
        sibling.write_text("v = 1")
        _, frozen = load_extension(self.entry)
        sibling.write_text("v = 2")
        module, current = load_extension(self.entry, frozen)
        pinned = module.__xhyper_bench_manifest__
        self.assertNotIn("drift", pinned)
        self.assertEqual(pinned["dependencies"], current["dependencies"])
        _, worker = load_extension(self.entry, pinned, strict=True, include_git=False)
        self.assertNotIn("drift", worker)
        marker.unlink()
        sibling.write_text("v = 3")
        with self.assertRaisesRegex(ValueError, "extension changed"):
            load_extension(self.entry, pinned, strict=True, include_git=False)
        self.assertFalse(marker.exists())

    def test_reject_bad_dependencies(self):
        (self.root / "link.py").symlink_to(self.entry)
        for paths in ("one", [None], ["../other"], ["/tmp/file"], ["link.py"], ["./file"], ["plugin.py"]):
            with self.subTest(paths=paths):
                self.entry.write_text(f"EXTENSION_DEPENDENCIES = {paths!r}\n")
                with self.assertRaisesRegex(ValueError, "EXTENSION_DEPENDENCIES"):
                    load_extension(self.entry)
