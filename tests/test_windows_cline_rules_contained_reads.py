"""Windows Cline rules are read only when they stay inside their containment root.

Symlinks stand in for NTFS junctions; both resolve outside the root and are refused.
unittest, not pytest: CI runs ``python -m unittest discover -s tests -t .``.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from coding_discovery_tools.windows.cline.cline_rules_extractor import (  # noqa: E402
    WindowsClineRulesExtractor,
)


@unittest.skipUnless(os.name == "posix", "needs POSIX symlinks")
class TestWindowsClineRulesContainedReads(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="cline-home-"))
        self.other = Path(tempfile.mkdtemp(prefix="cline-other-"))
        (self.other / "Rules").mkdir()
        (self.other / "Rules" / "secret.md").write_text("OTHER-USER-SECRET", encoding="utf-8")
        self.extractor = WindowsClineRulesExtractor()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.other, ignore_errors=True)

    def test_global_rule_inside_home_is_read(self):
        rules = self.home / "Documents" / "Cline" / "Rules"
        rules.mkdir(parents=True)
        (rules / "mine.md").write_text("my rule", encoding="utf-8")
        info = self.extractor._extract_single_rule_file_with_root(rules / "mine.md", self.home)
        self.assertIsNotNone(info)
        self.assertEqual(info["content"], "my rule")

    def test_global_rules_dir_redirected_outside_home_is_refused(self):
        cline = self.home / "Documents" / "Cline"
        cline.parent.mkdir(parents=True)
        os.symlink(self.other, cline)
        info = self.extractor._extract_single_rule_file_with_root(cline / "Rules" / "secret.md", self.home)
        self.assertIsNone(info)

    def test_project_rule_redirected_outside_project_is_refused(self):
        clinerules = self.home / "proj" / ".clinerules"
        clinerules.mkdir(parents=True)
        os.symlink(self.other / "Rules" / "secret.md", clinerules / "secret.md")
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(clinerules / "secret.md"))

    def test_project_dir_redirected_to_another_project_is_refused(self):
        (self.other / "theirs" / ".clinerules").mkdir(parents=True)
        (self.other / "theirs" / ".clinerules" / "secret.md").write_text("OTHER-USER-SECRET", encoding="utf-8")
        os.symlink(self.other / "theirs", self.home / "proj")
        rule = self.home / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))



@unittest.skipUnless(os.name == "nt", "NTFS junctions exist only on Windows")
class TestWindowsClineRulesJunctions(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="cline-home-"))
        self.other = Path(tempfile.mkdtemp(prefix="cline-other-"))
        (self.other / "Rules").mkdir()
        (self.other / "Rules" / "secret.md").write_text("OTHER-USER-SECRET", encoding="utf-8")
        self.extractor = WindowsClineRulesExtractor()

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.other, ignore_errors=True)

    def _junction(self, link: Path, target: Path) -> None:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)

    def test_plain_project_rule_is_read(self):
        home = self.home.resolve()
        (home / "proj" / ".clinerules").mkdir(parents=True)
        (home / "proj" / ".clinerules" / "mine.md").write_text("my rule", encoding="utf-8")
        info = self.extractor._extract_single_rule_file_with_root(home / "proj" / ".clinerules" / "mine.md")
        self.assertEqual(info["content"], "my rule")

    def test_global_rules_dir_junctioned_outside_home_is_refused(self):
        cline = self.home / "Documents" / "Cline"
        cline.parent.mkdir(parents=True)
        self._junction(cline, self.other)
        info = self.extractor._extract_single_rule_file_with_root(cline / "Rules" / "secret.md", self.home)
        self.assertIsNone(info)

    def test_clinerules_dir_junctioned_outside_project_is_refused(self):
        proj = self.home / "proj"
        proj.mkdir()
        self._junction(proj / ".clinerules", self.other / "Rules")
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(proj / ".clinerules" / "secret.md"))

    def test_project_dir_junctioned_to_another_project_is_refused(self):
        (self.other / "theirs" / ".clinerules").mkdir(parents=True)
        (self.other / "theirs" / ".clinerules" / "secret.md").write_text("OTHER-USER-SECRET", encoding="utf-8")
        self._junction(self.home / "proj", self.other / "theirs")
        rule = self.home / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))

if __name__ == "__main__":
    unittest.main()
