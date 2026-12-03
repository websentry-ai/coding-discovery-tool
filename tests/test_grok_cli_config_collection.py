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

A cell switched off is read too, so a source the CLI ignores is not reported as
live. The cells resolve from the environment before the file, and both describe
the account the scan runs as, so that is honoured on a self-scan only. Each cell
stands alone: one rules walk collects two cells' files, told apart afterwards by
where each sits. Hooks come from this tool's own spec rather than Cursor's,
because the vendor lists only the two compat files among its sources.

Still uncovered, by design, and listed so the gap is not mistaken for coverage:
the native ``skills/``, ``plugins/``, ``agents/``, ``workflows/``, ``hooks/`` and
``trusted_folders.toml``; Cursor's skills, which it does borrow but which no
extractor on that branch reads; the ``sessions`` cell, which has no scanner
consumer at either end; the ``[compat.claude]`` and ``[compat.codex]`` tables;
and the native ``[permission]`` table, so this tool's own permission posture is
still unknown.
"""
import builtins
import contextlib
import os
import platform
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools import ai_tools_discovery as mod  # noqa: E402
from scripts.coding_discovery_tools.agent_host_identity import (  # noqa: E402
    GROK_CLI_TOOL_NAME,
    grok_config_dir,
)
from scripts.coding_discovery_tools.hooks_extractor import hook_files_for  # noqa: E402
from scripts.coding_discovery_tools.project_dir_index import clear_cache  # noqa: E402
from scripts.coding_discovery_tools import toml_mcp_helpers as toml_mod  # noqa: E402
from scripts.coding_discovery_tools import utils as utils_mod  # noqa: E402
from scripts.coding_discovery_tools.toml_mcp_helpers import (  # noqa: E402
    collect_grok_global_mcp_configs,
    read_codex_toml_mcp_config,
    extract_grok_mcp_from_dir,
    grok_disabled_cursor_cells,
    read_grok_toml_mcp_config,
    walk_for_grok_toml_mcp_configs,
)


#: Discovery bundles ``tomli`` for the versions without ``tomllib``, so a cell is
#: honoured on every interpreter ``install.sh`` may pick -- including the 3.9 that
#: is still ``python3`` on macOS. Asserted unconditionally for that reason.


#: Windows has neither ``os.geteuid`` nor ``pwd``, so the POSIX half of the
#: privilege gate cannot be exercised there -- the same marker the rest of the
#: suite uses for POSIX-only behaviour. The six POSIX legs of CI still run them.
POSIX_ONLY = unittest.skipIf(os.name == "nt", "no euid or pwd on Windows")


def cells_off(*cells):
    """The cells a scan on this interpreter withholds, for a config turning
    ``cells`` off."""
    return set(cells)


class TheSwitchedCliIsItsOwnProductNotARenamedOne(unittest.TestCase):
    """It borrows Cursor's files; it is not Cursor under another name. So it
    keeps its own routing name and is dispatched on its identity instead, and
    every artifact path that asks "which product is this" gets the true answer.
    What it does collect is asserted through the real dispatch below."""

    def test_it_keeps_its_own_name(self):
        for name in ("Grok CLI", "grok cli", "GROK CLI", "Grok Cli"):
            self.assertEqual("grok cli", mod._routing_name({"name": name}), name)

    def test_an_unswitched_device_is_untouched(self):
        self.assertEqual("cursor cli", mod._routing_name({"name": "Cursor CLI"}))

    def test_the_rebrands_still_route(self):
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
        # Every cell on, stated rather than inherited: the real gate would read
        # the developer's own ``~/.grok`` and ``GROK_CURSOR_*``, and a machine
        # that turns a cell off would fail a test about routing.
        with mock.patch.object(mod, "grok_cursor_cells_off_for_this_scan",
                               return_value=set()):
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
        # The module's own normalisation, which is what production passes: a
        # boundary normalised any other way never matches on Windows, and this
        # assertion would then hold for the wrong reason.
        root = toml_mod._real_dir(self.home / ".grok")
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
        # This path reports to Sentry, and a test must not send a real event.
        sentry = mock.patch.object(utils_mod, "_SENTRY_DSN", "")
        sentry.start()
        self.addCleanup(sentry.stop)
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

    #: The gate in ``main``, which a unit test cannot call. Read from source so
    #: these cases are answered by the shipped rule rather than a copy of it.
    PLAN_NAMES = ("cursor", "cursor cli")

    def setUp(self):
        import ast
        src = Path(mod.__file__).read_text(encoding="utf-8")
        fn = next(node for node in ast.walk(ast.parse(src))
                  if isinstance(node, ast.FunctionDef) and node.name == "main")
        self.main_src = "\n".join(src.split("\n")[fn.lineno - 1:fn.end_lineno])

    def _gets_a_plan(self, tool):
        return mod._routing_name(tool) in self.PLAN_NAMES

    def test_the_gate_in_main_is_the_one_these_cases_are_judged_by(self):
        self.assertIn('_routing_name(tool) in ("cursor", "cursor cli")',
                      self.main_src,
                      "main's plan gate changed; these cases no longer describe it")

    def test_the_grok_cli_is_not_given_a_plan(self):
        """It does not route to Cursor, so it cannot pick the plan up: a fresh
        install has no Cursor account at all."""
        for name in ("Grok CLI", "grok cli", "GROK CLI", "Grok Cli"):
            self.assertFalse(self._gets_a_plan({"name": name}), name)

    def test_the_editor_keeps_its_plan_under_either_brand(self):
        self.assertTrue(self._gets_a_plan({"name": "Cursor"}))
        self.assertTrue(self._gets_a_plan({"name": "Grok Build"}))

    def test_an_unswitched_cursor_cli_keeps_its_plan(self):
        self.assertTrue(self._gets_a_plan({"name": "Cursor CLI"}))

    def test_a_tool_with_no_name_is_not_given_a_plan(self):
        self.assertFalse(self._gets_a_plan({}))
        self.assertFalse(self._gets_a_plan({"name": None}))

    def test_an_unrelated_tool_is_unaffected(self):
        for name in ("Claude Code", "Devin Desktop", "Codex"):
            self.assertFalse(self._gets_a_plan({"name": name}), name)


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


class APrivilegedScanStillReadsItsOwnRelocation(unittest.TestCase):
    """``$GROK_HOME`` describes the account the process runs as.

    Ignoring it whenever the process is privileged cost a root or MDM scan the
    config of the very account running it, while protecting nothing: the variable
    is only ever applied to that account's own home, and a user cannot set the
    environment of a root process. Root relocating root's own Grok home is the
    same statement any other user makes.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "scanner"
        (self.home / "mygrok").mkdir(parents=True)
        (self.home / ".grok").mkdir()
        self.addCleanup(self.tmp.cleanup)

    def _as(self, euid, passwd_home):
        """Run with a real passwd lookup, faked, on the POSIX branch.

        The branch is pinned because the suite runs on Windows too, where there
        is no ``geteuid`` and no ``pwd`` module to answer with.
        """
        fake_pwd = mock.Mock()
        fake_pwd.getpwuid.return_value = mock.Mock(pw_dir=str(passwd_home))
        return [
            mock.patch.object(utils_mod.platform, "system", return_value="Darwin"),
            mock.patch.object(utils_mod.os, "geteuid", return_value=euid, create=True),
            mock.patch.object(utils_mod, "pwd", fake_pwd),
        ]

    def _config_dir(self, euid, passwd_home, environ):
        patches = self._as(euid, passwd_home)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.dict(os.environ, environ, clear=True):
            return grok_config_dir(self.home)

    def test_root_scanning_its_own_home_reads_the_relocation(self):
        got = self._config_dir(0, self.home, {"GROK_HOME": str(self.home / "mygrok")})
        self.assertEqual(self.home / "mygrok", got)

    def test_an_unprivileged_self_scan_still_reads_it(self):
        got = self._config_dir(501, self.home, {"GROK_HOME": str(self.home / "mygrok")})
        self.assertEqual(self.home / "mygrok", got)

    def test_the_scanners_relocation_is_not_applied_to_another_home(self):
        """The rule that does the protecting, and it is not about privilege."""
        other = Path(self.tmp.name) / "someone-else"
        (other / ".grok").mkdir(parents=True)
        patches = self._as(0, self.home)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with mock.patch.dict(os.environ, {"GROK_HOME": str(self.home / "mygrok")}, clear=True):
            self.assertEqual(other / ".grok", grok_config_dir(other))

    def test_with_no_relocation_the_default_root_is_used(self):
        got = self._config_dir(0, self.home, {})
        self.assertEqual(self.home / ".grok", got)


class TurnedOffCursorCompatCellsAreNotReportedAsLive(unittest.TestCase):
    """A ``[compat.cursor]`` cell set to ``false`` stops the CLI reading that
    source, so collecting it anyway reports an artifact the tool ignores.

    Decided by the config file alone. The ``GROK_CURSOR_*_ENABLED`` variables
    outrank it for the CLI, but in the shell the developer runs the CLI from --
    not in this scan's process, so ours say nothing about what the CLI reads.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "alice"
        self.grok = self.home / ".grok"
        self.grok.mkdir(parents=True)
        self.addCleanup(self.tmp.cleanup)

    def _write(self, body):
        (self.grok / "config.toml").write_text(body, encoding="utf-8")

    def _disabled(self, environ=None):
        return grok_disabled_cursor_cells(self.home, environ or {})

    def test_a_cell_set_to_false_in_the_config_is_off(self):
        self._write("[compat.cursor]\nmcps = false\n")
        self.assertEqual(cells_off("mcps"), self._disabled())

    def test_the_cells_left_alone_stay_on(self):
        self._write("[compat.cursor]\nmcps = false\nrules = true\n")
        self.assertNotIn("rules", self._disabled())

    def test_every_cell_defaults_on(self):
        self._write("[compat.cursor]\n")
        self.assertEqual(set(), self._disabled())

    def test_a_device_with_no_config_has_every_cell_on(self):
        self.assertEqual(set(), self._disabled())

    def test_another_vendors_table_is_not_read_as_cursors(self):
        self._write("[compat.claude]\nmcps = false\n")
        self.assertEqual(set(), self._disabled())

    def test_a_scan_variable_cannot_turn_a_cell_off(self):
        """Ours is not the shell the CLI runs in, so it proves nothing about it.

        Honouring it would let a variable exported for one scan drop hooks the
        CLI really runs, and nothing else would report them on a switched device.
        """
        self.assertEqual(
            set(), self._disabled({"GROK_CURSOR_RULES_ENABLED": "false"})
        )

    def test_a_scan_variable_cannot_override_the_file(self):
        self._write("[compat.cursor]\nmcps = false\n")
        self.assertEqual(
            cells_off("mcps"), self._disabled({"GROK_CURSOR_MCPS_ENABLED": "true"})
        )

    def test_no_variable_value_changes_the_answer(self):
        self._write("[compat.cursor]\nmcps = false\n")
        for value in ("true", "false", "0", "off", "sometimes", ""):
            self.assertEqual(
                cells_off("mcps"), self._disabled({"GROK_CURSOR_MCPS_ENABLED": value}), value
            )

    def test_a_malformed_config_leaves_every_cell_on(self):
        self._write("[compat.cursor\nmcps = false\n")
        self.assertEqual(set(), self._disabled())

    def test_servers_and_cells_are_read_from_the_same_file(self):
        self._write("[compat.cursor]\nmcps = false\n\n[mcp_servers.own]\ncommand = \"x\"\n")
        self.assertEqual(cells_off("mcps"), self._disabled())
        config = read_grok_toml_mcp_config(
            self.grok / "config.toml", toml_mod._real_dir(self.grok)
        )
        self.assertEqual(["own"], [s["name"] for s in config["mcpServers"]])

    def test_a_config_outside_the_home_is_not_consulted(self):
        """The same containment the server read enforces, for the same reason."""
        outside = Path(self.tmp.name) / "elsewhere"
        outside.mkdir()
        (outside / "config.toml").write_text("[compat.cursor]\nmcps = false\n", encoding="utf-8")
        self.assertEqual(
            set(), grok_disabled_cursor_cells(self.home, {"GROK_HOME": str(outside)})
        )


class OnlyTheCellsOwnSourcesAreWithheld(unittest.TestCase):
    """What the dispatch drops for each turned-off cell.

    The rules walk collects two cells' files at once -- the ``rules``
    directories and the legacy ``.cursorrules`` under one cell, a loose ``.mdc``
    straight inside ``.cursor/`` under ``agents`` -- and the vendor keeps those
    independent. So they are told apart by where each file sits, and turning one
    off leaves the other's files reported.
    """

    TEAM = "/repo/.cursor/rules/team.mdc"
    NOTES = "/repo/.cursor/notes.mdc"
    LEGACY = "/repo/.cursorrules"

    def _rules(self):
        return [{"project_root": "/repo", "rules": [{"file_path": self.TEAM},
                                                    {"file_path": self.NOTES},
                                                    {"file_path": self.LEGACY}]}]

    def _dispatch(self, tool_name, disabled, self_scan=True):
        d = object.__new__(mod.AIToolsDetector)
        d._cursor_cli_rules_extractor = mock.Mock(name="rules")
        d._cursor_cli_mcp_extractor = mock.Mock(name="mcp")
        d._cursor_cli_settings_extractor = None
        d.extract_all_cursor_cli_rules = mock.Mock(side_effect=self._rules)
        d._grok_cli_mcp_extractor = None
        seen = {}

        def fake_process(tool, rules_ex, mcp_ex, rules_func, **kw):
            seen["rules_extractor"], seen["mcp"] = rules_ex, mcp_ex
            seen["reason"] = kw.get("mcp_absent_reason")
            seen["files"] = [rule["file_path"]
                             for project in rules_func() or []
                             for rule in project["rules"]]
            return {}

        d._process_tool_with_rules_and_mcp = fake_process
        cells = mock.Mock(return_value=set(disabled) if self_scan else set())
        with mock.patch.object(mod, "grok_cursor_cells_off_for_this_scan", cells):
            d._process_single_tool_raw(
                {"name": tool_name, "version": "2.0.7", "install_path": "/x"}
            )
        return d, seen, cells

    def test_with_every_cell_on_every_source_is_collected(self):
        d, seen, _ = self._dispatch("Grok CLI", set())
        self.assertEqual([self.TEAM, self.NOTES, self.LEGACY], seen["files"])
        self.assertIs(d._cursor_cli_mcp_extractor, seen["mcp"])

    def test_mcps_off_withholds_the_cursor_mcp_servers_only(self):
        _, seen, _ = self._dispatch("Grok CLI", {"mcps"})
        self.assertIsNone(seen["mcp"])
        self.assertEqual([self.TEAM, self.NOTES, self.LEGACY], seen["files"])

    def test_a_cell_that_dropped_the_extractor_says_so(self):
        _, seen, _ = self._dispatch("Grok CLI", {"mcps"})
        self.assertIn("mcps", seen["reason"])

    def test_nothing_is_claimed_when_the_cell_left_it_alone(self):
        _, seen, _ = self._dispatch("Grok CLI", set())
        self.assertIsNone(seen["reason"])

    def test_rules_off_drops_the_rule_directories_and_the_legacy_file(self):
        _, seen, _ = self._dispatch("Grok CLI", {"rules"})
        self.assertEqual([self.NOTES], seen["files"])

    def test_agents_off_drops_only_the_named_instruction_file(self):
        _, seen, _ = self._dispatch("Grok CLI", {"agents"})
        self.assertEqual([self.TEAM, self.LEGACY], seen["files"])

    def test_both_cells_off_drops_the_whole_walk(self):
        _, seen, _ = self._dispatch("Grok CLI", {"rules", "agents"})
        self.assertEqual([], seen["files"])

    def test_a_cell_being_off_does_not_cost_the_mcp_servers(self):
        d, seen, _ = self._dispatch("Grok CLI", {"rules", "agents"})
        self.assertIs(d._cursor_cli_mcp_extractor, seen["mcp"])

    def test_a_scan_of_someone_elses_homes_reads_no_cells_at_all(self):
        """One home's table cannot speak for the others a privileged scan walks,
        and the variables describe only the scanning account."""
        d, seen, _ = self._dispatch(
            "Grok CLI", {"mcps", "rules", "agents"}, self_scan=False
        )
        self.assertEqual([self.TEAM, self.NOTES, self.LEGACY], seen["files"])
        self.assertIs(d._cursor_cli_mcp_extractor, seen["mcp"])

    def test_an_unswitched_cursor_cli_is_never_gated(self):
        """The cells govern what the Grok CLI borrows. Cursor reads its own
        files whatever another tool's config says about them."""
        d, seen, cells = self._dispatch("Cursor CLI", {"mcps", "rules", "agents"})
        cells.assert_not_called()
        self.assertEqual([self.TEAM, self.NOTES, self.LEGACY], seen["files"])
        self.assertIs(d._cursor_cli_mcp_extractor, seen["mcp"])

    def test_a_host_that_cannot_name_a_home_reports_both_sources(self):
        """Failing open: a source we cannot prove is off stays reported, and a
        device with no resolvable home still gets a report at all."""
        d = object.__new__(mod.AIToolsDetector)
        d._cursor_cli_rules_extractor = mock.Mock(name="rules")
        d._cursor_cli_mcp_extractor = mock.Mock(name="mcp")
        d._cursor_cli_settings_extractor = None
        d.extract_all_cursor_cli_rules = mock.Mock(side_effect=self._rules)
        d._grok_cli_mcp_extractor = None
        seen = {}

        def fake_process(tool, rules_ex, mcp_ex, rules_func, **kw):
            seen["rules_extractor"], seen["mcp"] = rules_ex, mcp_ex
            seen["files"] = [rule["file_path"]
                             for project in rules_func() or []
                             for rule in project["rules"]]
            return {}

        d._process_tool_with_rules_and_mcp = fake_process
        with mock.patch.object(toml_mod, "_is_scanning_users_own_home",
                               side_effect=RuntimeError("no home")):
            d._process_single_tool_raw({"name": "Grok CLI", "version": "2.0.7"})
        self.assertEqual([self.TEAM, self.NOTES, self.LEGACY], seen["files"])
        self.assertIs(d._cursor_cli_mcp_extractor, seen["mcp"])


class ACollectedRuleFileNamesItsOwnCell(unittest.TestCase):
    """The classifier the filter leans on, stated for each shape the walk yields."""

    def test_a_rules_directory_file_belongs_to_the_rules_cell(self):
        for path in ("/h/.cursor/rules/a.mdc", "/repo/.cursor/rules/deep.mdc"):
            self.assertEqual("rules", mod._cursor_rule_cell(path), path)

    def test_the_legacy_single_file_belongs_to_the_rules_cell(self):
        self.assertEqual("rules", mod._cursor_rule_cell("/repo/.cursorrules"))

    def test_a_loose_file_in_the_cursor_dir_is_a_named_instruction_file(self):
        self.assertEqual("agents", mod._cursor_rule_cell("/h/.cursor/notes.mdc"))

    def test_a_missing_path_is_not_credited_to_the_rules_cell(self):
        """Dropping a file we cannot place would hide one the CLI still reads."""
        for value in (None, ""):
            self.assertEqual("agents", mod._cursor_rule_cell(value))


class TheNativeRootIsNotGatedByTheCompatCells(unittest.TestCase):
    """``[compat.cursor]`` governs what the CLI borrows from Cursor. Its own
    ``[mcp_servers]`` are not borrowed, so turning the Cursor source off leaves
    them reported."""

    def test_the_native_servers_survive_mcps_being_off(self):
        d = object.__new__(mod.AIToolsDetector)
        d._cursor_cli_rules_extractor = mock.Mock()
        d._cursor_cli_mcp_extractor = mock.Mock()
        d._cursor_cli_settings_extractor = None
        d.extract_all_cursor_cli_rules = mock.Mock()
        d._grok_cli_mcp_extractor = mock.Mock()
        d._grok_cli_mcp_extractor.extract_mcp_config.return_value = {
            "projects": [{"path": "/n", "mcpServers": [{"name": "native"}]}]
        }
        d._process_tool_with_rules_and_mcp = lambda *a, **k: {}
        with mock.patch.object(mod, "grok_cursor_cells_off_for_this_scan",
                               return_value={"mcps"}):
            result = d._process_single_tool_raw({"name": "Grok CLI", "version": "2.0.7"})
        names = {s.get("name")
                 for project in result.get("projects", [])
                 for s in project.get("mcpServers", [])}
        self.assertEqual({"native"}, names)


class ACellIsHonouredOnEveryInterpreter(unittest.TestCase):
    """A cell can only ever withhold a source, so the reader behind it has to be
    able to tell a valid document from a broken one.

    The CLI itself refuses to start when a strict parser rejects its config, so
    nothing it would read is live then -- but it reads everything by default once
    the file is fixed, and an inventory that dropped a source meanwhile hides a
    file nothing else reports. The regex reader the MCP tables fall back to
    cannot make that distinction, so it yields no cells at all.

    Each expectation below was taken from ``grok mcp list --json`` on a real
    2.0.9 install, not derived from the vendor's prose.
    """

    BODY = "[compat.cursor]\nrules = false\nmcps = true\n"
    CELLS = {"rules": False, "mcps": True}

    @staticmethod
    def _without_tomllib():
        """Force the pre-3.11 path, so this runs on 3.11 and later too."""
        real_import = builtins.__import__

        def no_tomllib(name, *a, **kw):
            if name == "tomllib":
                raise ImportError("forced")
            return real_import(name, *a, **kw)

        return mock.patch.object(builtins, "__import__", no_tomllib)

    def test_the_bundled_parser_reads_the_cells_without_tomllib(self):
        """``install.sh`` takes any ``python3``, and on macOS that is still 3.9.

        Reading the table only where ``tomllib`` exists left the whole setting
        inert on the interpreter most devices actually run, reporting as live
        every source the device had switched off.
        """
        for body, cells in ((self.BODY, self.CELLS),
                            ("[compat.cursor]\nhooks = false\n", {"hooks": False}),
                            ("[compat.cursor] # team policy\nhooks = false\n",
                             {"hooks": False}),
                            ("[compat.cursor]\nhooks = false\n".replace("\n", "\r\n"),
                             {"hooks": False}),
                            ("\ufeff[compat.cursor]\nhooks = false\n", {"hooks": False})):
            with self._without_tomllib():
                self.assertEqual(cells, toml_mod._compat_cursor_cells(body), body)

    def test_the_bundled_parser_is_as_strict_as_tomllib(self):
        """A cell withholds a source, so the fallback must reject what the CLI
        rejects -- otherwise 3.9 drops a file a typo only looks like it disabled."""
        for body in ("[compat.cursor]\nmcps = False\n",
                     "[compat.cursor]\nmcps = false\n[[[oops\n"):
            with self._without_tomllib():
                self.assertEqual({}, toml_mod._compat_cursor_cells(body), body)

    def test_a_lowercase_false_disables_the_cell(self):
        self.assertEqual(self.CELLS, toml_mod._compat_cursor_cells(self.BODY))

    def test_the_table_is_read_through_a_comment_a_bom_and_crlf(self):
        for body in ("[compat.cursor] # borrow from cursor\nrules = false\nmcps = true\n",
                     "\ufeff" + self.BODY,
                     self.BODY.replace("\n", "\r\n")):
            self.assertEqual(self.CELLS,
                             toml_mod._compat_cursor_cells(body), body)

    def test_an_invalid_boolean_withholds_nothing(self):
        """``False`` is not a TOML boolean. The real CLI answers this file with
        "invalid boolean, expected `false`" and will not start, so every source
        it would read stays reported rather than being dropped by a typo."""
        self.assertEqual({}, toml_mod._compat_cursor_cells("[compat.cursor]\nmcps = False\n"))

    def test_a_malformed_document_withholds_nothing(self):
        self.assertEqual(
            {}, toml_mod._compat_cursor_cells("[compat.cursor]\nmcps = false\n[[[oops\n"))

    def test_the_nested_table_form_is_honoured(self):
        """``[compat]`` with an inline ``cursor`` table is the same setting, and
        the real CLI drops the Cursor source for it."""
        self.assertEqual(
            {"mcps": False},
            toml_mod._compat_cursor_cells("[compat]\ncursor = { mcps = false }\n"))

    def test_only_a_boolean_false_disables_a_cell(self):
        """A string or a number is not the vendor's type, and the real CLI keeps
        the Cursor source live for both."""
        for body in ('[compat.cursor]\nmcps = "false"\n', "[compat.cursor]\nmcps = 0\n"):
            self.assertEqual(
                set(),
                {cell for cell, value in toml_mod._compat_cursor_cells(body).items()
                 if value is False},
                body)

    def test_a_commented_server_header_is_still_a_server(self):
        """The MCP tables keep their regex reader: there it only ever adds a
        server, never drops one, and a commented header lost a whole server for
        Codex on the versions without ``tomllib``."""
        with self._without_tomllib():
            servers = toml_mod.parse_toml_mcp_servers(
                '[mcp_servers.own] # the one we use\ncommand = "x"\n'
            )
        self.assertEqual(["own"], sorted(servers or {}))

    def test_a_parsed_document_without_the_table_yields_no_cells(self):
        """The traversal, independent of which parser produced the document."""
        for document in ({}, {"compat": None}, {"compat": {"claude": {"mcps": False}}},
                         {"compat": {"cursor": "yes"}}):
            fake = mock.Mock()
            fake.loads.return_value = document
            fake.TOMLDecodeError = ValueError
            with mock.patch.object(toml_mod, "_toml", fake):
                self.assertEqual({}, toml_mod._compat_cursor_cells("irrelevant"))

    def test_a_parsed_document_with_the_table_yields_its_cells(self):
        fake = mock.Mock()
        fake.loads.return_value = {"compat": {"cursor": {"mcps": False}}}
        fake.TOMLDecodeError = ValueError
        with mock.patch.object(toml_mod, "_toml", fake):
            self.assertEqual({"mcps": False}, toml_mod._compat_cursor_cells("irrelevant"))


class CursorHooksFollowTheirOwnCell(unittest.TestCase):
    """The routing makes this tool collect Cursor's hooks, so the ``hooks`` cell
    governs them too.

    The vendor's hook-source table lists exactly the two files this spec's user
    and project tiers name, both marked configurable, so the cell decides the
    whole pass for this tool rather than part of it.
    """

    HOOKS = {"/repo": [{"path": "/repo/.cursor/hooks.json"}]}

    def _merge(self, tool_name, disabled):
        d = object.__new__(mod.AIToolsDetector)
        d._canonical_augment_surface_by_config = {}
        d._canonical_vscode_copilot = ""
        tool = {"name": tool_name}
        tool_dict = {"projects": [{"path": "/repo", "rules": [], "skills": [],
                                   "mcpServers": []}]}
        with mock.patch.object(mod, "_scan_user_homes", return_value=[]), \
             mock.patch.object(mod, "extract_hooks", return_value=dict(self.HOOKS)), \
             mock.patch.object(mod, "grok_cursor_cells_off_for_this_scan",
                               return_value=set(disabled)):
            d._merge_hooks_into_projects(tool, tool_dict)
        return tool_dict["projects"][0].get("hooks")

    def test_hooks_off_withholds_the_cursor_hooks(self):
        self.assertIsNone(self._merge("Grok CLI", {"hooks"}))

    def test_hooks_on_reports_them(self):
        self.assertEqual(self.HOOKS["/repo"], self._merge("Grok CLI", set()))

    def test_another_cell_being_off_does_not_touch_the_hooks(self):
        self.assertEqual(self.HOOKS["/repo"], self._merge("Grok CLI", {"mcps", "rules"}))

    def test_an_unswitched_cursor_cli_keeps_its_hooks(self):
        self.assertEqual(self.HOOKS["/repo"], self._merge("Cursor CLI", {"hooks"}))

    def test_this_tool_reads_the_two_compat_files_and_no_policy_file(self):
        """Routing it to the Cursor CLI for artifacts also handed it Cursor's
        machine-wide policy file, which the vendor does not list among this
        tool's sources -- so a managed hook nobody runs under it was reported,
        and on a managed device it was the only hook the row carried."""
        user, project, managed = hook_files_for(GROK_CLI_TOOL_NAME.lower())
        self.assertEqual(([".cursor/hooks.json"], [".cursor/hooks.json"]), (user, project))
        self.assertEqual([], managed)

    def test_cursor_itself_keeps_its_policy_file(self):
        for name in ("cursor", "cursor cli"):
            self.assertTrue(hook_files_for(name)[2], name)


class AByteOrderMarkDoesNotEmptyAConfig(unittest.TestCase):
    """A BOM used to void the whole file, but only on some Python versions.

The strict parser rejects a document that starts with one, while the regex
    reader the MCP tables fall back to reads straight past it. So an editor on
    Windows could write a config that reported its servers through one reader and
    nothing at all through the other -- and an emptied ``[compat.cursor]`` table
    fails open, which would report the very sources a device had turned off.
    """

    BODY = '[compat.cursor]\nmcps = false\n\n[mcp_servers.own]\ncommand = "x"\n'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "alice"
        self.grok = self.home / ".grok"
        self.grok.mkdir(parents=True)
        (self.grok / "config.toml").write_text("\ufeff" + self.BODY, encoding="utf-8")
        self.addCleanup(self.tmp.cleanup)

    def test_the_native_servers_are_still_read(self):
        config = read_grok_toml_mcp_config(
            self.grok / "config.toml", toml_mod._real_dir(self.grok)
        )
        self.assertEqual(["own"], [srv["name"] for srv in config["mcpServers"]])

    def test_the_compat_cells_are_still_read(self):
        self.assertEqual(cells_off("mcps"), grok_disabled_cursor_cells(self.home, {}))

    def test_the_codex_reader_sharing_this_parser_is_fixed_too(self):
        """The same hole, in the reader this parser was written for: it decodes
        elsewhere, so the tolerance belongs to the parser rather than one read."""
        codex = self.home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text(
            "\ufeff[mcp_servers.theirs]\ncommand = \"y\"\n", encoding="utf-8")
        config = read_codex_toml_mcp_config(codex / "config.toml")
        self.assertEqual(["theirs"], [srv["name"] for srv in config["mcpServers"]])


class AnAbsentMcpExtractorIsExplainedCorrectly(unittest.TestCase):
    """The log must not blame the OS for a skip a setting asked for.

    Both reach the same branch with no extractor, and reading "not available for
    this OS" against a device whose own config turned the source off sends the
    next person looking for a platform bug that is not there.
    """

    def _log_for(self, reason):
        d = object.__new__(mod.AIToolsDetector)
        with self.assertLogs(mod.logger, level="INFO") as captured:
            d._process_tool_with_rules_and_mcp(
                {"name": "Grok CLI", "version": "2.0.7"},
                mock.Mock(name="rules"), None, lambda: [],
                mcp_absent_reason=reason,
            )
        return [line for line in captured.output if "MCP" in line or "mcps" in line]

    def test_the_cells_reason_is_reported(self):
        logged = "\n".join(
            self._log_for("reads no Cursor MCP servers: [compat.cursor] mcps is off"))
        self.assertIn("[compat.cursor] mcps is off", logged)
        self.assertNotIn("not available for this OS", logged)

    def test_without_a_reason_the_os_message_still_stands(self):
        self.assertIn("not available for this OS", "\n".join(self._log_for(None)))


class SplittingThePrivilegeGateChangedNothingForItsCallers(unittest.TestCase):
    """``_is_scanning_users_own_home`` was split so this branch could ask the
    narrower question, and 68 call sites still gate on the original.

    Every row below was taken from running both the pre-split and post-split
    function over the same inputs and diffing: a privilege gate that quietly
    relaxed on one platform would hand another user's home to a probe that is
    only safe on the scanner's own, and no existing test pins the pair.
    """

    HOME = Path("/Users/me")
    OTHER = Path("/Users/someone-else")

    @staticmethod
    def _posix(euid=501, passwd_home=None, raises=None):
        """Patches for a POSIX run; ``raises`` makes the passwd lookup fail."""
        home = passwd_home or SplittingThePrivilegeGateChangedNothingForItsCallers.HOME

        def getpwuid(_uid):
            if raises is not None:
                raise raises
            return type("P", (), {"pw_dir": str(home)})

        patches = [mock.patch.object(platform, "system", lambda: "Darwin"),
                   # Windows ``os`` has no ``geteuid``; the gate is being told to
                   # behave as POSIX, so the attribute has to be created there.
                   mock.patch.object(utils_mod.os, "geteuid", lambda: euid,
                                     create=True)]
        if utils_mod.pwd is not None:
            patches.append(mock.patch.object(utils_mod.pwd, "getpwuid", getpwuid))
        else:  # pragma: no cover - POSIX runners always have pwd
            patches.append(mock.patch.object(Path, "home", staticmethod(lambda: home)))
        return patches

    @staticmethod
    def _windows(elevated, own_home=None):
        home = own_home or SplittingThePrivilegeGateChangedNothingForItsCallers.HOME
        return [mock.patch.object(platform, "system", lambda: "Windows"),
                mock.patch.object(utils_mod, "_windows_process_is_elevated", lambda: elevated),
                mock.patch.object(Path, "home", staticmethod(lambda: home))]

    @contextlib.contextmanager
    def _patched(self, patches):
        """Each patch is registered for cleanup as it starts.

        Starting them in a bare loop and unwinding in ``finally`` leaks every
        patch before the one that fails: a ``platform.system`` patch that is
        never stopped makes the whole rest of the process answer for another OS.
        """
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def _gate(self, patches, user_home):
        with self._patched(patches):
            return utils_mod._is_scanning_users_own_home(user_home)

    @POSIX_ONLY
    def test_posix_own_home_unprivileged_is_the_only_true(self):
        self.assertIs(True, self._gate(self._posix(), self.HOME))
        self.assertIs(False, self._gate(self._posix(), self.OTHER))

    @POSIX_ONLY
    def test_posix_root_is_refused_for_every_home(self):
        for home in (self.HOME, self.OTHER):
            self.assertIs(False, self._gate(self._posix(euid=0), home), home)

    @POSIX_ONLY
    def test_posix_a_failed_passwd_lookup_fails_closed(self):
        for error in (KeyError("no such uid"), OSError("nss down")):
            self.assertIs(
                False, self._gate(self._posix(raises=error), self.HOME), error)

    @contextlib.contextmanager
    def _without_geteuid(self):
        """``geteuid`` genuinely absent. It has to be deleted rather than patched
        to None, because the gate asks whether the attribute exists -- and on a
        Windows runner it is absent to begin with, so there is nothing to put
        back."""
        missing = object()
        saved = getattr(utils_mod.os, "geteuid", missing)
        if saved is not missing:
            del utils_mod.os.geteuid
        try:
            yield
        finally:
            if saved is not missing:
                utils_mod.os.geteuid = saved

    @POSIX_ONLY
    def test_posix_without_geteuid_fails_closed(self):
        """A platform with no ``geteuid`` cannot be shown to be unprivileged."""
        with self._without_geteuid():
            with mock.patch.object(platform, "system", lambda: "Darwin"):
                self.assertIs(False, utils_mod._is_scanning_users_own_home(self.HOME))

    def test_windows_an_elevated_token_is_refused_for_every_home(self):
        for home in (self.HOME, self.OTHER):
            self.assertIs(False, self._gate(self._windows(True), home), home)

    def test_windows_unelevated_matches_only_its_own_home(self):
        self.assertIs(True, self._gate(self._windows(False), self.HOME))
        self.assertIs(False, self._gate(self._windows(False), self.OTHER))

    @POSIX_ONLY
    def test_posix_no_home_is_refused(self):
        self.assertIs(False, self._gate(self._posix(), None))

    def test_windows_no_home_is_refused(self):
        self.assertIs(False, self._gate(self._windows(False), None))

    @POSIX_ONLY
    def test_the_narrower_helper_answers_only_the_home_question(self):
        """The reason for the split: this one must stay true under root, because
        ``$GROK_HOME`` describes the account the process runs as whether or not
        it is privileged, and a privileged scan still has a config of its own."""
        with self._patched(self._posix(euid=0)):
            self.assertIs(True, utils_mod._is_own_passwd_home(self.HOME))
            self.assertIs(False, utils_mod._is_own_passwd_home(self.OTHER))

    @POSIX_ONLY
    def test_the_wider_gate_still_refuses_what_the_narrower_one_allows(self):
        """So no caller of the original silently inherited the relaxation."""
        with self._patched(self._posix(euid=0)):
            self.assertIs(True, utils_mod._is_own_passwd_home(self.HOME))
            self.assertIs(False, utils_mod._is_scanning_users_own_home(self.HOME))


class OnlyTheTwoRebrandedNamesAreRouted(unittest.TestCase):
    """Routing is keyed on the reported name, and five production call sites
    branch on the result -- the plan probe, the per-user permissions build, the
    hook pass, the Augment surface check and the dispatch itself.

    An alias added by accident would silently hand another tool Cursor's
    extractors at all five, so the whole map is pinned rather than its entries.
    """

    def test_a_rebranded_product_routes_to_the_files_it_still_reads(self):
        """One product renamed. Nothing else about it changes, which is why
        neither of these needs checking anywhere past this map."""
        self.assertEqual("cursor", mod._routing_name({"name": "Grok Build"}))
        self.assertEqual("windsurf", mod._routing_name({"name": "Devin Desktop"}))

    def test_the_switched_channel_is_not_in_the_map_at_all(self):
        """Not a rebrand: the same CLI on another channel, reading Cursor's files
        in addition to its own. Only half of it is Cursor's, so it is dispatched
        on its identity rather than renamed into Cursor by this map."""
        self.assertEqual("grok cli", mod._routing_name({"name": "Grok CLI"}))

    def test_every_other_tool_keeps_its_own_name(self):
        for name in ("Cursor", "Cursor CLI", "Codex", "Claude Code", "Augment",
                     "Grok Bot", "GitHub Copilot CLI", "Windsurf", "Junie"):
            self.assertEqual(name.lower(), mod._routing_name({"name": name}), name)

    def test_the_map_holds_nothing_else(self):
        self.assertEqual({"devin desktop", "grok build"},
                         set(mod._ROUTING_ALIASES))

    def test_a_bare_grok_is_not_the_cli(self):
        """``Grok Bot`` is a different product and must not inherit any of this."""
        for name in ("Grok", "Grok Bot", "grok"):
            self.assertEqual(name.lower(), mod._routing_name({"name": name}), name)
            self.assertFalse(mod._is_grok_cli({"name": name}), name)


class TheCellsGovernTheRuleFilesTheVendorSaysTheyDo(unittest.TestCase):
    """``rules`` owns ``rules/`` and ``.cursorrules``; ``agents`` owns the named
    instruction files loose in ``.cursor/``.

    Taken from the vendor's own cell comments, because one rules walk collects
    both cells' files and a file filed under the wrong cell is dropped by the
    wrong switch.
    """

    def test_a_file_in_a_rules_directory_belongs_to_the_rules_cell(self):
        for path in ("/Users/me/.cursor/rules/team.mdc",
                     "/repo/.cursor/rules/team.mdc"):
            self.assertEqual("rules", mod._cursor_rule_cell(path), path)

    def test_the_legacy_single_file_belongs_to_the_rules_cell(self):
        for path in ("/repo/.cursorrules", "/Users/me/.cursorrules"):
            self.assertEqual("rules", mod._cursor_rule_cell(path), path)

    def test_a_loose_file_in_the_cursor_directory_is_an_agent(self):
        for path in ("/Users/me/.cursor/notes.mdc", "/repo/.cursor/AGENT.mdc"):
            self.assertEqual("agents", mod._cursor_rule_cell(path), path)

    def test_a_missing_path_still_answers(self):
        """The rules walk can hand over a record with no path, and a raised
        exception there would cost the whole tool its rules."""
        for path in (None, "", "rule.mdc"):
            self.assertIn(mod._cursor_rule_cell(path), ("rules", "agents"))


class TheSharedTomlParserKeepsCodexsShapes(unittest.TestCase):
    """Codex is this parser's original consumer, and the header pattern changed.

    Every shape below was parsed with the pre-change parser and the new one and
    compared: only the two marked fixes differ, and both go from "lost the whole
    server" to "read it". The table is pinned so a later regex change cannot
    quietly drop one.
    """

    CASES = {
        "plain": '[mcp_servers.a]\ncommand = "x"\n',
        "commented header": '[mcp_servers.a] # note\ncommand = "x"\n',
        "blank line after header": '[mcp_servers.a]\n\ncommand = "x"\n',
        "trailing spaces": '[mcp_servers.a]   \ncommand = "x"\n',
        "crlf": '[mcp_servers.a]\r\ncommand = "x"\r\n',
        "byte order mark": '\ufeff[mcp_servers.a]\ncommand = "x"\n',
        "camel case table": '[mcpServers.a]\ncommand = "x"\n',
    }

    def test_every_shape_yields_the_one_server(self):
        for label, body in self.CASES.items():
            servers = toml_mod.parse_toml_mcp_servers(body)
            self.assertEqual(["a"], sorted(servers or {}), label)
            self.assertEqual("x", servers["a"].get("command"), label)

    def test_a_blank_line_does_not_split_a_table(self):
        servers = toml_mod.parse_toml_mcp_servers(
            '[mcp_servers.a]\n\n\ncommand = "x"\nargs = ["p"]\n')
        self.assertEqual(["p"], servers["a"].get("args"))

    def test_a_blank_line_before_the_next_table_keeps_both(self):
        servers = toml_mod.parse_toml_mcp_servers(
            '[mcp_servers.a]\ncommand = "x"\n\n\n[mcp_servers.b]\ncommand = "y"\n')
        self.assertEqual(["a", "b"], sorted(servers or {}))

    def test_a_nested_subtable_is_still_dropped(self):
        """It would otherwise surface as a server of its own and carry headers."""
        servers = toml_mod.parse_toml_mcp_servers(
            '[mcp_servers.a]\ncommand = "x"\n[mcp_servers.a.http_headers]\nAuth = "s"\n')
        self.assertEqual(["a"], sorted(servers or {}))

    def test_the_same_servers_are_found_with_and_without_a_strict_parser(self):
        """The two readers may type a value differently, but they must never
        disagree about which servers exist."""
        real_import = builtins.__import__

        def no_tomllib(name, *a, **kw):
            if name == "tomllib":
                raise ImportError("forced")
            return real_import(name, *a, **kw)

        for label, body in self.CASES.items():
            strict = sorted(toml_mod.parse_toml_mcp_servers(body) or {})
            with mock.patch.object(builtins, "__import__", no_tomllib):
                loose = sorted(toml_mod.parse_toml_mcp_servers(body) or {})
            self.assertEqual(strict, loose, label)


if __name__ == "__main__":
    unittest.main()
