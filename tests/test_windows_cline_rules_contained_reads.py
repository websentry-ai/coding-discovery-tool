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
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from coding_discovery_tools.windows.cline import cline_rules_extractor  # noqa: E402
from coding_discovery_tools.windows_extraction_helpers import registry_profile_paths  # noqa: E402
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

    def _profile(self, path: Path) -> None:
        patcher = mock.patch.object(Path, "home", return_value=path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _rule(self, project: Path, name: str = "mine.md", text: str = "my rule") -> Path:
        (project / ".clinerules").mkdir(parents=True, exist_ok=True)
        (project / ".clinerules" / name).write_text(text, encoding="utf-8")
        return project / ".clinerules" / name

    def test_project_rule_in_plain_project_is_read(self):
        self._profile(self.home)
        info = self.extractor._extract_single_rule_file_with_root(self._rule(self.home / "proj"))
        self.assertEqual(info["content"], "my rule")

    def test_project_under_a_relocated_profile_is_read(self):
        # Like C:\Users redirected to D:\Users: the profile root is reached through a link.
        self._rule(self.other / "Users" / "me" / "proj")
        os.symlink(self.other / "Users", self.home / "Users")
        self._profile(self.home / "Users" / "me")
        info = self.extractor._extract_single_rule_file_with_root(self.home / "Users" / "me" / "proj" / ".clinerules" / "mine.md")
        self.assertEqual(info["content"], "my rule")

    def test_project_dir_redirected_below_a_relocated_profile_is_refused(self):
        (self.other / "Users" / "me").mkdir(parents=True)
        self._rule(self.other / "theirs", "secret.md", "OTHER-USER-SECRET")
        os.symlink(self.other / "theirs", self.other / "Users" / "me" / "proj")
        os.symlink(self.other / "Users", self.home / "Users")
        self._profile(self.home / "Users" / "me")
        rule = self.home / "Users" / "me" / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))

    def _reset_profile_cache(self) -> None:
        cline_rules_extractor._registry_cache = None
        self.addCleanup(setattr, cline_rules_extractor, "_registry_cache", None)

    def _listed(self, *paths: Path) -> None:
        patcher = mock.patch.object(cline_rules_extractor, "_trusted_profiles", return_value=list(paths))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_another_users_project_under_a_relocated_users_dir_is_read_when_listed(self):
        self._rule(self.other / "Users" / "alice" / "proj")
        os.symlink(self.other / "Users", self.home / "Users")
        self._listed(self.home / "Users" / "alice")
        rule = self.home / "Users" / "alice" / "proj" / ".clinerules" / "mine.md"
        self.assertEqual(self.extractor._extract_single_rule_file_with_root(rule)["content"], "my rule")

    def test_an_incomplete_profile_read_is_not_cached(self):
        self._reset_profile_cache()
        alice = self.home / "alice"
        with mock.patch.object(cline_rules_extractor, "registry_profile_paths", return_value=([], False)):
            self.assertEqual(cline_rules_extractor._registry_profiles(), ())
        with mock.patch.object(cline_rules_extractor, "registry_profile_paths", return_value=([alice], True)):
            self.assertEqual(cline_rules_extractor._registry_profiles(), (alice,))

    def test_a_profile_missing_from_the_list_is_not_trusted(self):
        self._rule(self.other / "Users" / "mallory" / "proj", "secret.md", "OTHER-USER-SECRET")
        os.symlink(self.other / "Users", self.home / "Users")
        self._listed(self.home / "Users" / "alice")
        rule = self.home / "Users" / "mallory" / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))

    def test_trusted_profiles_are_home_plus_local_registry_profiles(self):
        self._profile(self.home)
        alice = self.home / "Users" / "alice"
        unc = Path("\\\\fileserver\\profiles\\bob")
        self._reset_profile_cache()
        with mock.patch.object(cline_rules_extractor, "registry_profile_paths", return_value=([alice, unc], True)):
            self.assertEqual(cline_rules_extractor._trusted_profiles(), [self.home, alice])

    def test_profile_dir_linked_to_another_profile_is_refused(self):
        self._rule(self.home / "Users" / "alice" / "proj", "secret.md", "OTHER-USER-SECRET")
        os.symlink(self.home / "Users" / "alice", self.home / "Users" / "bob")
        self._listed(self.home / "Users" / "bob")
        rule = self.home / "Users" / "bob" / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))

    def test_a_users_dir_that_is_not_the_running_users_home_is_not_trusted(self):
        self._rule(self.other / "Users" / "alice" / "proj", "secret.md", "OTHER-USER-SECRET")
        os.symlink(self.other / "Users", self.home / "Users")
        self._profile(Path(tempfile.gettempdir()) / "unrelated-home")
        rule = self.home / "Users" / "alice" / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))

    def test_project_parent_redirected_below_the_profile_is_refused(self):
        self._rule(self.other / "shared" / "proj", "secret.md", "OTHER-USER-SECRET")
        os.symlink(self.other / "shared", self.home / "shared")
        self._profile(self.home)
        rule = self.home / "shared" / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))

    def test_link_above_a_project_outside_the_profile_is_refused(self):
        self._rule(self.other / "work" / "proj", "secret.md", "OTHER-USER-SECRET")
        outside = Path(tempfile.mkdtemp(prefix="cline-outside-")).resolve()
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        os.symlink(self.other / "work", outside / "work")
        self._profile(self.home)
        rule = outside / "work" / "proj" / ".clinerules" / "secret.md"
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

    def _profile(self, path: Path) -> None:
        patcher = mock.patch.object(Path, "home", return_value=path)
        patcher.start()
        self.addCleanup(patcher.stop)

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

    def test_project_under_a_junctioned_profile_is_read(self):
        other = self.other.resolve()
        (other / "Users" / "me" / "proj" / ".clinerules").mkdir(parents=True)
        (other / "Users" / "me" / "proj" / ".clinerules" / "mine.md").write_text("my rule", encoding="utf-8")
        self._junction(self.home / "Users", other / "Users")
        self._profile(self.home / "Users" / "me")
        rule = self.home / "Users" / "me" / "proj" / ".clinerules" / "mine.md"
        self.assertEqual(self.extractor._extract_single_rule_file_with_root(rule)["content"], "my rule")

    def test_registry_profile_list_is_read(self):
        cline_rules_extractor._registry_cache = None
        self.addCleanup(setattr, cline_rules_extractor, "_registry_cache", None)
        recorded, _ = registry_profile_paths()
        if not recorded:
            self.skipTest("no user profiles recorded on this host")
        local = [p for p in recorded if not str(p).startswith("\\\\")]
        self.assertTrue(set(local) <= set(cline_rules_extractor._trusted_profiles()))

    def test_project_parent_junctioned_below_the_profile_is_refused(self):
        other = self.other.resolve()
        (other / "shared" / "proj" / ".clinerules").mkdir(parents=True)
        (other / "shared" / "proj" / ".clinerules" / "secret.md").write_text("OTHER-USER-SECRET", encoding="utf-8")
        self._junction(self.home / "shared", other / "shared")
        self._profile(self.home)
        rule = self.home / "shared" / "proj" / ".clinerules" / "secret.md"
        self.assertIsNone(self.extractor._extract_single_rule_file_with_root(rule))


if __name__ == "__main__":
    unittest.main()
