"""Cursor ships as Grok Build after the rebrand; both layouts must be detected.

Only the application bundle was renamed. The bundle id, the executable inside
it, ``~/.cursor`` and the ``cursor-agent`` CLI are unchanged, so this is one
editor under a new label rather than a second tool. Nobody is forced to update,
so every check has to accept either name.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools.vscode_extension_helpers import (  # noqa: E402
    VSCODE_EDITOR_DISPLAY_NAMES, VSCODE_EDITOR_KEYS, VSCODE_EDITOR_ROW_LABELS,
    vscode_family_editor_dirs,
)


class TheRenameDidNotCreateASecondEditor(unittest.TestCase):

    def test_the_editor_keeps_one_key(self):
        self.assertIn("Cursor", VSCODE_EDITOR_KEYS)
        self.assertNotIn("Grok Build", VSCODE_EDITOR_KEYS)

    def test_only_the_label_changed(self):
        self.assertEqual("Grok Build", VSCODE_EDITOR_DISPLAY_NAMES["Cursor"])

    def test_one_row_label_mentions_the_new_brand(self):
        self.assertEqual(1, sum(1 for name in VSCODE_EDITOR_DISPLAY_NAMES.values()
                                if "Grok Build" in name))


class DetectorsAcceptBothBundles(unittest.TestCase):

    def test_macos_detector_lists_both_bundles(self):
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        self.assertEqual(MacOSCursorDetector.DEFAULT_APP_PATH.name, "Cursor.app")
        self.assertEqual(MacOSCursorDetector.REBRANDED_APP_PATH.name, "Grok Build.app")

    def test_the_detector_reports_the_new_name(self):
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        self.assertEqual("Grok Build",
                         MacOSCursorDetector.tool_name.fget(MacOSCursorDetector))

    def test_host_ide_lists_include_the_renamed_bundle(self):
        from scripts.coding_discovery_tools.macos.cline.cline import MacOSClineDetector
        from scripts.coding_discovery_tools.macos.roo_code.roo_code import MacOSRooDetector
        for cls in (MacOSClineDetector, MacOSRooDetector):
            apps = cls.IDE_APP_NAMES["Cursor"]
            self.assertIn("Cursor.app", apps, cls.__name__)
            self.assertIn("Grok Build.app", apps, cls.__name__)

    def test_a_hosted_row_names_the_editor_by_its_new_name(self):
        from scripts.coding_discovery_tools.macos.cline.cline import MacOSClineDetector
        self.assertEqual("Grok Build", MacOSClineDetector.SUPPORTED_IDES["Cursor"])


class EveryPlatformReportsOneBrand(unittest.TestCase):
    """A per-OS label would split one editor into two tools in the product."""

    def test_every_platform_detector_reports_the_new_name(self):
        from scripts.coding_discovery_tools.linux.cursor.cursor import LinuxCursorDetector
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        from scripts.coding_discovery_tools.windows.cursor.cursor import WindowsCursorDetector
        for cls in (LinuxCursorDetector, MacOSCursorDetector, WindowsCursorDetector):
            self.assertEqual("Grok Build", cls.tool_name.fget(cls), cls.__name__)


class PermissionsSurviveTheRename(unittest.TestCase):
    """Permissions arrive backend-ready for this editor, keyed through the alias."""

    def _record(self, name):
        from scripts.coding_discovery_tools.ai_tools_discovery import (
            _permissions_from_own_settings,
        )
        ready = {"allow_rules": ["Bash(ls *)"], "deny_rules": []}
        return _permissions_from_own_settings(name, [ready])

    def test_the_new_name_keeps_its_rules(self):
        self.assertEqual(["Bash(ls *)"], self._record("Grok Build")["allow_rules"])

    def test_the_former_name_keeps_its_rules(self):
        self.assertEqual(["Bash(ls *)"], self._record("Cursor")["allow_rules"])

    def test_the_cli_keeps_its_rules(self):
        self.assertEqual(["Bash(ls *)"], self._record("Cursor CLI")["allow_rules"])


class ArtifactExtractionStillRoutes(unittest.TestCase):
    """The rename must not cost the editor its rules, skills, MCP and hooks."""

    def test_the_new_name_routes_to_the_same_extractors(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        self.assertEqual("cursor", _routing_name({"name": "Grok Build"}))

    def test_a_row_written_under_the_old_name_still_routes(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        self.assertEqual("cursor", _routing_name({"name": "Cursor"}))

    def test_the_cli_is_untouched_until_it_rebrands(self):
        from scripts.coding_discovery_tools.ai_tools_discovery import _routing_name
        self.assertEqual("cursor cli", _routing_name({"name": "Cursor CLI"}))


class RowsWrittenBeforeTheRenameStillResolve(unittest.TestCase):

    def test_both_labels_map_to_the_same_editor(self):
        self.assertEqual(["Cursor"], vscode_family_editor_dirs("GitHub Copilot (Cursor)"))
        self.assertEqual(["Cursor"],
                         vscode_family_editor_dirs("GitHub Copilot (Grok Build)"))

    def test_the_former_label_is_still_a_known_row_label(self):
        """A canonical Copilot row written as "(Cursor)" must still be found."""
        self.assertIn("Cursor", VSCODE_EDITOR_ROW_LABELS)
        self.assertIn("Grok Build", VSCODE_EDITOR_ROW_LABELS)

    def test_current_labels_are_preferred_over_former_ones(self):
        labels = list(VSCODE_EDITOR_ROW_LABELS)
        self.assertLess(labels.index("Grok Build"), labels.index("Cursor"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
