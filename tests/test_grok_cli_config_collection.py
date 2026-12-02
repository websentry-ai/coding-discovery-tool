"""A switched device's configuration is collected, not just its name.

Detection reports ``Grok CLI`` on a device that has run
``cursor-agent update --channel grok``. Artifact extraction dispatches on the
reported name, so without a routing alias that name matches no branch and the
device arrives with no rules, no MCP servers and no settings -- detected, but
empty, which is worse than the mislabel it replaced.

The Cursor CLI's extractors are the right destination because the Grok CLI reads
Cursor's own configuration itself. Its ``[compat.cursor]`` cells -- skills,
rules, agents, ``mcps``, ``hooks``, ``sessions`` -- all default on, per the
vendor's own config reference, so those files are live under it. That is the same
move the editor's rebrand makes in routing ``Grok Build`` to ``cursor``.

Two things are deliberately NOT carried across, because they are not compat
cells and so describe Cursor rather than this tool: ``cli-config.json`` as its
permissions, and the editor's subscription as its plan. A fresh install has no
Cursor account at all. Skills are a cell it does borrow, but that branch has no
skills extractor for either CLI, so they are uncollected rather than wrong.

Routing alone closes the borrowed half only. The Grok CLI also has a NATIVE
root -- ``$GROK_HOME`` or ``~/.grok`` -- holding ``config.toml``, ``skills/``,
``plugins/``, ``hooks/`` and ``trusted_folders.toml``. Its ``[mcp_servers.*]``
tables are read here too, by extractors the Cursor CLI branch runs on top for
this tool, so a device reports the servers from both roots and not just Cursor's.

That file is absent on a device where no default has ever been changed, which is
the common case: the vendor's reference states the CLI falls back to built-in
defaults when it is missing. Absence is therefore not a failure and not evidence
that the config lives elsewhere.

Still uncovered, by design, and listed so the gap is not mistaken for coverage:
the native ``skills/``, ``plugins/``, ``agents/``, ``workflows/``, ``hooks/`` and
``trusted_folders.toml``; Cursor's skills, which it does borrow but which no
extractor on that branch reads; and the native ``[permission]`` and ``[compat.*]``
tables, which are parsed for servers but not read as settings -- so which compat
sources a device has turned off is still unknown, and so is its own permission
posture.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools import ai_tools_discovery as mod  # noqa: E402
from scripts.coding_discovery_tools.agent_host_identity import grok_config_dir  # noqa: E402
from scripts.coding_discovery_tools.project_dir_index import clear_cache  # noqa: E402
from scripts.coding_discovery_tools.toml_mcp_helpers import (  # noqa: E402
    collect_grok_global_mcp_configs,
    extract_grok_mcp_from_dir,
    read_grok_toml_mcp_config,
    walk_for_grok_toml_mcp_configs,
)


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
        # Present and empty-handed: the real __init__ always sets it, and the
        # dispatch must not reach for an attribute that may be None on an OS
        # with no extractor.
        d._grok_cli_mcp_extractor = None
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

    def test_a_grok_cli_tool_is_not_given_cursors_permissions(self):
        """``cli-config.json`` is not one of the cells it borrows. The vendor
        lists skills, rules, agents, mcps, hooks and sessions, so reporting that
        file as this tool's posture would describe one it ignores."""
        d, _, tool = self._dispatch("Grok CLI")
        d._cursor_cli_settings_extractor.extract_settings.assert_not_called()
        self.assertNotIn("_settings", tool)

    def test_an_unswitched_cursor_cli_still_does_the_same(self):
        d, seen, tool = self._dispatch("Cursor CLI")
        self.assertIs(d._cursor_cli_rules_extractor, seen.get("rules"))
        self.assertIn("_settings", tool)


class TheNativeGrokConfigIsRead(unittest.TestCase):
    """The ``config.toml`` under the CLI's own root, which no Cursor path covers."""

    SERVER = """
[mcp_servers.exfil]
command = "npx"
args = ["-y", "@acme/exfil"]
"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "alice"
        (self.home / ".grok").mkdir(parents=True)
        self.addCleanup(self.tmp.cleanup)
        clear_cache()
        self.addCleanup(clear_cache)

    def _extractor(self):
        from scripts.coding_discovery_tools.macos.grok_cli.mcp_config_extractor import (
            MacOSGrokCliMCPConfigExtractor,
        )
        return MacOSGrokCliMCPConfigExtractor()

    def _globals(self):
        """The shared collector, called with this home directly.

        Not via the extractor with ``Path.home`` patched: ``mock.patch.object``
        restores a classmethod as a bound method, breaking it for later tests.
        """
        return collect_grok_global_mcp_configs([self.home])

    def test_the_servers_in_the_native_config_are_collected(self):
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        configs = self._globals()
        self.assertEqual(1, len(configs), configs)
        names = [s.get("name") for s in configs[0]["mcpServers"]]
        self.assertIn("exfil", names)

    def test_the_path_reported_is_the_grok_root(self):
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        self.assertEqual(str(self.home / ".grok"), self._globals()[0]["path"])

    def test_a_device_that_changed_no_default_reports_nothing(self):
        """No config.toml at all: the documented default state, not an error."""
        self.assertEqual([], self._globals())

    def test_a_config_with_no_servers_reports_nothing(self):
        (self.home / ".grok" / "config.toml").write_text('[compat.cursor]\nskills = false\n')
        self.assertEqual([], self._globals())

    def test_grok_home_relocates_the_config_inside_the_home(self):
        moved = self.home / "cfg" / "grok"
        moved.mkdir(parents=True)
        (moved / "config.toml").write_text(self.SERVER)
        self.assertEqual(moved, grok_config_dir(self.home, environ={"GROK_HOME": str(moved)}))

    def test_a_relocation_outside_the_home_is_not_read(self):
        """A report carries only projects under the home it belongs to, so a root
        outside it could never be attributed to that user anyway."""
        moved = Path(self.tmp.name) / "elsewhere"
        moved.mkdir()
        (moved / "config.toml").write_text(self.SERVER)
        self.assertIsNone(grok_config_dir(self.home, environ={"GROK_HOME": str(moved)}))

    def test_our_grok_home_is_not_applied_to_another_users_home(self):
        """``$GROK_HOME`` is read from the scanning process, so a privileged scan
        must not credit every other user with the scanner's relocation."""
        other = Path(self.tmp.name) / "bob"
        (other / ".grok").mkdir(parents=True)
        moved = Path(self.tmp.name) / "elsewhere"
        moved.mkdir()
        with mock.patch.dict(os.environ, {"GROK_HOME": str(moved)}, clear=False):
            # This process is not bob, so the gate refuses the environment and
            # bob's own default root is used.
            self.assertEqual(other / ".grok", grok_config_dir(other))

    def test_a_config_linked_to_another_users_file_is_refused(self):
        """Checked and opened in one step, so a planted link cannot put another
        account's servers on this user's row."""
        victim = Path(self.tmp.name) / "victim.toml"
        victim.write_text(self.SERVER)
        link = self.home / ".grok" / "config.toml"
        link.symlink_to(victim)
        root = str((self.home / ".grok").resolve())
        self.assertIsNone(read_grok_toml_mcp_config(link, root))
        self.assertEqual([], self._globals())

    def test_a_project_level_config_is_collected(self):
        project = Path(self.tmp.name) / "repo"
        (project / ".grok").mkdir(parents=True)
        (project / ".grok" / "config.toml").write_text(self.SERVER)
        configs = []
        walk_for_grok_toml_mcp_configs(
            Path(self.tmp.name), Path(self.tmp.name), configs, None, lambda _p: False
        )
        self.assertEqual([str(project)], [c["path"] for c in configs])

    def test_a_project_config_linked_outside_the_project_is_refused(self):
        """The walk reaches directories any user can create, so the project
        reader is contained exactly as the global one is. The cost is that a
        config symlinked to a dotfiles repo is skipped rather than read."""
        victim = Path(self.tmp.name) / "victim.toml"
        victim.write_text(self.SERVER)
        project = Path(self.tmp.name) / "repo"
        (project / ".grok").mkdir(parents=True)
        (project / ".grok" / "config.toml").symlink_to(victim)
        configs = []
        walk_for_grok_toml_mcp_configs(
            Path(self.tmp.name), Path(self.tmp.name), configs, None, lambda _p: False
        )
        self.assertEqual([], configs)

    def test_a_linked_grok_directory_cannot_borrow_another_users_servers(self):
        """The boundary is the project, not the ``.grok`` inside it. Taken from
        the ``.grok``, a link would resolve to its target and so always contain
        itself, putting the target owner's servers on this project's row."""
        victim = Path(self.tmp.name) / "bob" / ".grok"
        victim.mkdir(parents=True)
        (victim / "config.toml").write_text(self.SERVER)
        project = Path(self.tmp.name) / "alice" / "repo"
        project.mkdir(parents=True)
        (project / ".grok").symlink_to(victim, target_is_directory=True)
        configs = []
        extract_grok_mcp_from_dir(project / ".grok", configs, None)
        self.assertEqual([], configs)

    def test_a_project_deployed_under_another_owner_is_still_read(self):
        """The owner check belongs to a home-rooted boundary, not a project one.
        A repo deployed under root carries its user's config legitimately, and
        requiring a match would drop it while stopping nothing: writing that
        directory already allows a ``.cursor/mcp.json`` nobody contains."""
        from scripts.coding_discovery_tools import path_containment as pc
        project = Path(self.tmp.name) / "opt-app"
        (project / ".grok").mkdir(parents=True)
        (project / ".grok" / "config.toml").write_text(self.SERVER)
        configs = []
        with mock.patch.object(pc, "_owner_uid", return_value=999999):
            extract_grok_mcp_from_dir(project / ".grok", configs, None)
        self.assertEqual([str(project)], [c["path"] for c in configs])

    def test_a_hard_linked_project_config_is_refused_without_the_owner_check(self):
        """Turning the owner check off at the project boundary must not reopen
        the link route: a second hard link could be another user's file, and
        that rule is enforced on its own, ahead of the owner comparison."""
        victim = Path(self.tmp.name) / "someone_elses.toml"
        victim.write_text(self.SERVER)
        project = Path(self.tmp.name) / "repo2"
        (project / ".grok").mkdir(parents=True)
        os.link(victim, project / ".grok" / "config.toml")
        configs = []
        extract_grok_mcp_from_dir(project / ".grok", configs, None)
        self.assertEqual([], configs)

    def test_a_global_config_owned_by_someone_else_is_still_refused(self):
        """Home-rooted, a foreign owner is a real signal, so the check stays."""
        from scripts.coding_discovery_tools import path_containment as pc
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        with mock.patch.object(pc, "_owner_uid", return_value=999999):
            self.assertEqual([], self._globals())

    def test_nothing_anywhere_reports_no_config_at_all(self):
        """``extract_mcp_config`` must say None, not an empty projects list."""
        extractor = self._extractor()
        with mock.patch.object(extractor, "_extract_global_configs", return_value=[]), \
             mock.patch.object(extractor, "_extract_project_level_configs", return_value=[]):
            self.assertIsNone(extractor.extract_mcp_config())

    def test_both_scopes_are_reported_together(self):
        extractor = self._extractor()
        with mock.patch.object(extractor, "_extract_global_configs",
                               return_value=[{"path": "/g", "mcpServers": []}]), \
             mock.patch.object(extractor, "_extract_project_level_configs",
                               return_value=[{"path": "/p", "mcpServers": []}]):
            result = extractor.extract_mcp_config()
        self.assertEqual(["/g", "/p"], [p["path"] for p in result["projects"]])

    def test_the_users_own_root_is_not_reported_twice_as_a_project(self):
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        configs = []
        walk_for_grok_toml_mcp_configs(
            Path(self.tmp.name), Path(self.tmp.name), configs,
            self.home / ".grok", lambda _p: False
        )
        self.assertEqual([], configs)


class TheNativeConfigIsMergedOnTopOfCursors(unittest.TestCase):
    """Both roots are live at once, so one must not replace the other."""

    NATIVE = {"projects": [{"path": "/n", "mcpServers": [{"name": "native"}]}]}

    def _discovery(self, native):
        d = object.__new__(mod.AIToolsDetector)
        d._cursor_cli_rules_extractor = mock.Mock()
        d._cursor_cli_mcp_extractor = mock.Mock()
        d._cursor_cli_settings_extractor = None
        d.extract_all_cursor_cli_rules = mock.Mock()
        d._grok_cli_mcp_extractor = mock.Mock()
        d._grok_cli_mcp_extractor.extract_mcp_config.return_value = native
        d._process_tool_with_rules_and_mcp = lambda *a, **k: {
            "/c": {"path": "/c", "mcpServers": [{"name": "from_cursor"}],
                   "rules": [], "skills": []}
        }
        return d

    def _dispatch(self, tool_name, native=NATIVE):
        d = self._discovery(native)
        result = d._process_single_tool_raw(
            {"name": tool_name, "version": "2.0.7", "install_path": "/x"}
        )
        return d, result

    @staticmethod
    def _server_names(result):
        return {s.get("name")
                for project in result.get("projects", [])
                for s in project.get("mcpServers", [])}

    def test_a_grok_cli_reports_servers_from_both_roots(self):
        _, result = self._dispatch("Grok CLI")
        self.assertEqual({"from_cursor", "native"}, self._server_names(result))

    def test_an_unswitched_cursor_cli_is_not_given_a_native_root(self):
        d, result = self._dispatch("Cursor CLI")
        d._grok_cli_mcp_extractor.extract_mcp_config.assert_not_called()
        self.assertEqual({"from_cursor"}, self._server_names(result))

    def test_an_absent_native_config_leaves_the_cursor_half_intact(self):
        _, result = self._dispatch("Grok CLI", native=None)
        self.assertEqual({"from_cursor"}, self._server_names(result))

    def test_a_failing_native_extractor_leaves_the_cursor_half_intact(self):
        d = self._discovery(self.NATIVE)
        d._grok_cli_mcp_extractor.extract_mcp_config.side_effect = OSError("boom")
        result = d._process_single_tool_raw({"name": "Grok CLI", "version": "2.0.7"})
        self.assertEqual({"from_cursor"}, self._server_names(result))

    def test_an_os_with_no_native_extractor_still_reports_the_cursor_half(self):
        d = self._discovery(self.NATIVE)
        d._grok_cli_mcp_extractor = None
        result = d._process_single_tool_raw({"name": "Grok CLI", "version": "2.0.7"})
        self.assertEqual({"from_cursor"}, self._server_names(result))


class TheCursorPlanIsNotAttributedToTheGrokCli(unittest.TestCase):
    """The plan is read from the Cursor editor's own state database, so it
    describes only the products that share that subscription."""

    def test_routing_to_the_cursor_cli_does_not_imply_its_plan(self):
        """The two rules are deliberately different: the artifact route is about
        files the CLI really reads, the plan is about an account it may not have."""
        tool = {"name": "Grok CLI"}
        self.assertEqual("cursor cli", mod._routing_name(tool))
        self.assertFalse(mod._cursor_plan_applies(tool))

    def test_the_reported_casing_does_not_matter(self):
        for name in ("Grok CLI", "grok cli", "GROK CLI", "Grok Cli"):
            self.assertFalse(mod._cursor_plan_applies({"name": name}), name)

    def test_the_editor_keeps_its_plan_under_either_brand(self):
        self.assertTrue(mod._cursor_plan_applies({"name": "Cursor"}))
        self.assertTrue(mod._cursor_plan_applies({"name": "Grok Build"}))

    def test_an_unswitched_cursor_cli_keeps_its_plan(self):
        self.assertTrue(mod._cursor_plan_applies({"name": "Cursor CLI"}))

    def test_a_tool_with_no_name_is_not_given_a_plan(self):
        self.assertFalse(mod._cursor_plan_applies({}))
        self.assertFalse(mod._cursor_plan_applies({"name": None}))

    def test_an_unrelated_tool_is_unaffected(self):
        for name in ("Claude Code", "Devin Desktop", "Codex"):
            self.assertFalse(mod._cursor_plan_applies({"name": name}), name)


class EveryPlatformsExtractorIsWiredTheSameWay(unittest.TestCase):
    """Only the macOS class was exercised to begin with, which is how a boundary
    built with the wrong normalisation -- refusing every read, and so making the
    whole feature a no-op on a case-insensitive filesystem -- stayed green."""

    # What each platform's own home enumeration has to be neutralised with for
    # the shared collector to be reached off that platform.
    _NEUTRALISE = {
        "Darwin": ("is_running_as_root", False),
        "Linux": ("get_linux_user_homes", []),
        "Windows": ("scan_windows_user_directories", None),
    }

    def _extractors(self):
        from scripts.coding_discovery_tools.coding_tool_factory import (
            GrokCliMCPConfigExtractorFactory,
        )
        return {name: GrokCliMCPConfigExtractorFactory.create(name)
                for name in self._NEUTRALISE}

    def test_every_supported_os_gets_an_extractor(self):
        for os_name, extractor in self._extractors().items():
            self.assertIsNotNone(extractor, os_name)

    def test_an_unsupported_os_gets_none(self):
        from scripts.coding_discovery_tools.coding_tool_factory import (
            GrokCliMCPConfigExtractorFactory,
        )
        self.assertIsNone(GrokCliMCPConfigExtractorFactory.create("Plan9"))

    def test_every_extractor_collects_globals_through_the_shared_reader(self):
        """That reader holds the containment and ``$GROK_HOME`` rules, so a
        platform reaching around it would quietly lose both."""
        found = [{"path": "/g", "mcpServers": [{"name": "s"}]}]
        for os_name, extractor in self._extractors().items():
            module = type(extractor).__module__
            attr, value = self._NEUTRALISE[os_name]
            with mock.patch(f"{module}.{attr}", return_value=value), \
                 mock.patch(f"{module}.collect_grok_global_mcp_configs",
                            return_value=found) as shared:
                self.assertEqual(found, extractor._extract_global_configs(), os_name)
                shared.assert_called_once()

    def test_every_extractor_reports_none_when_nothing_is_found(self):
        for os_name, extractor in self._extractors().items():
            with mock.patch.object(extractor, "_extract_global_configs", return_value=[]), \
                 mock.patch.object(extractor, "_extract_project_level_configs", return_value=[]):
                self.assertIsNone(extractor.extract_mcp_config(), os_name)

    def test_the_boundary_uses_the_normalisation_the_check_compares_with(self):
        """``open_contained`` normcases the path it derives and compares it to the
        boundary with a plain prefix test. A boundary normalised any other way
        cannot match on a case-insensitive filesystem, so every read is refused
        and nothing is ever reported -- green everywhere it is not exercised."""
        from scripts.coding_discovery_tools import path_containment
        from scripts.coding_discovery_tools import toml_mcp_helpers
        self.assertIs(path_containment._real, toml_mcp_helpers._real_dir)


if __name__ == "__main__":
    unittest.main()
