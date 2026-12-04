"""The CLI reads every file its own loader lists, at any depth.

The vendor's load list for one ``.cursor`` directory is
``rules/**/*.mdc`` and ``agents/**/*.{md,mdc,markdown}`` -- both recursive --
beside any ``*.mdc`` in the directory itself. A flat ``rules/`` read dropped a
nested rule, and the ``agents/`` directory was not read at all.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.coding_discovery_tools.cursor_rules_helpers import cursor_cli_rule_files


def plant(root: Path, rel: str, body: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body)
    return p


class TheVendorsWholeRuleSetIsRead(unittest.TestCase):
    """Driven on the shared helper, which the three platforms all call."""

    def _planted(self, cursor_dir: Path) -> None:
        plant(cursor_dir, "loose.mdc", "loose")
        plant(cursor_dir, "rules/top.mdc", "top")
        plant(cursor_dir, "rules/team/nested.mdc", "nested")
        plant(cursor_dir, "agents/reviewer.md", "reviewer")
        plant(cursor_dir, "agents/deep/planner.mdc", "planner")
        plant(cursor_dir, "agents/notes.markdown", "notes")

    def test_a_nested_rule_and_the_agents_directory_are_read(self):
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
            cursor_dir = Path(tmp) / "repo" / ".cursor"
            cursor_dir.mkdir(parents=True)
            self._planted(cursor_dir)

            names = sorted(p.name for p in cursor_cli_rule_files(cursor_dir))
            self.assertEqual(
                ["loose.mdc", "nested.mdc", "notes.markdown",
                 "planner.mdc", "reviewer.md", "top.mdc"],
                names,
                "the CLI loads each of these and one was dropped",
            )

    def test_an_unrelated_extension_is_not_read(self):
        """The list is the vendor's, not every file in the directory."""
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
            cursor_dir = Path(tmp) / "repo" / ".cursor"
            (cursor_dir / "rules").mkdir(parents=True)
            plant(cursor_dir, "rules/notes.txt", "x")
            plant(cursor_dir, "mcp.json", "{}")
            self.assertEqual([], cursor_cli_rule_files(cursor_dir))

    @unittest.skipIf(os.name == "nt", "POSIX symlink semantics")
    def test_a_linked_directory_is_not_followed(self):
        """``os.walk`` is used rather than ``**``, whose link behaviour differs
        by Python version, so the set cannot be widened by a link."""
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "stolen.mdc").write_text("another tree's rule")
            cursor_dir = Path(tmp) / "repo" / ".cursor"
            (cursor_dir / "rules").mkdir(parents=True)
            (cursor_dir / "rules" / "link").symlink_to(outside)

            self.assertEqual([], cursor_cli_rule_files(cursor_dir),
                             "a linked directory was walked")


if __name__ == "__main__":
    unittest.main()
