"""A project whose only rules file is ``.cursorrules`` must still be found.

``.cursorrules`` is Cursor's original project rules file. It predates
``.cursor/`` and a repo that adopted Cursor early and never migrated has nothing
else -- no ``.cursor`` directory at all. Every extractor but one looked for the
legacy file only *beside* a ``.cursor`` directory the walk had already matched,
so those projects were invisible: the rules were in use and reported nowhere.

The walk helpers already carried ``file_marker_names`` for exactly this shape --
OpenCode uses it, because its project config is a bare ``opencode.json`` with no
directory either -- so the fix is to pass the marker rather than to add
machinery. The legacy read moved out of the directory callback and into the
marker handler, so a project holding both reports the file once, not twice.

Covers the Cursor editor and the Cursor CLI, and through the latter the Grok
CLI, which runs the Cursor CLI's rules extractor.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.coding_discovery_tools.cursor_rules_helpers import LEGACY_RULES_MARKERS
from scripts.coding_discovery_tools.project_dir_index import INDEXED_FILE_MARKERS

POSIX_ONLY = unittest.skipIf(os.name == "nt", "the macOS/Linux extractors are POSIX-only here")


class TheLegacyFileIsAProjectRootMarker(unittest.TestCase):
    """What the fix rests on: the name is a marker, and it rides the shared index."""

    def test_the_marker_is_the_legacy_file(self):
        self.assertEqual({".cursorrules"}, set(LEGACY_RULES_MARKERS))

    def test_the_marker_is_indexed_so_no_extra_disk_pass(self):
        """The shared index stores only the marker names it is told about. An
        unindexed marker still works, but only through a direct walk -- a second
        pass over the tree for every tool that asks for it."""
        self.assertIn(".cursorrules", INDEXED_FILE_MARKERS)


class EveryWalkHelperAcceptsTheMarker(unittest.TestCase):
    """All three platforms, by signature: Windows cannot be run from here, and it
    was the one helper that had no file-marker support at all."""

    def test_each_platforms_walk_takes_file_markers(self):
        import inspect
        from scripts.coding_discovery_tools import (
            macos_extraction_helpers, linux_extraction_helpers, windows_extraction_helpers,
        )
        for mod in (macos_extraction_helpers, linux_extraction_helpers,
                    windows_extraction_helpers):
            params = inspect.signature(mod.walk_for_tool_directories).parameters
            self.assertIn("file_marker_names", params, mod.__name__)
            self.assertIn("extract_from_file_func", params, mod.__name__)


class EveryCursorExtractorPassesTheMarker(unittest.TestCase):
    """Read from the source of each extractor, so a platform left unwired fails
    here rather than silently reporting nothing on that OS."""

    #: ``marker set``, ``handler`` expected per extractor. The editors take the
    #: legacy name alone -- they collect ``AGENTS.md`` on their own walk, so
    #: matching it here too would report it twice for the same project.
    EXTRACTORS = (
        ("macos", "cursor", "cursor_rules_extractor",
         "LEGACY_RULES_MARKERS", "_extract_legacy_rules_file"),
        ("macos", "cursor_cli", "cursor_cli_rules_extractor",
         "PROJECT_RULES_MARKERS", "_extract_project_rules_file"),
        ("linux", "cursor_cli", "cursor_cli_rules_extractor",
         "PROJECT_RULES_MARKERS", "_extract_project_rules_file"),
        ("windows", "cursor", "cursor_rules_extractor",
         "LEGACY_RULES_MARKERS", "_extract_legacy_rules_file"),
        ("windows", "cursor_cli", "cursor_cli_rules_extractor",
         "PROJECT_RULES_MARKERS", "_extract_project_rules_file"),
    )

    def test_each_extractor_wires_the_marker_into_its_walk(self):
        import inspect, importlib
        for platform, tool, module, markers, handler in self.EXTRACTORS:
            mod = importlib.import_module(
                f"scripts.coding_discovery_tools.{platform}.{tool}.{module}")
            src = inspect.getsource(mod)
            with self.subTest(platform=platform, tool=tool):
                self.assertIn(f"file_marker_names={markers}", src)
                self.assertIn(handler, src)

    def test_the_legacy_read_left_the_directory_callback(self):
        """Both routes cover the same tree, so reading it in the directory
        callback too would report the file twice for a project holding both."""
        import inspect, importlib
        for platform, tool, module, _markers, _handler in self.EXTRACTORS:
            mod = importlib.import_module(
                f"scripts.coding_discovery_tools.{platform}.{tool}.{module}")
            src = inspect.getsource(mod)
            with self.subTest(platform=platform, tool=tool):
                self.assertNotIn('legacy_file = project_root_path / ".cursorrules"', src)

    def test_the_linux_editor_keeps_its_own_walk(self):
        """It already matched the bare file during its own walk, so it needs no
        marker -- and asserting it does would be asserting a rewrite nobody asked for."""
        import inspect
        from scripts.coding_discovery_tools.linux.cursor import cursor_rules_extractor
        self.assertIn('.cursorrules', inspect.getsource(cursor_rules_extractor))


@POSIX_ONLY
class ALegacyOnlyProjectIsCollected(unittest.TestCase):
    """Driven through the real extractor, against a tree with no ``.cursor`` dir."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _extractor(self):
        from scripts.coding_discovery_tools.macos.cursor_cli.cursor_cli_rules_extractor import (
            MacOSCursorCliRulesExtractor,
        )
        return MacOSCursorCliRulesExtractor()

    def test_a_project_with_only_the_legacy_file_is_found(self):
        project = self.root / "legacy-repo"
        project.mkdir()
        (project / ".cursorrules").write_text("legacy body\n", encoding="utf-8")
        projects = {}
        self._extractor()._extract_project_level_rules(self.root, projects)
        found = {Path(root).name: [Path(r["file_path"]).name for r in rules]
                 for root, rules in projects.items()}
        self.assertEqual({"legacy-repo": [".cursorrules"]}, found)

    def test_a_project_holding_both_reports_the_legacy_file_once(self):
        project = self.root / "both-repo"
        (project / ".cursor" / "rules").mkdir(parents=True)
        (project / ".cursor" / "rules" / "team.mdc").write_text("---\nx: 1\n---\nbody\n",
                                                                encoding="utf-8")
        (project / ".cursorrules").write_text("legacy body\n", encoding="utf-8")
        projects = {}
        self._extractor()._extract_project_level_rules(self.root, projects)
        names = [Path(r["file_path"]).name
                 for rules in projects.values() for r in rules]
        self.assertEqual(1, names.count(".cursorrules"), names)
        self.assertIn("team.mdc", names)


if __name__ == "__main__":
    unittest.main()
