"""The Grok CLI's own global rules file, ``<grok home>/AGENTS.md``.

The CLI reads two config roots at once: Cursor's files, which the Cursor CLI
extractors collect, and its own, which they never look at. Its project rules
arrive with the Cursor-family markers; this global one is the half that needs
its own read, and without it a device whose instructions live there is reported
as having none.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.coding_discovery_tools import ai_tools_discovery as discovery_mod
from scripts.coding_discovery_tools.cursor_rules_helpers import collect_grok_global_rules


def fake_home():
    """A home-shaped tree under the real home, so the ownership and containment
    checks the reader makes see what they would on a real device."""
    return tempfile.TemporaryDirectory(dir=str(Path.home()))


def plant_global(home: Path, body: str = "# global rules") -> Path:
    path = home / ".grok" / "AGENTS.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


class TheGlobalRulesFileIsCollected(unittest.TestCase):

    def test_it_is_reported_against_the_home_that_owns_it(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant_global(home)

            projects = collect_grok_global_rules([home])

            self.assertEqual(len(projects), 1, projects)
            self.assertEqual(projects[0]["project_root"], str(home))
            rule = projects[0]["rules"][0]
            self.assertEqual(rule["file_name"], "AGENTS.md")
            self.assertEqual(rule["scope"], "user", "a config-root file is the user's")
            self.assertIn("global rules", rule["content"])

    def test_a_home_without_one_reports_nothing(self):
        with fake_home() as tmp:
            (Path(tmp) / ".grok").mkdir()
            self.assertEqual(collect_grok_global_rules([Path(tmp)]), [])

    def test_each_home_is_read_once(self):
        """A root scan passes its own home twice -- once enumerated, once as its
        own -- and the file must not be reported twice for it."""
        with fake_home() as tmp:
            home = Path(tmp)
            plant_global(home)
            self.assertEqual(len(collect_grok_global_rules([home, home])), 1)


class ARelocatedConfigRootIsStillThisUsers(unittest.TestCase):
    """``$GROK_HOME`` moves the config root; the rules file goes with it.

    Read from wherever the account pointed it, and reported against the home that
    owns the account, since a report carries only projects under that home.
    """

    @unittest.skipIf(os.name == "nt", "Windows temp sits inside a home, so no real "
                                      "directory there is outside every home")
    def test_the_rules_file_is_read_from_the_relocated_root(self):
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        with fake_home() as tmp, tempfile.TemporaryDirectory() as moved:
            home = Path(tmp)
            (Path(moved) / "AGENTS.md").write_text("# relocated rules")

            with mock.patch.dict(os.environ, {"GROK_HOME": moved}, clear=False), \
                 mock.patch.object(ahi, "_is_own_passwd_home", return_value=True):
                projects = collect_grok_global_rules([home])

            self.assertEqual(len(projects), 1, projects)
            self.assertEqual(projects[0]["project_root"], str(home),
                             "keyed to the relocated root, the report drops it")
            self.assertEqual(projects[0]["rules"][0]["file_name"], "AGENTS.md")

    def test_a_root_pointed_into_another_home_reads_nothing(self):
        """The override has to be honoured for the guard to be the thing under
        test: ungated, it is discarded before the refusal is ever reached."""
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        with fake_home() as tmp:
            home = Path(tmp)
            other = Path("/Users/not-me/.grok")
            with mock.patch.dict(os.environ, {"GROK_HOME": str(other)},
                                 clear=False), \
                 mock.patch.object(ahi, "_is_own_passwd_home", return_value=True):
                self.assertIsNone(ahi.grok_config_dir(home),
                                  "a declared root naming another home was accepted")
                self.assertEqual(collect_grok_global_rules([home]), [])


class TheGlobalRulesFileReachesTheReport(unittest.TestCase):
    """The merge, driven as the Grok CLI branch drives it."""

    def test_it_is_merged_into_the_projects_it_is_given(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant_global(home)
            detector = object.__new__(discovery_mod.AIToolsDetector)
            projects = {}

            with mock.patch.object(discovery_mod, "_scan_user_homes", return_value=[home]):
                detector._merge_grok_cli_native_rules(projects)

            self.assertIn(str(home), projects)
            self.assertEqual(
                [r["file_name"] for r in projects[str(home)]["rules"]], ["AGENTS.md"],
            )

    def test_the_scanning_accounts_own_home_is_read_when_it_is_not_enumerated(self):
        """``root`` is not an enumerated user, and a service account need not be.
        The native MCP extractors add the own home for that reason; this read
        would otherwise report a config for a tool whose rules it skipped."""
        with fake_home() as tmp:
            home = Path(tmp)
            plant_global(home)
            detector = object.__new__(discovery_mod.AIToolsDetector)
            projects = {}

            with mock.patch.object(discovery_mod, "_scan_user_homes", return_value=[]), \
                 mock.patch.object(discovery_mod.Path, "home", staticmethod(lambda: home)):
                detector._merge_grok_cli_native_rules(projects)

            self.assertEqual(
                [r["file_name"] for r in projects.get(str(home), {}).get("rules", [])],
                ["AGENTS.md"],
            )

    def test_it_keeps_the_rules_already_collected_from_cursors_files(self):
        """The CLI reads both roots, so this adds to the compat half."""
        with fake_home() as tmp:
            home = Path(tmp)
            plant_global(home)
            detector = object.__new__(discovery_mod.AIToolsDetector)
            projects = {str(home): {"path": str(home),
                                    "rules": [{"file_name": ".cursorrules"}],
                                    "skills": [], "mcpServers": []}}

            with mock.patch.object(discovery_mod, "_scan_user_homes", return_value=[home]):
                detector._merge_grok_cli_native_rules(projects)

            self.assertEqual(
                sorted(r["file_name"] for r in projects[str(home)]["rules"]),
                [".cursorrules", "AGENTS.md"],
            )


class TheGrokBranchRunsBothOwnConfigReads(unittest.TestCase):
    """Source-level, because the branch itself needs a detected install to run:
    an own-config read that is written but never called reports nothing."""

    def test_the_rules_merge_is_wired_beside_the_mcp_one(self):
        import inspect
        wired = (
            "self._merge_grok_cli_native_mcp(projects_dict)\n"
            "            self._merge_grok_cli_native_rules(projects_dict)"
        ) in inspect.getsource(discovery_mod)
        # assertTrue, not assertIn: the module is 5k lines and assertIn prints it
        self.assertTrue(wired, "the branch reads its own MCP config but not its own rules")


if __name__ == "__main__":
    unittest.main()
