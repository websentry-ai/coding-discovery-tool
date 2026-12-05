"""A nested rule and an agent definition reach the report, on every platform.

Driven through each platform's own ``.cursor`` directory handler -- the method
the project walk calls -- so this asserts the shipped route rather than a helper.
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.coding_discovery_tools.macos.cursor_cli.cursor_cli_rules_extractor import (
    MacOSCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools.linux.cursor_cli.cursor_cli_rules_extractor import (
    LinuxCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools.windows.cursor_cli.cursor_cli_rules_extractor import (
    WindowsCursorCliRulesExtractor,
)

EXTRACTORS = (
    ("macOS", MacOSCursorCliRulesExtractor),
    ("Linux", LinuxCursorCliRulesExtractor),
    ("Windows", WindowsCursorCliRulesExtractor),
)


class EveryFileTheCliLoadsReachesTheReport(unittest.TestCase):

    def test_a_nested_rule_and_an_agent_definition_are_reported(self):
        for label, cls in EXTRACTORS:
            with self.subTest(extractor=label), \
                    tempfile.TemporaryDirectory(dir=str(Path.home())) as tmp:
                repo = Path(tmp) / "repo"
                cursor_dir = repo / ".cursor"
                for rel, body in (("rules/top.mdc", "top"),
                                  ("rules/team/nested.mdc", "nested"),
                                  ("agents/reviewer.md", "reviewer")):
                    p = cursor_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(body)

                inst = object.__new__(cls)
                by_root = {}
                inst._extract_rules_from_cursor_directory(cursor_dir, by_root)
                names = sorted(r["file_name"] for rules in by_root.values()
                               for r in rules)

                self.assertIn("nested.mdc", names,
                              "a rule nested under .cursor/rules was dropped")
                self.assertIn("reviewer.md", names,
                              "the .cursor/agents directory was not read")


if __name__ == "__main__":
    unittest.main()
