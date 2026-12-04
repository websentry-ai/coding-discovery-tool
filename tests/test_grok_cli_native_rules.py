"""The Grok CLI's own global rules file, ``<grok home>/AGENTS.md``.

The CLI reads two config roots at once: Cursor's files, which the Cursor CLI
extractors collect, and its own, which they never look at. Its project rules
arrive with the Cursor-family markers; this global one is the half that needs
its own read, and without it a device whose instructions live there is reported
as having none.

Its rules **directories** are the other half. The vendor documents
``$GROK_HOME/rules/`` and ``<project>/.grok/rules/`` as always scanned -- unlike
the Cursor directories, which a compatibility setting can turn off -- and loads
every ``*.md`` inside one whatever its name.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.coding_discovery_tools import ai_tools_discovery as discovery_mod
from scripts.coding_discovery_tools import project_dir_index
from scripts.coding_discovery_tools.cursor_rules_helpers import (
    collect_grok_global_rules,
    collect_grok_project_rules,
)
from scripts.coding_discovery_tools.mcp_extraction_helpers import (
    _MCP_PROJECT_SKIP_ID,
    is_home_dotdir_descendant,
)
from scripts.coding_discovery_tools.project_dir_index import dispatch_matches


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


def plant(root: Path, rel: str, body: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def project_rules(home: Path, own_dir=None):
    """One real run of the project-rules walk over ``home``."""
    project_dir_index.clear_cache()
    return collect_grok_project_rules(
        home, lambda _p: False, is_home_dotdir_descendant,
        dispatch_matches, _MCP_PROJECT_SKIP_ID, own_dir,
    )


class TheOwnRulesDirectoryIsCollected(unittest.TestCase):
    """``<grok home>/rules/*.md``, which no Cursor extractor looks in."""

    def test_every_markdown_file_is_read_whatever_its_name(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant(home, ".grok/rules/zzz-style.md", "rule Z")
            plant(home, ".grok/rules/aaa-tone.md", "rule A")

            with mock.patch("scripts.coding_discovery_tools.cursor_rules_helpers"
                            ".grok_config_dir", lambda h: Path(h) / ".grok"):
                projects = collect_grok_global_rules([home])

            names = [r["file_name"] for p in projects for r in p["rules"]]
            self.assertEqual(names, ["aaa-tone.md", "zzz-style.md"],
                             "every name is a rule, in the order the CLI loads them")

    def test_a_file_that_is_not_markdown_is_not_a_rule(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant(home, ".grok/rules/notes.txt", "not a rule")

            with mock.patch("scripts.coding_discovery_tools.cursor_rules_helpers"
                            ".grok_config_dir", lambda h: Path(h) / ".grok"):
                projects = collect_grok_global_rules([home])

            self.assertEqual(projects, [])

    def test_a_home_with_both_reports_the_agents_file_and_the_directory(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant_global(home, "the global agents file")
            plant(home, ".grok/rules/house.md", "a directory rule")

            with mock.patch("scripts.coding_discovery_tools.cursor_rules_helpers"
                            ".grok_config_dir", lambda h: Path(h) / ".grok"):
                projects = collect_grok_global_rules([home])

            names = sorted(r["file_name"] for p in projects for r in p["rules"])
            self.assertEqual(names, ["AGENTS.md", "house.md"])
            self.assertEqual({p["project_root"] for p in projects}, {str(home)},
                             "both belong to the home that owns them")


class AProjectsOwnRulesDirectoryIsCollected(unittest.TestCase):
    """``<project>/.grok/rules/*.md``, keyed to the project that holds it."""

    def test_it_is_reported_against_the_project(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant(home, "repo/.grok/rules/house.md", "the project's rule")

            found = project_rules(home)

            self.assertEqual(
                {k: [r["file_name"] for r in v] for k, v in found.items()},
                {str(home / "repo"): ["house.md"]})

    def test_the_config_root_the_global_pass_read_is_not_reported_twice(self):
        with fake_home() as tmp:
            home = Path(tmp)
            plant(home, ".grok/rules/house.md", "a home rule")

            self.assertEqual(project_rules(home, home / ".grok"), {},
                             "the global pass owns this directory")
            self.assertIn(str(home), project_rules(home),
                          "and without the exclusion the walk does reach it")

    @unittest.skipIf(os.name == "nt", "creating a symlink on Windows needs privilege")
    def test_a_rule_linked_out_of_the_project_is_refused(self):
        with fake_home() as tmp, fake_home() as elsewhere:
            home = Path(tmp)
            secret = plant(Path(elsewhere), "victim.md", "another account's file")
            plant(home, "repo/.grok/rules/house.md", "the project's rule")
            (home / "repo/.grok/rules/stolen.md").symlink_to(secret)

            found = project_rules(home)

            bodies = [r["content"] for v in found.values() for r in v]
            self.assertIn("the project's rule", bodies)
            self.assertNotIn("another account's file", bodies,
                             "the read followed a link out of the project")


class TheProjectRulesReachTheReport(unittest.TestCase):
    """Source-level for the same reason as the class below."""

    def test_the_grok_branch_merges_them(self):
        import inspect
        wired = (
            "self._merge_grok_cli_native_rules(projects_dict)\n"
            "            self._merge_grok_cli_native_project_rules(projects_dict)"
        ) in inspect.getsource(discovery_mod)
        self.assertTrue(wired, "the branch reads its own global rules but not its "
                               "own rules directories")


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
