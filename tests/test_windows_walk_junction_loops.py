"""Windows walks must not follow a profile's looping junctions.

A Windows profile carries legacy junctions that point back up the tree
(``AppData\\Local\\Application Data`` -> ``AppData\\Local``, ``Local Settings`` ->
``AppData\\Local``). ``DirEntry.is_symlink()`` is False for a junction, so a
walk that only checks ``is_symlink()`` (or nothing) re-walks the same folders
over and over down to the depth limit.

The junction is simulated on any OS: a real symlink is listed through a fake
``os.scandir`` whose entries report ``is_symlink() == False`` and carry the
junction reparse tag in their lstat, exactly as Windows presents one.
"""

import os
import shutil
import stat
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from scripts.coding_discovery_tools import constants
from scripts.coding_discovery_tools import project_dir_index as pdi
from scripts.coding_discovery_tools.constants import is_link_entry, is_tree_link, scan_dir_entries
from scripts.coding_discovery_tools.mcp_extraction_helpers import walk_for_claude_project_mcp_configs
from scripts.coding_discovery_tools.windows.claude_code.skills_extractor import WindowsClaudeSkillsExtractor
from scripts.coding_discovery_tools.windows.cursor.settings_extractor import WindowsCursorSettingsExtractor
from scripts.coding_discovery_tools.windows.openclaw.detect_openclaw import WindowsOpenClawDetector
from scripts.coding_discovery_tools.windows_extraction_helpers import walk_for_tool_directories

_TAG_MOUNT_POINT = 0xA0000003
_TAG_CLOUD = 0x9000001A
_real_scandir = os.scandir


class _Lstat:
    def __init__(self, tag):
        self.st_mode = stat.S_IFDIR | 0o755
        self.st_reparse_tag = tag


class _JunctionEntry:
    """A ``DirEntry`` as Windows 3.11 reports a junction: a directory, not a symlink."""

    def __init__(self, entry, tag=_TAG_MOUNT_POINT):
        self._entry = entry
        self._tag = tag
        self.name = entry.name
        self.path = entry.path

    def is_symlink(self):
        return False

    def is_dir(self, follow_symlinks=True):
        return self._entry.is_dir()

    def is_file(self, follow_symlinks=True):
        return False

    def stat(self, follow_symlinks=True):
        return self._entry.stat() if follow_symlinks else _Lstat(self._tag)


class _Scan:
    """Context-managed iterator like ``os.scandir``; records every listing."""

    def __init__(self, directory, listings):
        listings[os.path.realpath(str(directory))] += 1
        self._it = _real_scandir(directory)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._it.close()

    def __iter__(self):
        for entry in self._it:
            yield _JunctionEntry(entry) if entry.is_symlink() else entry


class _WindowsJunctions:
    """Patch in Windows junction semantics and count directory listings."""

    def __enter__(self):
        self.listings = Counter()
        self._patches = [
            patch.object(constants, "_IS_WINDOWS", True),
            patch("os.scandir", lambda d: _Scan(d, self.listings)),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


class _ProfileTree(unittest.TestCase):
    """A profile with the two looping junctions plus one real project."""

    def setUp(self):
        pdi.clear_cache()
        self.tmp = Path(tempfile.mkdtemp(prefix="junction-loop-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / "drive"
        profile = self.root / "Users" / "alice"
        local = profile / "AppData" / "Local"
        (local / "Vendor" / "App" / "data").mkdir(parents=True)
        os.symlink(str(local), str(local / "Application Data"))
        os.symlink(str(local), str(profile / "Local Settings"))

        self.project = profile / "repos" / "app"
        skill = self.project / ".claude" / "skills" / "demo"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo\n---\nDemo skill\n")
        (self.project / ".mcp.json").write_text('{"mcpServers": {"x": {"command": "x"}}}')
        (self.project / ".cursor").mkdir()
        (self.project / ".cursor" / "permissions.json").write_text("{}")

    def assert_each_dir_listed_once(self, listings):
        self.assertTrue(listings, "the walk listed nothing")
        repeated = {d: n for d, n in listings.items() if n > 1}
        self.assertEqual(repeated, {}, "directories listed more than once")


class TestWalkersSkipJunctions(_ProfileTree):
    def test_scan_dir_entries_walker_lists_each_dir_once(self):
        extractor = WindowsClaudeSkillsExtractor()
        projects = {}
        with _WindowsJunctions() as fs, \
                patch.object(WindowsClaudeSkillsExtractor, "_get_users_directory",
                             return_value=self.tmp / "no-users"):
            extractor._walk_for_skills(self.root, self.root, projects)
        self.assert_each_dir_listed_once(fs.listings)
        names = [s.get("skill_name") for skills in projects.values() for s in skills]
        self.assertIn("demo", names)

    def test_shared_index_walk_lists_each_dir_once(self):
        found = []
        with _WindowsJunctions() as fs:
            walk_for_tool_directories(self.root, self.root, ".claude",
                                      lambda d, _acc: found.append(d), {})
        self.assert_each_dir_listed_once(fs.listings)
        self.assertEqual(found, [self.project / ".claude"])

    def test_direct_walk_lists_each_dir_once(self):
        found = []
        with _WindowsJunctions() as fs:
            # A non-hidden marker takes the direct-walk route, not the index.
            walk_for_tool_directories(self.root, self.root, "repos",
                                      lambda d, _acc: found.append(d), {})
        self.assert_each_dir_listed_once(fs.listings)
        self.assertEqual(found, [self.root / "Users" / "alice" / "repos"])

    def test_claude_project_mcp_walk_lists_each_dir_once(self):
        projects = []
        with _WindowsJunctions() as fs:
            walk_for_claude_project_mcp_configs(self.root, self.root, projects, lambda _p: False)
        self.assert_each_dir_listed_once(fs.listings)
        self.assertEqual(len(projects), 1)

    def test_cursor_permissions_walk_lists_each_dir_once(self):
        found = []
        with _WindowsJunctions() as fs:
            WindowsCursorSettingsExtractor()._walk_for_permissions(
                self.root, self.tmp / "no-global", set(), found)
        self.assert_each_dir_listed_once(fs.listings)
        self.assertEqual(found, [self.project / ".cursor" / "permissions.json"])


    def test_openclaw_search_lists_each_dir_once(self):
        local = self.root / "Users" / "alice" / "AppData" / "Local"
        exe = local / "Vendor" / "App" / "data" / "OpenClaw.exe"
        exe.write_text("")
        env = {"LOCALAPPDATA": str(local), "APPDATA": ""}
        with _WindowsJunctions() as fs, patch.dict(os.environ, env):
            found = WindowsOpenClawDetector()._search_for_executable()
        self.assertEqual(found, exe)
        self.assert_each_dir_listed_once(fs.listings)

    def test_linked_tool_folder_is_still_matched(self):
        shared = self.tmp / "shared-cursor"
        shared.mkdir()
        (shared / "permissions.json").write_text("{}")
        other = self.root / "Users" / "alice" / "repos" / "other"
        other.mkdir()
        os.symlink(str(shared), str(other / ".cursor"))
        found = []
        with _WindowsJunctions():
            WindowsCursorSettingsExtractor()._walk_for_permissions(
                self.root, self.tmp / "no-global", set(), found)
        self.assertIn(other / ".cursor" / "permissions.json", found)


class TestScanDirEntries(_ProfileTree):
    def test_root_that_is_a_link_is_still_listed(self):
        local = self.root / "Users" / "alice" / "AppData" / "Local"
        with _WindowsJunctions():
            names = {e.name for e in scan_dir_entries(local / "Application Data")}
        self.assertIn("Vendor", names)
        self.assertIn("Application Data", names)

    def test_link_reached_from_the_listing_above_is_not_listed(self):
        local = self.root / "Users" / "alice" / "AppData" / "Local"
        inner = {}
        with _WindowsJunctions():
            for entry in scan_dir_entries(local):
                inner[entry.name] = [e.name for e in scan_dir_entries(entry.path)]
            # The parent listing is over, so the same link is a root again.
            again = [e.name for e in scan_dir_entries(local / "Application Data")]
        self.assertEqual(inner["Application Data"], [])
        self.assertEqual(inner["Vendor"], ["App"])
        self.assertIn("Vendor", again)

    def test_volume_mount_is_walked(self):
        local = self.root / "Users" / "alice" / "AppData" / "Local"
        volume = "\\\\?\\Volume{0f1e2d3c-0000-0000-0000-000000000000}\\"
        inner = {}
        with _WindowsJunctions(), patch("os.readlink", lambda p: volume):
            for entry in scan_dir_entries(local):
                inner[entry.name] = [e.name for e in scan_dir_entries(entry.path)]
        self.assertIn("Vendor", inner["Application Data"])

    def test_index_and_mcp_walks_go_into_a_mounted_volume(self):
        volume = self.tmp / "devdrive"
        (volume / "app" / ".claude").mkdir(parents=True)
        (volume / "app" / ".mcp.json").write_text('{"mcpServers": {"x": {"command": "x"}}}')
        mount = self.root / "Users" / "alice" / "dev"
        os.symlink(str(volume), str(mount))
        real_readlink = os.readlink

        def readlink(path):
            return "\\\\?\\Volume{0f1e2d3c}\\" if Path(path) == mount else real_readlink(path)

        found, projects = [], []
        with _WindowsJunctions(), patch("os.readlink", readlink):
            walk_for_tool_directories(self.root, self.root, ".claude",
                                      lambda d, _acc: found.append(d), {})
            walk_for_claude_project_mcp_configs(self.root, self.root, projects, lambda _p: False)
        self.assertIn(mount / "app" / ".claude", found)
        self.assertEqual(len(projects), 2)

    def test_symlinked_file_is_kept(self):
        target = self.tmp / "target.md"
        target.write_text("x")
        os.symlink(str(target), str(self.project / "linked.md"))
        with patch.object(constants, "_IS_WINDOWS", True):
            names = {e.name for e in scan_dir_entries(self.project)}
        self.assertIn("linked.md", names)

    def test_posix_listing_is_unchanged(self):
        with patch.object(constants, "_IS_WINDOWS", False):
            names = {e.name for e in scan_dir_entries(self.root / "Users" / "alice")}
        self.assertIn("Local Settings", names)


class _FakeEntry:
    def __init__(self, tag, symlink=False):
        self._tag = tag
        self._symlink = symlink
        self.stat_calls = 0
        self.path = "link"

    def is_symlink(self):
        return self._symlink

    def stat(self, follow_symlinks=True):
        self.stat_calls += 1
        return _Lstat(self._tag)


class TestIsTreeLink(unittest.TestCase):
    def test_junction_into_the_tree_is_a_tree_link(self):
        with patch.object(constants, "_IS_WINDOWS", True), \
                patch("os.readlink", lambda p: "C:\\Users\\alice\\AppData\\Local"):
            self.assertTrue(is_tree_link(_FakeEntry(_TAG_MOUNT_POINT)))

    def test_volume_mount_point_is_not(self):
        for target in ("\\\\?\\Volume{abc}\\", "\\??\\Volume{abc}\\"):
            with patch.object(constants, "_IS_WINDOWS", True), patch("os.readlink", lambda p: target):
                self.assertFalse(is_tree_link(_FakeEntry(_TAG_MOUNT_POINT)), target)

    def test_junction_to_another_drive_is_not(self):
        entry = _FakeEntry(_TAG_MOUNT_POINT)
        entry.path = "C:\\Users\\alice\\source"
        for target, crosses in (("\\\\?\\D:\\source", True), ("D:\\source", True),
                                ("\\\\?\\c:\\src", False), ("..\\src", False)):
            with patch.object(constants, "_IS_WINDOWS", True), patch("os.readlink", lambda p: target):
                self.assertEqual(is_tree_link(entry), not crosses, target)

    def test_unreadable_target_is_a_tree_link(self):
        def denied(_p):
            raise PermissionError("denied")
        with patch.object(constants, "_IS_WINDOWS", True), patch("os.readlink", denied):
            self.assertTrue(is_tree_link(_FakeEntry(_TAG_MOUNT_POINT)))

    def test_plain_dir_and_posix_symlink(self):
        with patch.object(constants, "_IS_WINDOWS", True):
            self.assertFalse(is_tree_link(_FakeEntry(0)))
        with patch.object(constants, "_IS_WINDOWS", False):
            self.assertTrue(is_tree_link(_FakeEntry(0, symlink=True)))


class TestIsLinkEntry(unittest.TestCase):
    def test_junction_is_a_link_on_windows(self):
        with patch.object(constants, "_IS_WINDOWS", True):
            self.assertTrue(is_link_entry(_FakeEntry(_TAG_MOUNT_POINT)))

    def test_cloud_placeholder_is_not_a_link(self):
        with patch.object(constants, "_IS_WINDOWS", True):
            self.assertFalse(is_link_entry(_FakeEntry(_TAG_CLOUD)))
            self.assertFalse(is_link_entry(_FakeEntry(0)))

    def test_symlink_is_a_link_everywhere(self):
        with patch.object(constants, "_IS_WINDOWS", False):
            self.assertTrue(is_link_entry(_FakeEntry(0, symlink=True)))

    def test_posix_never_stats(self):
        entry = _FakeEntry(_TAG_MOUNT_POINT)
        with patch.object(constants, "_IS_WINDOWS", False):
            self.assertFalse(is_link_entry(entry))
        self.assertEqual(entry.stat_calls, 0)

    def test_unreadable_entry_counts_as_a_link(self):
        class _Broken(_FakeEntry):
            def stat(self, follow_symlinks=True):
                raise PermissionError("denied")

        with patch.object(constants, "_IS_WINDOWS", True):
            self.assertTrue(is_link_entry(_Broken(0)))


if __name__ == "__main__":
    unittest.main()
