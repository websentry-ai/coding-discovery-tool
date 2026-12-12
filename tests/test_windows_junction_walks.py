"""Windows walks must not re-walk folders through a junction Windows made for
compatibility or one that loops, and must still walk every other junction.

These build real NTFS junctions with ``mklink /J`` (no admin needed), so the
Windows cases only run on Windows.
"""

import os
import shutil
import string
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.coding_discovery_tools.constants import is_link_back_into_drive, scan_dir_entries
from scripts.coding_discovery_tools.mcp_extraction_helpers import walk_for_claude_project_mcp_configs
from scripts.coding_discovery_tools.project_dir_index import _INDEX_CACHE, get_subtree_index

IS_WINDOWS = os.name == "nt"
windows_only = unittest.skipUnless(IS_WINDOWS, "NTFS junctions exist only on Windows")


def _junction(link: Path, target: str) -> None:
    subprocess.run(["cmd", "/c", "mklink", "/J", str(link), target],
                   check=True, capture_output=True)


def _mark_compatibility(link: Path) -> None:
    """Hidden + system on the link itself, as Windows sets on its own junctions."""
    subprocess.run(["attrib", "+h", "+s", "/L", str(link)], check=True, capture_output=True)


def _volume_of(drive: str) -> str:
    out = subprocess.run(["mountvol", drive, "/L"], capture_output=True, text=True)
    return out.stdout.strip()


def _other_volume():
    """``(drive, volume)`` of a fixed volume other than the temp dir's, or
    ``("", "")`` when there is none."""
    own = os.path.splitdrive(tempfile.gettempdir())[0].upper()
    for letter in string.ascii_uppercase[2:]:
        drive = f"{letter}:\\"
        if drive[:2] != own and os.path.isdir(drive):
            vol = _volume_of(drive)
            if vol.startswith("\\\\?\\Volume{"):
                return drive, vol
    return "", ""


class _Tree(unittest.TestCase):
    """``root/home`` with a project and a junction looping back to ``home``."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(self._cleanup)
        self.home = self.root / "home"
        self.project = self.home / "code" / "app"
        (self.project / ".claude").mkdir(parents=True)
        (self.project / ".cursor").mkdir()
        (self.project / ".cursor" / "permissions.json").write_text("{}")
        (self.project / ".cursor" / "cli.json").write_text("{}")
        (self.project / ".mcp.json").write_text('{"mcpServers": {"fs": {"command": "npx"}}}')
        (self.project / "AGENTS.md").write_text("# agents")
        self.links = []
        if IS_WINDOWS:
            self.loop = self.home / "loop"
            self._link(self.loop, str(self.home))
            self.compat = self.home / "Local Settings"
            self._link(self.compat, str(self.home / "code"))
            _mark_compatibility(self.compat)

    def _link(self, link: Path, target: str) -> None:
        _junction(link, target)
        self.links.append(link)

    def _cleanup(self):
        # Remove junctions first so rmtree never follows one out of the tree.
        for link in self.links:
            if os.path.lexists(link):
                os.rmdir(link)
        shutil.rmtree(self.root, ignore_errors=True)


class TestIsLinkBackIntoDrive(_Tree):
    def test_plain_folder_is_walked(self):
        self.assertFalse(is_link_back_into_drive(self.project))
        with os.scandir(self.project.parent) as it:
            self.assertFalse(is_link_back_into_drive(next(it)))

    def test_symlink_is_not_walked(self):
        try:
            os.symlink(str(self.project), str(self.root / "sym"), target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation is not permitted here")
        self.assertTrue(is_link_back_into_drive(self.root / "sym"))

    @windows_only
    def test_junction_back_into_the_drive_is_not_walked(self):
        self.assertTrue(is_link_back_into_drive(self.loop))
        with os.scandir(self.home) as it:
            entry = next(e for e in it if e.name == self.loop.name)
        self.assertTrue(is_link_back_into_drive(entry))

    @windows_only
    def test_compatibility_junction_is_not_walked(self):
        self.assertTrue(is_link_back_into_drive(self.compat))

    @windows_only
    def test_junction_to_a_folder_elsewhere_on_the_drive_is_walked(self):
        elsewhere = self.root / "dev" / "source"
        elsewhere.mkdir(parents=True)
        self._link(self.home / "source", str(elsewhere))
        self.assertFalse(is_link_back_into_drive(self.home / "source"))

    @windows_only
    def test_junction_to_a_folder_further_up_is_not_walked(self):
        self._link(self.project / ".loop", str(self.home))
        self.assertTrue(is_link_back_into_drive(self.project / ".loop"))

    @windows_only
    def test_folder_holding_the_walked_volume_is_not_walked(self):
        vol = _volume_of(os.path.splitdrive(str(self.root))[0] + "\\")
        if not vol.startswith("\\\\?\\Volume{"):
            self.skipTest("mountvol could not name this volume")
        self._link(self.root / "self_volume", vol)
        self.assertTrue(is_link_back_into_drive(self.root / "self_volume"))

    @windows_only
    def test_folder_holding_another_volume_is_walked(self):
        _, vol = _other_volume()
        if not vol:
            self.skipTest("no second fixed volume here")
        self._link(self.root / "data_volume", vol)
        self.assertFalse(is_link_back_into_drive(self.root / "data_volume"))

    def _folder_on_other_volume(self) -> Path:
        drive, _ = _other_volume()
        if not drive:
            self.skipTest("no second fixed volume here")
        try:
            folder = Path(tempfile.mkdtemp(dir=drive))
        except OSError:
            self.skipTest(f"cannot write to {drive}")
        self.addCleanup(shutil.rmtree, folder, True)
        return folder

    @windows_only
    def test_junction_to_a_folder_on_another_drive_is_walked(self):
        folder = self._folder_on_other_volume()
        self._link(self.home / "source", str(folder))
        self.assertFalse(is_link_back_into_drive(self.home / "source"))

    @windows_only
    def test_junction_whose_identity_is_unknown_is_walked(self):
        # After access is denied, os.stat reports st_dev == st_ino == 0, so an
        # unreadable target would otherwise match any unreadable folder above.
        elsewhere = self.root / "dev"
        elsewhere.mkdir()
        self._link(self.home / "source", str(elsewhere))
        real_stat = os.stat
        unknown = {str(self.home / "source"), str(self.home)}

        def fake_stat(p, *a, **kw):
            st = real_stat(p, *a, **kw)
            if os.fspath(p) in unknown:
                return os.stat_result((st.st_mode, 0, 0) + tuple(st)[3:])
            return st

        with patch("scripts.coding_discovery_tools.constants.os.stat", fake_stat):
            self.assertFalse(is_link_back_into_drive(self.home / "source"))

    @windows_only
    def test_compatibility_junction_to_a_relocated_folder_is_not_walked(self):
        # Profiles moved to another drive: C:\Users -> D:\Users, while
        # C:\Documents and Settings still points at C:\Users.
        users = self.root / "Users"
        self._link(users, str(self._folder_on_other_volume()))
        self._link(self.root / "Documents and Settings", str(users))
        _mark_compatibility(self.root / "Documents and Settings")
        self.assertTrue(is_link_back_into_drive(self.root / "Documents and Settings"))

    @windows_only
    def test_compatibility_junction_with_unreadable_target_is_not_walked(self):
        real_stat = os.stat

        def fake_stat(p, *a, **kw):
            st = real_stat(p, *a, **kw)
            if os.fspath(p) == str(self.compat):
                return os.stat_result((st.st_mode, 0, 0) + tuple(st)[3:])
            return st

        with patch("scripts.coding_discovery_tools.constants.os.stat", fake_stat):
            self.assertTrue(is_link_back_into_drive(self.compat))

    @windows_only
    def test_relative_path_to_a_junction_elsewhere_is_walked(self):
        elsewhere = self.root / "dev"
        elsewhere.mkdir()
        self._link(self.home / "source", str(elsewhere))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.assertFalse(is_link_back_into_drive(Path("home") / "source"))

    @windows_only
    def test_compatibility_junction_through_a_relocated_parent_is_not_walked(self):
        # AppData moved to another drive: Local Settings still names a C: path.
        moved = self._folder_on_other_volume()
        (moved / "Local").mkdir()
        self._link(self.home / "AppData", str(moved))
        self._link(self.home / "Old Settings", str(self.home / "AppData" / "Local"))
        _mark_compatibility(self.home / "Old Settings")
        self.assertTrue(is_link_back_into_drive(self.home / "Old Settings"))

    @windows_only
    def test_compatibility_junction_on_a_profile_reached_through_a_junction_is_not_walked(self):
        # ProfilesDirectory on D: with C:\Users -> D:\Users: Windows writes the
        # compatibility junction with a D: path, the walk reaches it through C:.
        profile = self._folder_on_other_volume()
        (profile / "AppData" / "Local").mkdir(parents=True)
        compat = profile / "Local Settings"
        _junction(compat, str(profile / "AppData" / "Local"))
        self.addCleanup(os.rmdir, compat)
        _mark_compatibility(compat)
        self._link(self.root / "Users", str(profile))
        self.assertTrue(is_link_back_into_drive(self.root / "Users" / "Local Settings"))

    @windows_only
    def test_hidden_mount_of_another_volume_is_walked(self):
        _, vol = _other_volume()
        if not vol:
            self.skipTest("no second fixed volume here")
        self._link(self.root / "hidden_volume", vol)
        _mark_compatibility(self.root / "hidden_volume")
        self.assertFalse(is_link_back_into_drive(self.root / "hidden_volume"))

    @windows_only
    def test_loop_above_a_relocated_folder_is_not_walked(self):
        # C:\Users -> D:\x\inner, and D:\x\inner\up -> D:\x: the folders above
        # the link on the walked path are all on C:, the real ones on D:.
        outer = self._folder_on_other_volume()
        inner = outer / "inner"
        inner.mkdir()
        up = inner / "up"
        _junction(up, str(outer))
        self.addCleanup(os.rmdir, up)
        self._link(self.root / "Users", str(inner))
        self.assertTrue(is_link_back_into_drive(self.root / "Users" / "up"))

    @windows_only
    def test_hidden_junction_to_another_drive_is_walked(self):
        folder = self._folder_on_other_volume()
        self._link(self.home / "Work", str(folder))
        _mark_compatibility(self.home / "Work")
        self.assertFalse(is_link_back_into_drive(self.home / "Work"))

    @windows_only
    def test_mounted_volume_mounting_itself_again_is_not_walked(self):
        folder = self._folder_on_other_volume()
        _, vol = _other_volume()
        self._link(self.root / "data_volume", vol)
        # Removed before cleanup walks the tree, so rmtree never follows it.
        loop = folder / "back"
        _junction(loop, vol)
        self.addCleanup(os.rmdir, loop)
        self.assertTrue(is_link_back_into_drive(self.root / "data_volume" / folder.name / "back"))


class TestSharedListing(_Tree):
    def test_plain_folders_are_listed(self):
        names = {e.name for e in scan_dir_entries(self.home)}
        self.assertIn("code", names)

    @windows_only
    def test_junction_back_into_the_drive_is_left_out(self):
        names = {e.name for e in scan_dir_entries(self.home)}
        self.assertNotIn(self.loop.name, names)
        self.assertNotIn(self.compat.name, names)

    @windows_only
    def test_dangling_junction_stays_listed_but_is_not_walked(self):
        gone = self.root / "gone"
        gone.mkdir()
        self._link(self.home / "offline", str(gone))
        gone.rmdir()
        self.assertIn("offline", {e.name for e in scan_dir_entries(self.home)})
        self.assertTrue(is_link_back_into_drive(self.home / "offline"))

    @windows_only
    def test_dangling_tool_folder_junction_is_still_indexed(self):
        gone = self.root / "gone"
        gone.mkdir()
        self._link(self.home / "code" / ".claude", str(gone))
        gone.rmdir()
        _INDEX_CACHE.clear()
        index = get_subtree_index(self.home, self.home, lambda p: False, "junction-test-dangling")
        self.assertIn(self.home / "code" / ".claude", index.get(".claude", []))

    @windows_only
    def test_dot_named_loop_is_left_out(self):
        self._link(self.project / ".loop", str(self.project))
        self.assertNotIn(".loop", {e.name for e in scan_dir_entries(self.project)})

    @windows_only
    def test_a_walk_rooted_at_a_junction_still_lists_it(self):
        self.assertIn("code", {e.name for e in scan_dir_entries(self.loop)})

    @windows_only
    def test_folder_holding_another_volume_is_listed(self):
        _, vol = _other_volume()
        if not vol:
            self.skipTest("no second fixed volume here")
        self._link(self.root / "data_volume", vol)
        self.assertIn("data_volume", {e.name for e in scan_dir_entries(self.root)})

    @windows_only
    def test_dot_named_junction_is_listed(self):
        dotfiles = self.root / "dotfiles" / "claude"
        dotfiles.mkdir(parents=True)
        self._link(self.project / ".claude-shared", str(dotfiles))
        self.assertIn(".claude-shared", {e.name for e in scan_dir_entries(self.project)})

    @windows_only
    def test_top_level_compatibility_junction_is_skipped_as_a_walk_start(self):
        from scripts.coding_discovery_tools.windows_extraction_helpers import should_skip_path
        drive = os.path.splitdrive(str(self.root))[0] + "\\"
        top = Path(drive) / f"junction_walk_test_{os.getpid()}"
        try:
            self._link(top, str(self.home))
        except subprocess.CalledProcessError:
            self.skipTest("cannot create a junction at the drive root here")
        self.assertFalse(should_skip_path(top, set()))
        _mark_compatibility(top)
        self.assertTrue(should_skip_path(top, set()))
        self.assertFalse(should_skip_path(Path(drive) / "Users", set()))
        self.assertFalse(should_skip_path(self.loop.parent / "code", set()))

    @windows_only
    def test_top_level_symlink_is_still_a_walk_start(self):
        from scripts.coding_discovery_tools.windows_extraction_helpers import should_skip_path
        drive = os.path.splitdrive(str(self.root))[0] + "\\"
        top = Path(drive) / f"symlink_walk_test_{os.getpid()}"
        try:
            os.symlink(str(self.home), str(top), target_is_directory=True)
        except OSError:
            self.skipTest("cannot create a directory symlink at the drive root here")
        self.addCleanup(os.rmdir, top)
        self.assertFalse(should_skip_path(top, set()))


@windows_only
class TestWalksDoNotLoop(_Tree):
    def test_shared_index_lists_each_project_once(self):
        _INDEX_CACHE.clear()
        index = get_subtree_index(self.home, self.home, lambda p: False, "junction-test")
        self.assertEqual(index.get(".claude"), [self.project / ".claude"])

    def test_shared_index_leaves_out_a_tool_folder_that_loops(self):
        self._link(self.home / "code" / ".cursor", str(self.home))
        _INDEX_CACHE.clear()
        index = get_subtree_index(self.home, self.home, lambda p: False, "junction-test-loop")
        self.assertEqual(index.get(".cursor"), [self.project / ".cursor"])

    def test_claude_project_mcp_walk_finds_each_config_once(self):
        projects = []
        walk_for_claude_project_mcp_configs(self.home, self.home, projects, lambda p: False)
        self.assertEqual(len(projects), 1, projects)

    def test_cursor_permissions_walk_finds_each_file_once(self):
        from scripts.coding_discovery_tools.windows.cursor.settings_extractor import (
            WindowsCursorSettingsExtractor,
        )
        found = []
        WindowsCursorSettingsExtractor()._walk_for_permissions(
            self.home, self.home / ".cursor", set(), found)
        self.assertEqual(found, [self.project / ".cursor" / "permissions.json"])

    def test_cursor_walks_skip_a_cursor_folder_that_loops(self):
        from scripts.coding_discovery_tools.windows.cursor.settings_extractor import (
            WindowsCursorSettingsExtractor,
        )
        from scripts.coding_discovery_tools.windows.cursor_cli.settings_extractor import (
            WindowsCursorCliSettingsExtractor,
        )
        nested = self.home / "nested"
        nested.mkdir()
        (nested / "permissions.json").write_text("{}")
        (nested / "cli.json").write_text("{}")
        self._link(nested / ".cursor", str(nested))
        found = []
        WindowsCursorSettingsExtractor()._walk_for_permissions(
            self.home, self.home / ".cursor", set(), found)
        self.assertEqual(found, [self.project / ".cursor" / "permissions.json"])
        ext = WindowsCursorCliSettingsExtractor()
        dirs = []
        with patch.object(ext, "_extract_settings_from_cursor_directory",
                          lambda d, out: dirs.append(d)):
            ext._walk_for_cursor_cli_settings(self.home, [], set(), set())
        self.assertEqual(dirs, [self.project / ".cursor"])

    def test_copilot_rules_walk_skips_a_github_folder_that_loops(self):
        from scripts.coding_discovery_tools.windows.copilot_cli.copilot_cli_rules_extractor import (
            WindowsCopilotCliRulesExtractor,
        )
        (self.home / "copilot-instructions.md").write_text("# not a project rule")
        self._link(self.project / ".github", str(self.home))
        ext = WindowsCopilotCliRulesExtractor()
        dirs = []
        with patch.object(ext, "_extract_github_dir_rules", lambda d, out: dirs.append(d)):
            ext._walk_for_project_rules(self.home, self.home, {})
        self.assertEqual(dirs, [])

    def test_cursor_cli_walk_finds_each_settings_file_once(self):
        from scripts.coding_discovery_tools.windows.cursor_cli.settings_extractor import (
            WindowsCursorCliSettingsExtractor,
        )
        settings = []
        ext = WindowsCursorCliSettingsExtractor()
        with patch.object(ext, "_extract_settings_from_cursor_directory",
                          lambda d, out: out.append(d)):
            ext._walk_for_cursor_cli_settings(self.home, settings, set(), set())
        self.assertEqual(settings, [self.project / ".cursor"])

    def test_codex_rules_walk_finds_each_agents_file_once(self):
        from scripts.coding_discovery_tools.windows.codex.codex_rules_extractor import (
            WindowsCodexRulesExtractor,
        )
        found = []
        ext = WindowsCodexRulesExtractor()
        with patch.object(ext, "_extract_agents_file", lambda f, out: found.append(f)):
            ext._walk_for_agents_files(self.home, self.home, {})
        self.assertEqual(found, [self.project / "AGENTS.md"])

    def test_openclaw_search_skips_the_loop(self):
        from scripts.coding_discovery_tools.windows.openclaw.detect_openclaw import (
            WindowsOpenClawDetector,
        )
        visited = []
        real_walk = os.walk

        def recording_walk(top, *a, **kw):
            for dirpath, dirnames, filenames in real_walk(top, *a, **kw):
                visited.append(dirpath)
                yield dirpath, dirnames, filenames

        env = {"LOCALAPPDATA": str(self.home), "APPDATA": ""}
        with patch.dict(os.environ, env), \
                patch("scripts.coding_discovery_tools.windows.openclaw.detect_openclaw.os.walk",
                      recording_walk), \
                patch("scripts.coding_discovery_tools.windows.openclaw.detect_openclaw.Path.exists",
                      lambda p: str(p).startswith(str(self.home))):
            self.assertIsNone(WindowsOpenClawDetector()._search_for_executable())
        links = {self.loop.name, self.compat.name}
        self.assertFalse([d for d in visited if links & set(Path(d).parts)], visited)


if __name__ == "__main__":
    unittest.main()
