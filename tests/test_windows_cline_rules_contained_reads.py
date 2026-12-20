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
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from coding_discovery_tools.windows.cline.cline_rules_extractor import (  # noqa: E402
    WindowsClineRulesExtractor,
    _redirect_is_trusted,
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



@unittest.skipUnless(os.name == "posix", "needs POSIX symlinks")
class TestWindowsClineRelocatedProfiles(unittest.TestCase):
    """A profile behind a link is scanned at its real location, so reads stay strictly as written."""

    MODULE = "coding_discovery_tools.windows.cline.cline_rules_extractor"

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="cline-reloc-")).resolve()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.extractor = WindowsClineRulesExtractor()
        trust = mock.patch(f"{self.MODULE}._redirect_is_trusted", return_value=True)
        trust.start()
        self.addCleanup(trust.stop)

    def _rule(self, project: Path, text: str = "my rule") -> None:
        (project / ".clinerules").mkdir(parents=True, exist_ok=True)
        (project / ".clinerules" / "mine.md").write_text(text, encoding="utf-8")

    def _scan(self, home: Path, others=(), found=None):
        found = {} if found is None else found
        with mock.patch.object(Path, "home", return_value=home), \
                mock.patch(f"{self.MODULE}.windows_user_homes", return_value={n: h for n, h in others}):
            self.extractor._extract_relocated_profiles(found)
        return found

    def test_profile_behind_a_link_is_read_at_its_real_location(self):
        real = self.base / "other" / "Users" / "me"
        self._rule(real / "proj")
        (self.base / "main").mkdir()
        os.symlink(self.base / "other" / "Users", self.base / "main" / "Users")
        found = self._scan(self.base / "main" / "Users" / "me")
        self.assertEqual(list(found), [str(real / "proj")])
        self.assertEqual(found[str(real / "proj")][0]["content"], "my rule")

    def test_another_users_relocated_profile_is_read(self):
        real = self.base / "other" / "Users" / "alice"
        self._rule(real / "proj")
        os.symlink(self.base / "other" / "Users", self.base / "Users")
        plain = self.base / "plain"
        plain.mkdir()
        found = self._scan(plain, [("alice", self.base / "Users" / "alice")])
        self.assertEqual(list(found), [str(real / "proj")])

    def test_profile_listed_on_another_drive_without_a_link_is_scanned(self):
        other_drive = self.base / "d-drive" / "alice"
        self._rule(other_drive / "proj")
        plain = self.base / "plain"
        plain.mkdir()
        with mock.patch(f"{self.MODULE}._drive", side_effect=lambda p: "d:" if "d-drive" in p else "c:"):
            found = self._scan(plain, [("alice", other_drive)])
        self.assertEqual(list(found), [str(other_drive / "proj")])

    def test_profile_without_a_link_is_not_scanned_again(self):
        self._rule(self.base / "home" / "proj")
        self.assertEqual(self._scan(self.base / "home", [("me", self.base / "home")]), {})

    def test_two_names_for_one_relocated_profile_scan_it_once(self):
        real = self.base / "other" / "Users" / "me"
        self._rule(real / "proj")
        os.symlink(self.base / "other" / "Users", self.base / "Users")
        found = self._scan(self.base / "Users" / "me", [("me", self.base / "Users" / "me")])
        self.assertEqual(len(found[str(real / "proj")]), 1)

    def test_a_network_profile_is_not_scanned(self):
        with mock.patch("os.path.realpath", side_effect=lambda p: "\\\\server\\share\\me"), \
                mock.patch.object(self.extractor, "_extract_project_level_rules") as scan:
            self._scan(self.base / "home", [("me", Path("//server/share/me"))])
        scan.assert_not_called()

    def test_one_failing_profile_does_not_stop_the_next(self):
        a, b = self.base / "a" / "Users" / "x", self.base / "b" / "Users" / "y"
        self._rule(b / "proj")
        os.symlink(self.base / "a" / "Users", self.base / "UsersA")
        os.symlink(self.base / "b" / "Users", self.base / "UsersB")
        (a).mkdir(parents=True)
        real_scan = self.extractor._extract_project_level_rules

        def scan(root, found):
            if Path(root) == a:
                raise OSError("denied")
            real_scan(root, found)
        with mock.patch.object(self.extractor, "_extract_project_level_rules", side_effect=scan):
            found = self._scan(self.base / "plain", [("x", self.base / "UsersA" / "x"), ("y", self.base / "UsersB" / "y")])
        self.assertEqual(list(found), [str(b / "proj")])

    def test_project_the_drive_scan_already_found_is_not_added_again(self):
        real = self.base / "other" / "Users" / "me"
        self._rule(real / "proj")
        os.symlink(self.base / "other" / "Users", self.base / "Users")
        found = {str(real / "proj"): ["from-drive-scan"]}
        self._scan(self.base / "Users" / "me", found=found)
        self.assertEqual(found, {str(real / "proj"): ["from-drive-scan"]})

    def test_a_profile_that_cannot_be_resolved_does_not_stop_the_others(self):
        real = self.base / "other" / "Users" / "me"
        self._rule(real / "proj")
        os.symlink(self.base / "other" / "Users", self.base / "Users")
        plain = self.base / "plain"
        plain.mkdir()
        bad = ("bad", "bad\0path")
        found = self._scan(plain, [bad, ("me", self.base / "Users" / "me")])
        self.assertEqual(list(found), [str(real / "proj")])

    def test_extract_all_adds_relocated_profiles_to_the_drive_scan(self):
        with mock.patch.object(self.extractor, "_extract_global_rules"), \
                mock.patch.object(self.extractor, "_extract_project_level_rules"), \
                mock.patch.object(self.extractor, "_extract_relocated_profiles",
                                  side_effect=lambda found: found.update({"P": [{"file_path": "x"}]})):
            projects = self.extractor.extract_all_cline_rules()
        self.assertEqual([p["project_root"] for p in projects], ["P"])

    def test_a_failing_relocated_scan_keeps_the_drive_scan_results(self):
        with mock.patch.object(self.extractor, "_extract_global_rules"), \
                mock.patch.object(self.extractor, "_extract_project_level_rules",
                                  side_effect=lambda root, found: found.update({"P": [{"file_path": "x"}]})), \
                mock.patch.object(self.extractor, "_extract_relocated_profiles", side_effect=ValueError("boom")):
            projects = self.extractor.extract_all_cline_rules()
        self.assertEqual([p["project_root"] for p in projects], ["P"])

    def test_a_redirect_below_the_top_level_is_not_followed(self):
        real = self.base / "other" / "Users" / "me"
        self._rule(real / "proj")
        os.symlink(self.base / "other" / "Users", self.base / "Users")
        with mock.patch(f"{self.MODULE}._redirect_is_trusted", return_value=False):
            self.assertEqual(self._scan(self.base / "Users" / "me"), {})

    def test_only_a_top_level_parent_counts_as_trusted(self):
        root = Path(self.base.anchor)
        self.assertTrue(_redirect_is_trusted(root / "Users" / "me"))
        self.assertFalse(_redirect_is_trusted(root / "work" / "Users" / "me"))
        self.assertFalse(_redirect_is_trusted(root / "me"))

    def test_rule_dir_linked_outside_the_project_in_a_relocated_profile_is_refused(self):
        real = self.base / "other" / "Users" / "me"
        (self.base / "secret").mkdir()
        (self.base / "secret" / "mine.md").write_text("OTHER-USER-SECRET", encoding="utf-8")
        (real / "proj").mkdir(parents=True)
        os.symlink(self.base / "secret", real / "proj" / ".clinerules")
        os.symlink(self.base / "other" / "Users", self.base / "Users")
        self.assertEqual(self._scan(self.base / "Users" / "me"), {})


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

    def test_profile_behind_a_junction_is_read_at_its_real_location(self):
        other = self.other.resolve()
        (other / "Users" / "me" / "proj" / ".clinerules").mkdir(parents=True)
        (other / "Users" / "me" / "proj" / ".clinerules" / "mine.md").write_text("my rule", encoding="utf-8")
        self._junction(self.home / "Users", other / "Users")
        found = {}
        module = "coding_discovery_tools.windows.cline.cline_rules_extractor"
        with mock.patch.object(Path, "home", return_value=self.home / "Users" / "me"), \
                mock.patch(f"{module}._redirect_is_trusted", return_value=True), \
                mock.patch(f"{module}.windows_user_homes", return_value={}):
            self.extractor._extract_relocated_profiles(found)
        self.assertEqual([r[0]["content"] for k, r in found.items() if os.path.normcase(k) == os.path.normcase(str(other / "Users" / "me" / "proj"))], ["my rule"])


if __name__ == "__main__":
    unittest.main()
