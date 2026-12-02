"""A switched device's configuration is collected, not just its name.

Detection reports ``Grok CLI`` on a device that has run
``cursor-agent update --channel grok``. Artifact extraction dispatches on the
reported name, so without a routing alias that name matches no branch and the
device arrives with no rules, no MCP servers and no settings -- detected, but
empty, which is worse than the mislabel it replaced.

The Cursor CLI's extractors are the right destination because the Grok CLI reads
Cursor's own configuration itself. Its ``[compat.cursor]`` cells -- rules,
skills, agents, ``mcp.json``, ``hooks.json`` -- all default on, per the vendor's
own config reference, so those files are live under it and the Cursor CLI
extractors already read them. That is the same move the editor's rebrand makes
in routing ``Grok Build`` to ``cursor``.

This closes the borrowed half only. The Grok CLI also has a native root,
``~/.grok`` (``config.toml``, ``skills/``, ``plugins/``, ``hooks/``,
``trusted_folders.toml``), which nothing reads yet and which is absent entirely
on a device where no setting has been changed, since the defaults are built in.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools import ai_tools_discovery as mod  # noqa: E402


class TheSwitchedCliRoutesToTheConfigItActuallyUses(unittest.TestCase):
    def test_grok_cli_routes_to_the_cursor_cli_branch(self):
        self.assertEqual("cursor cli", mod._routing_name({"name": "Grok CLI"}))

    def test_the_reported_casing_does_not_matter(self):
        for name in ("Grok CLI", "grok cli", "GROK CLI", "Grok Cli"):
            self.assertEqual("cursor cli", mod._routing_name({"name": name}), name)

    def test_an_unswitched_device_is_untouched(self):
        self.assertEqual("cursor cli", mod._routing_name({"name": "Cursor CLI"}))

    def test_the_editors_existing_route_is_untouched(self):
        self.assertEqual("cursor", mod._routing_name({"name": "Grok Build"}))
        self.assertEqual("windsurf", mod._routing_name({"name": "Devin Desktop"}))

    def test_the_cli_and_the_editor_do_not_collide(self):
        """The CLI must not land on the editor's extractors, or vice versa."""
        self.assertNotEqual(mod._routing_name({"name": "Grok CLI"}),
                            mod._routing_name({"name": "Grok Build"}))


class ADispatchedGrokCliReachesTheCursorCliExtractors(unittest.TestCase):
    """Through ``_process_single_tool_raw``, the method that does the routing."""

    def _discovery(self):
        d = object.__new__(mod.AIToolsDetector)
        d._cursor_cli_rules_extractor = mock.Mock(name="rules")
        d._cursor_cli_mcp_extractor = mock.Mock(name="mcp")
        d._cursor_cli_settings_extractor = mock.Mock(name="settings")
        d._cursor_cli_settings_extractor.extract_settings.return_value = [
            {"path": "~/.cursor/cli-config.json", "content": {}}
        ]
        d.extract_all_cursor_cli_rules = mock.Mock(name="rules_func")
        return d

    def _dispatch(self, tool_name):
        d = self._discovery()
        seen = {}

        def fake_process(tool, rules_ex, mcp_ex, rules_func, **kw):
            seen["rules"] = rules_ex
            seen["mcp"] = mcp_ex
            return {}

        d._process_tool_with_rules_and_mcp = fake_process
        tool = {"name": tool_name, "version": "2.0.7", "install_path": "/x"}
        d._process_single_tool_raw(tool)
        return d, seen, tool

    def test_a_grok_cli_tool_is_handed_the_cursor_cli_extractors(self):
        d, seen, _ = self._dispatch("Grok CLI")
        self.assertIs(d._cursor_cli_rules_extractor, seen.get("rules"))
        self.assertIs(d._cursor_cli_mcp_extractor, seen.get("mcp"))

    def test_a_grok_cli_tool_gets_its_settings_read(self):
        d, _, tool = self._dispatch("Grok CLI")
        d._cursor_cli_settings_extractor.extract_settings.assert_called_once()
        self.assertIn("_settings", tool)

    def test_an_unswitched_cursor_cli_still_does_the_same(self):
        d, seen, tool = self._dispatch("Cursor CLI")
        self.assertIs(d._cursor_cli_rules_extractor, seen.get("rules"))
        self.assertIn("_settings", tool)


if __name__ == "__main__":
    unittest.main()
