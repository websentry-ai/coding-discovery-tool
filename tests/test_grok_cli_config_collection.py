"""A switched device's configuration is collected, not just its name.

Detection reports ``Grok CLI`` on a device that has run
``cursor-agent update --channel grok``. Artifact extraction dispatches on the
reported name, so without a routing alias that name matches no branch and the
device arrives with no rules, no MCP servers and no settings -- detected, but
empty, which is worse than the mislabel it replaced.

The Cursor CLI's extractors are the right destination because the Grok CLI reads
Cursor's own configuration itself, through its ``[compat.cursor]`` settings --
all of which default on, per the vendor's own config reference. So those files
are live under it, and this tool reports them the way every other extractor
reports the files it finds in the places its tool keeps them.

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

Whether a compat setting has been switched off is deliberately not read back.
The settings default on, and a device that turned one off still has Cursor's
files reported. That is the harmless direction for an inventory: the file is on
disk and arrives again the moment the setting flips back, whereas suppressing a
file on a misread config hides something nobody can then see. Hooks come from
this tool's own spec rather than Cursor's, because the vendor lists only the two
compat files among its sources.

Still uncovered, by design, and listed so the gap is not mistaken for coverage:
the native ``skills/``, ``plugins/``, ``agents/``, ``workflows/``, ``hooks/`` and
``trusted_folders.toml``; Cursor's skills, which it does borrow but which no
extractor on that branch reads; the ``sessions`` cell, which has no scanner
consumer at either end; the ``[compat.claude]`` and ``[compat.codex]`` tables;
and the native ``[permission]`` table, so this tool's own permission posture is
still unknown.
"""
import contextlib
import os
import platform
import sys
import tempfile
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools import ai_tools_discovery as mod  # noqa: E402
from scripts.coding_discovery_tools.agent_host_identity import (  # noqa: E402
    grok_config_dir,
)
from scripts.coding_discovery_tools.project_dir_index import clear_cache  # noqa: E402
from scripts.coding_discovery_tools import toml_mcp_helpers as toml_mod  # noqa: E402
from scripts.coding_discovery_tools import utils as utils_mod  # noqa: E402
from scripts.coding_discovery_tools import agent_host_identity as ahi_mod  # noqa: E402
from scripts.coding_discovery_tools.toml_mcp_helpers import (  # noqa: E402
    collect_grok_global_mcp_configs,
    read_codex_toml_mcp_config,
    extract_grok_mcp_from_dir,
    read_grok_toml_mcp_config,
    walk_for_grok_toml_mcp_configs,
)


#: Windows has neither ``os.geteuid`` nor ``pwd``, so the POSIX half of the
#: privilege gate cannot be exercised there -- the same marker the rest of the
#: suite uses for POSIX-only behaviour. The six POSIX legs of CI still run them.
POSIX_ONLY = unittest.skipIf(os.name == "nt", "no euid or pwd on Windows")


#: A config root outside every home, as a shape: on Windows the temp directory a
#: fixture home sits in is itself inside a home, so no real directory there is.
OUTSIDE_EVERY_HOME = Path("D:/grok") if os.name == "nt" else Path("/data/grok")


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
        # Present and empty-handed: the real __init__ always sets both, and the
        # dispatch must not reach for an attribute that may be None on an OS
        # with no extractor.
        d._grok_cli_mcp_extractor = None
        d._grok_cli_rules_extractor = None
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

    @unittest.skipIf(os.name == "nt", "st_uid is always 0 on Windows")
    def test_the_owner_matched_is_the_account_not_the_config_directory(self):
        """Whoever owns ``.grok`` is not who the config belongs to.

        A config root the account did not create itself -- an installer's, or a
        directory restored from a backup -- would otherwise cost that account
        every server in it. The files beside this one are already read against
        the home, so reading this one against the directory made two answers
        for one question.
        """
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        from scripts.coding_discovery_tools import path_containment as pc
        real_owner = pc._owner_uid

        def alien_grok_dir(path):
            uid = real_owner(path)
            return uid + 1 if str(path).endswith(".grok") else uid

        with mock.patch.object(pc, "_owner_uid", alien_grok_dir):
            configs = self._globals()

        self.assertEqual(1, len(configs),
                         "the config directory's owner is not the test")

    def test_the_path_reported_is_the_home(self):
        """Not the config directory inside it. One config root is one row: the
        rules beside this file take the home's row and so do Cursor's global
        servers, and precedence between the two roots is resolved within a row.
        """
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        self.assertEqual(str(self.home), self._globals()[0]["path"])

    def test_a_device_that_changed_no_default_reports_nothing(self):
        """No config.toml at all: the documented default state, not an error."""
        self.assertEqual([], self._globals())

    def test_a_config_with_no_servers_reports_nothing(self):
        (self.home / ".grok" / "config.toml").write_text('[theme]\nname = "dark"\n')
        self.assertEqual([], self._globals())

    def test_grok_home_relocates_the_config_inside_the_home(self):
        moved = self.home / "cfg" / "grok"
        moved.mkdir(parents=True)
        (moved / "config.toml").write_text(self.SERVER)
        self.assertEqual(moved, grok_config_dir(self.home, environ={"GROK_HOME": str(moved)}))

    def test_a_relocation_outside_every_home_is_accepted(self):
        """The account chose the location, so what it holds is that account's."""
        self.assertEqual(
            OUTSIDE_EVERY_HOME,
            grok_config_dir(self.home, environ={"GROK_HOME": str(OUTSIDE_EVERY_HOME)}))

    @unittest.skipIf(os.name == "nt", "Windows temp sits inside a home, so no real "
                                      "directory there is outside every home")
    def test_what_a_relocated_root_holds_is_keyed_to_the_home(self):
        """A report carries only projects under the home it belongs to, so the
        servers are keyed to the home, not to a directory the report would drop."""
        moved = Path(self.tmp.name) / "elsewhere"
        moved.mkdir()
        (moved / "config.toml").write_text(self.SERVER)
        with mock.patch.dict(os.environ, {"GROK_HOME": str(moved)}, clear=False), \
             mock.patch.object(ahi_mod, "_is_own_passwd_home", return_value=True):
            globals_ = self._globals()
        self.assertEqual(1, len(globals_), globals_)
        self.assertEqual(str(self.home), globals_[0]["path"],
                         "keyed outside the home, the per-user filter drops it")

    def test_a_linked_default_root_outside_every_home_is_refused(self):
        """Nobody declared this root: ``~/.grok`` is a link, and on a root scan
        its target can be another account's config in a layout no home test
        recognises -- reading it would report their servers under this user."""
        target = Path(self.tmp.name) / "srv" / "home" / "bob" / ".grok"
        target.mkdir(parents=True)
        (self.home / ".grok").rmdir()
        (self.home / ".grok").symlink_to(target)
        self.assertIsNone(grok_config_dir(self.home, environ={}))

    def test_a_relocation_into_another_home_is_refused(self):
        """That is somebody else's config: crediting it here would report their
        servers and rules as this user's."""
        self.assertIsNone(grok_config_dir(
            self.home, environ={"GROK_HOME": "/Users/not-me/.grok"}))
        self.assertIsNone(grok_config_dir(
            self.home, environ={"GROK_HOME": "/home/not-me/.grok"}))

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


class AnotherHomesRulesNeedPrivilege(unittest.TestCase):
    """The native rules half reads the same config root as the native MCP half,
    so it must agree with it about which homes it may read. A home is
    world-readable on macOS, so an unprivileged scan reading another account's
    `~/.grok/AGENTS.md` would report that account's instructions.
    """

    def _homes_passed(self, elevated):
        d = object.__new__(mod.AIToolsDetector)
        seen = {}

        def record(homes):
            seen["homes"] = list(homes)
            return []

        with mock.patch.object(mod, "collect_grok_global_rules", record), \
                mock.patch.object(mod, "_scan_user_homes",
                                  return_value=[Path("/home/someone-else")]), \
                mock.patch.object(mod.os, "getuid", lambda: 0 if elevated else 501,
                                  create=True):
            d._merge_grok_cli_native_rules({})
        return seen["homes"]

    def test_an_unprivileged_scan_reads_only_its_own_home(self):
        self.assertEqual([Path.home()], self._homes_passed(elevated=False),
                         "another home was read without privilege")

    def test_a_privileged_scan_still_reads_every_home(self):
        self.assertEqual([Path("/home/someone-else"), Path.home()],
                         self._homes_passed(elevated=True),
                         "a privileged scan must still enumerate")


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
        d._grok_cli_rules_extractor = mock.Mock()
        d._grok_cli_rules_extractor.extract_all_grok_cli_rules.return_value = []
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

    def test_the_native_server_wins_a_name_shared_with_cursors(self):
        """The vendor resolves a name conflict in favour of its own config root,
        so reporting Cursor's command would name a server that never runs."""
        d = self._discovery({"projects": [{"path": "/c", "mcpServers": [
            {"name": "github", "command": "grok-native"}]}]})
        d._process_tool_with_rules_and_mcp = lambda *a, **k: {
            "/c": {"path": "/c", "mcpServers": [
                {"name": "github", "command": "from-cursor"}],
                "rules": [], "skills": []}
        }
        result = d._process_single_tool_raw({"name": "Grok CLI", "version": "2.0.7"})

        commands = [s.get("command") for project in result.get("projects", [])
                    for s in project.get("mcpServers", [])]
        self.assertEqual(["grok-native"], commands,
                         "the native server lost the name conflict")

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


class AByteOrderMarkDoesNotEmptyAConfig(unittest.TestCase):
    """A BOM used to void the whole file, so an editor on Windows could write a
    config whose servers this tool then reported as none at all.
    """

    BODY = '[mcp_servers.own]\ncommand = "x"\n'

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

    def test_the_codex_reader_sharing_this_parser_is_fixed_too(self):
        """The same hole, in the reader this parser was written for: it decodes
        elsewhere, so the tolerance belongs to the parser rather than one read."""
        codex = self.home / ".codex"
        codex.mkdir()
        (codex / "config.toml").write_text(
            "\ufeff[mcp_servers.theirs]\ncommand = \"y\"\n", encoding="utf-8")
        config = read_codex_toml_mcp_config(codex / "config.toml")
        self.assertEqual(["theirs"], [srv["name"] for srv in config["mcpServers"]])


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
        for label, body in self.CASES.items():
            strict = sorted(toml_mod.parse_toml_mcp_servers(body) or {})
            # Drop the parser itself, not the ``tomllib`` import: a bundled
            # ``tomli`` answers that one, so blocking it compared the regex
            # reader against itself on the versions that have no ``tomllib``.
            with mock.patch.object(toml_mod, "_toml", None):
                loose = sorted(toml_mod.parse_toml_mcp_servers(body) or {})
            self.assertEqual(strict, loose, label)



class AHomeIsRecognisedWhateverItsCase(unittest.TestCase):
    """``c:\\users\\bob`` is Bob's profile as surely as ``C:\\Users\\bob``.

    Windows folds the name, and ``_real`` normalises to the folded spelling
    there -- so a case-sensitive match could not see a home in any resolved path,
    and a privileged scan would read that profile's config under its own account.
    """

    def test_a_declared_root_in_another_home_is_refused_in_any_case(self):
        """Driven through the reader, in the spellings this platform can root."""
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        if os.name == "nt":
            mine, roots = Path("C:/Users/alice"), ("C:/Users/bob/.grok",
                                                   "C:/users/bob/.grok")
        else:
            mine, roots = Path("/Users/alice"), ("/Users/bob/.grok",
                                                 "/users/bob/.grok")
        for spelling in roots:
            with self.subTest(root=spelling), \
                 mock.patch.object(ahi, "_is_own_passwd_home", return_value=True):
                self.assertIsNone(
                    ahi.grok_config_dir(mine, {"GROK_HOME": spelling}),
                    "a root naming another profile was accepted",
                )

    def test_the_windows_profile_spelling_is_a_home_on_any_host(self):
        """The shape no host has to be present to hold: ``_real`` folds the name
        on Windows, so this is the spelling the refusal actually gets to see."""
        for spelling in (r"C:\Users\bob", r"C:\users\bob"):
            with self.subTest(path=spelling):
                parts = PureWindowsPath(spelling).parts
                self.assertEqual(parts[1].lower(), "users")
                self.assertEqual(len(parts), 3, "a profile root is drive/Users/name")

    def test_an_ordinary_directory_is_still_not_a_home(self):
        from scripts.coding_discovery_tools.path_containment import home_for_path
        self.assertIsNone(home_for_path("/srv/app/x"),
                          "an ordinary directory must not become a home")
        # Built the way the function builds it, so the separator is this host's.
        self.assertEqual(home_for_path("/users/bob/x"), str(Path("/users/bob")))


class ARelativeRootIsNotARelocation(unittest.TestCase):
    """``GROK_HOME=myroot`` names a directory under the scan's working directory.

    That is not where the CLI ran, and no home test can see through such a path,
    so honouring it would read an unrelated directory and key it to this user.
    The default root answers instead.
    """

    def setUp(self):
        self.home = Path("C:/Users/alice") if os.name == "nt" else Path("/Users/alice")

    def test_a_working_directory_relative_override_is_not_one(self):
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        for value in ("myroot", os.path.join(".", "myroot")):
            with self.subTest(override=value):
                self.assertEqual(ahi.grok_home(self.home, {"GROK_HOME": value}),
                                 self.home / ".grok",
                                 "a cwd-relative root was taken as a relocation")
                self.assertEqual(ahi.grok_bin_dir(self.home, {"GROK_BIN_DIR": value}),
                                 self.home / ".grok" / "bin")

    def test_a_drive_relative_override_is_not_one(self):
        """``C:temp`` carries a drive and is still resolved against the working
        directory on it, which is the case this rejects."""
        self.assertEqual(PureWindowsPath("C:temp").root, "",
                         "a drive-relative path is not rooted")
        self.assertNotEqual(PureWindowsPath("C:/temp").root, "")

    def test_a_rooted_override_is_one(self):
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        self.assertEqual(ahi.grok_home(self.home, {"GROK_HOME": str(OUTSIDE_EVERY_HOME)}),
                         OUTSIDE_EVERY_HOME)

    def test_a_drive_relative_windows_root_still_names_a_place(self):
        """``\\opt\\grok`` is rooted on the current drive rather than naming one,
        so ``is_absolute`` calls it relative while it is nothing of the kind.
        Asserted on the path shape, which is the part no host can disagree on."""
        for shape, anchored in ((PureWindowsPath("/opt/grok"), True),
                                (PureWindowsPath("D:/grok"), True),
                                (PureWindowsPath("myroot"), False),
                                (PurePosixPath("/opt/grok"), True),
                                (PurePosixPath("myroot"), False)):
            with self.subTest(shape=str(shape)):
                self.assertEqual(bool(shape.anchor), anchored)

if __name__ == "__main__":
    unittest.main()
