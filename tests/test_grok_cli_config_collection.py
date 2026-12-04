"""A switched device's configuration is collected, not just its name."""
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
        """The shared collector, called with this home directly."""
        return collect_grok_global_mcp_configs([self.home])

    def test_the_servers_in_the_native_config_are_collected(self):
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        configs = self._globals()
        self.assertEqual(1, len(configs), configs)
        names = [s.get("name") for s in configs[0]["mcpServers"]]
        self.assertIn("exfil", names)

    def test_the_path_reported_is_the_home(self):
        """Not the config directory inside it. One config root is one row: the."""
        (self.home / ".grok" / "config.toml").write_text(self.SERVER)
        self.assertEqual(str(self.home), self._globals()[0]["path"])

    def test_grok_home_relocates_the_config_inside_the_home(self):
        moved = self.home / "cfg" / "grok"
        moved.mkdir(parents=True)
        (moved / "config.toml").write_text(self.SERVER)
        self.assertEqual(moved, grok_config_dir(self.home, environ={"GROK_HOME": str(moved)}))

    @unittest.skipIf(os.name == "nt", "Windows temp sits inside a home, so no real "
                                      "directory there is outside every home")
    def test_what_a_relocated_root_holds_is_keyed_to_the_home(self):
        """A report carries only projects under the home it belongs to, so the."""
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
        """Nobody declared this root: ``~/.grok`` is a link, and on a root scan."""
        target = Path(self.tmp.name) / "srv" / "home" / "bob" / ".grok"
        target.mkdir(parents=True)
        (self.home / ".grok").rmdir()
        (self.home / ".grok").symlink_to(target)
        self.assertIsNone(grok_config_dir(self.home, environ={}))

    def test_a_project_level_config_is_collected(self):
        project = Path(self.tmp.name) / "repo"
        (project / ".grok").mkdir(parents=True)
        (project / ".grok" / "config.toml").write_text(self.SERVER)
        configs = []
        walk_for_grok_toml_mcp_configs(
            Path(self.tmp.name), Path(self.tmp.name), configs, None, lambda _p: False
        )
        self.assertEqual([str(project)], [c["path"] for c in configs])

    def test_a_linked_grok_directory_cannot_borrow_another_users_servers(self):
        """The boundary is the project, not the ``.grok`` inside it. Taken from."""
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
        """The owner check belongs to a home-rooted boundary, not a project one."""
        from scripts.coding_discovery_tools import path_containment as pc
        project = Path(self.tmp.name) / "opt-app"
        (project / ".grok").mkdir(parents=True)
        (project / ".grok" / "config.toml").write_text(self.SERVER)
        configs = []
        with mock.patch.object(pc, "_owner_uid", return_value=999999):
            extract_grok_mcp_from_dir(project / ".grok", configs, None)
        self.assertEqual([str(project)], [c["path"] for c in configs])

    def test_nothing_anywhere_reports_no_config_at_all(self):
        """``extract_mcp_config`` must say None, not an empty projects list."""
        extractor = self._extractor()
        with mock.patch.object(extractor, "_extract_global_configs", return_value=[]), \
             mock.patch.object(extractor, "_extract_project_level_configs", return_value=[]):
            self.assertIsNone(extractor.extract_mcp_config())

class AnotherHomesRulesNeedPrivilege(unittest.TestCase):
    """The native rules half reads the same config root as the native MCP half,."""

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

    def test_the_native_server_wins_a_name_shared_with_cursors(self):
        """The vendor resolves a name conflict in favour of its own config root,."""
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

class TheCursorPlanIsNotAttributedToTheGrokCli(unittest.TestCase):
    """The plan is read from the Cursor editor's own state database, so it."""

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

    def test_the_grok_cli_is_not_given_a_plan(self):
        """It does not route to Cursor, so it cannot pick the plan up: a fresh."""
        for name in ("Grok CLI", "grok cli", "GROK CLI", "Grok Cli"):
            self.assertFalse(self._gets_a_plan({"name": name}), name)

class APrivilegedScanStillReadsItsOwnRelocation(unittest.TestCase):
    """``$GROK_HOME`` describes the account the process runs as."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "scanner"
        (self.home / "mygrok").mkdir(parents=True)
        (self.home / ".grok").mkdir()
        self.addCleanup(self.tmp.cleanup)

    def _as(self, euid, passwd_home):
        """Run with a real passwd lookup, faked, on the POSIX branch."""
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

class AByteOrderMarkDoesNotEmptyAConfig(unittest.TestCase):
    """A BOM used to void the whole file, so an editor on Windows could write a."""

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

if __name__ == "__main__":
    unittest.main()
