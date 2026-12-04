"""The Cursor CLI can switch itself into the Grok CLI, and must stop claiming to be one.

``cursor-agent update --channel grok`` installs an agent host under the Grok
home and repoints ``cursor-agent`` / ``agent`` / ``grok`` at it without renaming
them, so every name-based probe still answers. These tests build real homes with
real symlinks and pass the home in, rather than patching the paths or the
resolver under test: a test that patches what it asserts on cannot tell the
switch apart either.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.coding_discovery_tools.agent_host_identity import (  # noqa: E402
    GROK_CLI_TOOL_NAME,
    PRODUCT_CURSOR_CLI,
    PRODUCT_GROK,
    agent_command_product,
    find_grok_cli_binary_for_user,
    grok_bin_dir,
    grok_home,
    version_from_agent_host_link,
)
from scripts.coding_discovery_tools.coding_tool_factory import ToolDetectorFactory  # noqa: E402
from scripts.coding_discovery_tools.grok_cli_detector import GrokCliDetector  # noqa: E402
from scripts.coding_discovery_tools.hooks_extractor import hook_files_for  # noqa: E402
from scripts.coding_discovery_tools.user_tool_detector import (  # noqa: E402
    _detect_cursor_cli,
    _detect_grok_cli,
)

_GROK_MOD = "scripts.coding_discovery_tools.grok_cli_detector"
_HOME = "pathlib.Path"


class StubGrokCliDetector:
    """Stands in for the Grok CLI detector; its `--version` must not be needed."""

    tool_name = "Grok CLI"

    def __init__(self):
        self.version_calls = []

    def get_version(self, binary=None):
        self.version_calls.append(binary)
        return "9.9.9"


class StubCursorCliDetector:
    """Stands in for the per-OS detector: the two members the per-user path uses."""

    tool_name = "Cursor CLI"

    def get_version(self, binary=None):
        return "2026.12.01"


def _executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755)
    return path


def _link(link: Path, target: Path) -> Path:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    return link


def _switched_home(home: Path) -> Path:
    """A home as ``--channel grok`` leaves it: the old names, the new target."""
    host = _executable(home / ".grok" / "downloads" / "agent-host-1.0.82-darwin-arm64")
    _link(home / ".grok" / "bin" / "agent-host", host)
    for name in ("cursor-agent", "agent", "grok"):
        _link(home / ".local" / "bin" / name, home / ".grok" / "bin" / "agent-host")
    return home


def _unswitched_home(home: Path) -> Path:
    """A home with a plain Cursor CLI: its own versioned build behind the name."""
    build = _executable(
        home / ".local" / "share" / "cursor-agent" / "versions" / "2026.12.01-2cce722" / "cursor-agent"
    )
    _link(home / ".local" / "bin" / "cursor-agent", build)
    _link(home / ".local" / "bin" / "agent", build)
    return home


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class SwitchedInstallIsNotTheCursorCli(unittest.TestCase):
    """The regression guard: a switched install must not be reported as Cursor CLI."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def test_a_switched_install_is_not_reported_as_cursor_cli(self):
        """Before this change, the row came back named Cursor CLI with a Grok version."""
        _switched_home(self.home)
        self.assertIsNone(_detect_cursor_cli(StubCursorCliDetector(), self.home))

    def test_an_unswitched_install_is_still_reported(self):
        """Backward compatibility: nothing changes for a device that has not switched."""
        _unswitched_home(self.home)
        row = _detect_cursor_cli(StubCursorCliDetector(), self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Cursor CLI")

    def test_an_unrecognised_layout_is_left_alone(self):
        """A bare binary in neither root keeps its existing verdict, not a new silence."""
        _executable(self.home / ".local" / "bin" / "cursor-agent")
        row = _detect_cursor_cli(StubCursorCliDetector(), self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Cursor CLI")

    def test_the_two_layouts_are_told_apart(self):
        switched = _switched_home(self.home / "switched")
        plain = _unswitched_home(self.home / "plain")
        self.assertEqual(
            agent_command_product(switched / ".local" / "bin" / "cursor-agent", switched),
            PRODUCT_GROK,
        )
        self.assertEqual(
            agent_command_product(plain / ".local" / "bin" / "cursor-agent", plain),
            PRODUCT_CURSOR_CLI,
        )

    def test_a_relocated_grok_home_is_still_recognised(self):
        """``GROK_HOME`` moves the root, and the verdict has to move with it."""
        elsewhere = self.home / "somewhere-else"
        host = _executable(elsewhere / "downloads" / "agent-host-1.0.82-linux-x64")
        link = _link(self.home / ".local" / "bin" / "cursor-agent", host)
        self.assertIsNone(agent_command_product(link, self.home))
        self.assertEqual(
            agent_command_product(link, self.home, {"GROK_HOME": str(elsewhere)}),
            PRODUCT_GROK,
        )

    def test_a_relocated_config_root_does_not_move_the_install(self):
        """Measured against Grok CLI 2.0.9: ``GROK_HOME`` takes the config, docs
        and logs, and leaves the agent host in ``~/.grok/bin`` with ``grok``
        still pointing at it. Reading the install out of the relocated root alone
        reported this device's switched CLI as an unswitched Cursor CLI, so the
        Grok CLI left the inventory for anyone who sets the variable.
        """
        switched = _switched_home(self.home)
        relocated = self.home / "config-elsewhere"
        relocated.mkdir(parents=True)
        self.assertEqual(
            agent_command_product(
                switched / ".local" / "bin" / "cursor-agent",
                switched,
                {"GROK_HOME": str(relocated)},
            ),
            PRODUCT_GROK,
        )


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class GrokCliIsReportedHoweverItWasInstalled(unittest.TestCase):
    """Both install shapes reach the same agent host and must both be found."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def test_a_switched_install_is_reported_with_its_version(self):
        """The version comes off the agent host's name, with nothing executed."""
        _switched_home(self.home)
        detector = StubGrokCliDetector()
        row = _detect_grok_cli(detector, self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Grok CLI")
        self.assertEqual(row["version"], "1.0.82")
        self.assertEqual(detector.version_calls, [])

    def test_a_fresh_install_is_reported(self):
        """`x.ai/cli/install.sh` puts `grok` in the Grok bin dir, with no Cursor CLI."""
        host = _executable(self.home / ".grok" / "downloads" / "grok-darwin-arm64")
        _link(self.home / ".grok" / "bin" / "grok", host)
        row = _detect_grok_cli(StubGrokCliDetector(), self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Grok CLI")

    def test_a_fresh_install_is_reported_without_its_version(self):
        """Its filename carries no version, and this path will not run it to ask.

        ``--version`` is the only other source, and on this path the file belongs
        to the user being scanned. The install is still reported; the version is
        the part that is given up; a self-scan still reads it, pinned by
        ``AScanOfYourOwnHomeStillReadsTheVersion``.
        """
        host = _executable(self.home / ".grok" / "downloads" / "grok-linux-x64")
        _link(self.home / ".grok" / "bin" / "grok", host)
        detector = StubGrokCliDetector()
        row = _detect_grok_cli(detector, self.home)
        self.assertEqual(row["version"], "Unknown")
        self.assertEqual(detector.version_calls, [])

    def test_an_unswitched_cursor_cli_is_not_reported_as_grok(self):
        """The names are shared, so this is the false positive to stay clear of."""
        _unswitched_home(self.home)
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.home))

    def test_nothing_installed_reports_nothing(self):
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.home))


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class ARelocatedConfigRootDoesNotHideAFreshInstall(unittest.TestCase):
    """``$GROK_HOME`` is the config root, which does not move the binary.

    A device that installed to the default and relocated its config afterwards
    keeps ``~/.grok/bin/grok`` where the installer put it, so enumerating only
    the relocated bin directory drops the device out of the inventory entirely.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def _install_default(self):
        bin_dir = self.home / ".grok" / "bin"
        bin_dir.mkdir(parents=True)
        binary = bin_dir / "grok"
        binary.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(binary, 0o755)
        return binary

    @unittest.skipIf(os.name == "nt", "POSIX executable bit")
    def test_the_default_install_is_still_found(self):
        binary = self._install_default()
        env = {"GROK_HOME": str(Path(self._tmp.name) / "relocated")}

        self.assertEqual(str(binary),
                         find_grok_cli_binary_for_user(self.home, env),
                         "a relocated config root hid the install")

    @unittest.skipIf(os.name == "nt", "POSIX executable bit")
    def test_a_relocated_install_is_preferred_when_both_exist(self):
        self._install_default()
        moved = Path(self._tmp.name) / "relocated" / "bin"
        moved.mkdir(parents=True)
        (moved / "grok").write_text("#!/bin/sh\nexit 0\n")
        os.chmod(moved / "grok", 0o755)

        self.assertEqual(str(moved / "grok"),
                         find_grok_cli_binary_for_user(
                             self.home, {"GROK_HOME": str(moved.parent)}),
                         "the declared root should win when it has an install")


class SwitchingBackLeavesOneInstall(unittest.TestCase):
    """`cursor-agent update --channel cursor` is the documented reverse operation.

    It restores the three commands to the Cursor build but can leave the
    downloaded agent host behind. Counting that leftover as an install reported
    one machine as both products at once.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)
        _unswitched_home(self.home)
        leftover = _executable(self.home / ".grok" / "downloads" / "agent-host-1.0.82-linux-x64")
        _link(self.home / ".grok" / "bin" / "agent-host", leftover)

    def test_the_leftover_agent_host_is_not_an_install(self):
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.home))

    def test_the_restored_cursor_cli_is_the_only_row(self):
        row = _detect_cursor_cli(StubCursorCliDetector(), self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Cursor CLI")


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class AScanOfYourOwnHomeHonoursYourEnvironment(unittest.TestCase):
    """The self-scan is the ordinary production path, and it is the scanner's own
    environment, so ``$GROK_HOME`` is this user's own setting rather than a
    stranger's. Ignoring it here left the very mislabel this change exists to fix.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def test_a_relocated_grok_home_is_still_recognised_on_a_self_scan(self):
        from unittest.mock import patch as _patch
        import scripts.coding_discovery_tools.user_tool_detector as utd
        import scripts.coding_discovery_tools.agent_host_identity as ahi

        elsewhere = self.home / "somewhere-else"
        host = _executable(elsewhere / "downloads" / "agent-host-1.0.82-linux-x64")
        for name in ("cursor-agent", "agent", "grok"):
            _link(self.home / ".local" / "bin" / name, host)

        # The home is a fixture, so every gate on "is this my own home" has to be
        # told so: the detector's two, and the one the install roots read.
        with _patch.object(utd, "_is_scanning_users_own_home", return_value=True), \
             _patch.object(utd, "_is_own_passwd_home", return_value=True), \
             _patch.object(ahi, "_is_own_passwd_home", return_value=True), \
             _patch.dict(os.environ, {"GROK_HOME": str(elsewhere)}):
            self.assertIsNone(_detect_cursor_cli(StubCursorCliDetector(), self.home))
            row = _detect_grok_cli(StubGrokCliDetector(), self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["version"], "1.0.82")


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class APrivilegedSelfScanStillReadsItsOwnEnvironment(unittest.TestCase):
    """An MDM run is privileged and visits its own home among the others.

    Its environment still describes its own account, so an install that lives
    only under a relocated root is found there -- the config reader already keys
    off the same gate, and detection disagreeing left the device reporting a
    config for a tool it said was not installed. Running the binary stays
    refused while privileged; only reading the environment does not.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "root"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def test_the_relocated_install_is_detected(self):
        from unittest.mock import patch as _patch
        import scripts.coding_discovery_tools.user_tool_detector as utd
        import scripts.coding_discovery_tools.agent_host_identity as ahi

        moved = self.home / "srv" / "grok"
        host = _executable(moved / "bin" / "agent-host-1.0.82-linux-x64")
        _link(moved / "bin" / "grok", host)

        with _patch.object(utd, "_is_scanning_users_own_home", return_value=False), \
             _patch.object(utd, "_is_own_passwd_home", return_value=True), \
             _patch.object(ahi, "_is_own_passwd_home", return_value=True), \
             _patch.dict(os.environ, {"GROK_HOME": str(moved)}):
            row = _detect_grok_cli(StubGrokCliDetector(), self.home)
        self.assertIsNotNone(row, "a privileged self-scan lost its own install")
        self.assertEqual(row["version"], "1.0.82")


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class ARelocationBelongsToTheAccountThatSetIt(unittest.TestCase):
    """``$GROK_HOME`` describes the process, so a privileged scan walking every
    home must not credit them all with the scanner's own relocation -- the
    config dir reads it the same way."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.mine = root / "mine"
        self.theirs = root / "theirs"
        for home in (self.mine, self.theirs):
            home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)
        self.relocated = self.mine / "grok-elsewhere"
        self.host = _executable(self.relocated / "bin" / "agent-host")

    def _product(self, home, own: bool):
        from unittest.mock import patch as _patch
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        with _patch.object(ahi, "_is_own_passwd_home", side_effect=lambda h: own), \
             _patch.dict(os.environ, {"GROK_HOME": str(self.relocated)}):
            return ahi.agent_command_product(self.host, home)

    def test_the_account_that_set_it_gets_its_product(self):
        self.assertEqual(self._product(self.mine, own=True), "grok")

    def test_another_home_does_not_inherit_it(self):
        self.assertIsNone(self._product(self.theirs, own=False),
                          "the scanner's relocation was credited to another user")


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class ASwitchedInstallNeverLeavesTheInventory(unittest.TestCase):
    """Suppressing the Cursor row and reporting no Grok row would lose the device.

    The switch repoints whatever path the Cursor CLI already occupied, which need
    not be one of the three `.local/bin` names -- so the two halves have to be
    paired: anything `_detect_cursor_cli` stops reporting because it resolves into
    the Grok home is reported here instead.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)
        host = _executable(self.home / ".grok" / "downloads" / "agent-host-1.0.82-linux-x64")
        _link(self.home / ".grok" / "bin" / "agent-host", host)
        # A shim install: the command keeps its own path, not one of the names
        # the fresh installer or the switch's own bin dir would use.
        self.shim = self.home / ".local" / "share" / "cursor-agent" / "versions" / "9.9.9" / "cursor-agent"
        self.shim.parent.mkdir(parents=True)
        self.shim.symlink_to(self.home / ".grok" / "bin" / "agent-host")

    def test_the_cursor_row_is_still_suppressed(self):
        self.assertIsNone(_detect_cursor_cli(StubCursorCliDetector(), self.home))

    def test_the_grok_row_replaces_it_rather_than_nothing(self):
        row = _detect_grok_cli(StubGrokCliDetector(), self.home)
        self.assertIsNotNone(row, "the device left the inventory entirely")
        self.assertEqual(row["name"], "Grok CLI")
        self.assertEqual(row["version"], "1.0.82")


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class ASelfScanAlsoNeverDropsASwitchedInstall(unittest.TestCase):
    """The same pairing on the path a scan of your own machine takes.

    `GrokCliDetector.detect` searched only the known names, while the Cursor CLI
    detectors already withheld anything resolving into the Grok home -- so a
    switched command installed elsewhere was dropped by both.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)
        host = _executable(self.home / ".grok" / "downloads" / "agent-host-1.0.82-linux-x64")
        _link(self.home / ".grok" / "bin" / "agent-host", host)
        self.elsewhere = self.home / "opt" / "bin" / "cursor-agent"
        self.elsewhere.parent.mkdir(parents=True)
        self.elsewhere.symlink_to(self.home / ".grok" / "bin" / "agent-host")

    def test_a_switched_command_found_only_on_path_is_still_reported(self):
        from unittest.mock import patch as _patch
        from scripts.coding_discovery_tools import grok_cli_detector as det

        def which(name):
            return str(self.elsewhere) if name == "cursor-agent" else None

        # ``shutil.which`` itself, not a module attribute, so this exercises the
        # production path on code that does not look it up at all.
        with _patch("shutil.which", side_effect=which), \
             _patch.object(det.Path, "home", return_value=self.home):
            row = det.GrokCliDetector().detect()

        self.assertIsNotNone(row, "the switched install was dropped on a self-scan")
        self.assertEqual(row["name"], "Grok CLI")
        self.assertEqual(row["version"], "1.0.82")
        self.assertEqual(row["install_path"], str(self.elsewhere))


class GrokRootsFollowTheEnvironment(unittest.TestCase):
    def test_the_default_roots(self):
        home = Path("/home/someone")
        self.assertEqual(grok_home(home, {}), home / ".grok")
        self.assertEqual(grok_bin_dir(home, {}), home / ".grok" / "bin")

    def test_grok_home_moves_the_bin_dir_with_it(self):
        home = Path("/home/someone")
        env = {"GROK_HOME": "/opt/grok"}
        self.assertEqual(grok_home(home, env), Path("/opt/grok"))
        self.assertEqual(grok_bin_dir(home, env), Path("/opt/grok/bin"))

    def test_grok_bin_dir_can_be_overridden_on_its_own(self):
        home = Path("/home/someone")
        env = {"GROK_BIN_DIR": "/usr/local/bin"}
        self.assertEqual(grok_bin_dir(home, env), Path("/usr/local/bin"))
        self.assertEqual(grok_home(home, env), home / ".grok")


class VersionComesFromTheAgentHostName(unittest.TestCase):
    """The switch names the file after its version; a fresh install does not."""

    def test_a_switched_agent_host_carries_its_version(self):
        self.assertEqual(
            version_from_agent_host_link(Path("/h/.grok/downloads/agent-host-1.0.82-darwin-arm64")),
            "1.0.82",
        )

    def test_the_platform_suffix_is_not_mistaken_for_the_version(self):
        """The vendor only ever names an agent host X.Y.Z, so nothing after it counts."""
        self.assertEqual(
            version_from_agent_host_link(Path("/h/.grok/downloads/agent-host-1.0.82-linux-x64")),
            "1.0.82",
        )

    def test_a_fresh_install_has_no_version_in_the_name(self):
        self.assertIsNone(
            version_from_agent_host_link(Path("/h/.grok/downloads/grok-darwin-arm64"))
        )


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class TheScannerEnvironmentDoesNotFollowItIntoOtherHomes(unittest.TestCase):
    """A root/MDM scan reads every home, but only ever its own environment.

    ``GROK_HOME`` and ``GROK_BIN_DIR`` describe the process that set them. Letting
    them move the boundary for a *scanned* home re-targets one user's verdict with
    another user's setting -- which is the same reasoning that keeps
    ``cursor_cli_install_roots`` off ``LOCALAPPDATA``.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)
        _unswitched_home(self.home)
        # As if the scanning process had it set; the scanned user does not.
        self._prev = os.environ.get("GROK_HOME")
        os.environ["GROK_HOME"] = str(self.home / ".local")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._prev is None:
            os.environ.pop("GROK_HOME", None)
        else:
            os.environ["GROK_HOME"] = self._prev

    def test_it_cannot_suppress_a_scanned_users_cursor_cli(self):
        """The invariant: this change never costs us an install we already report."""
        row = _detect_cursor_cli(StubCursorCliDetector(), self.home)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Cursor CLI")

    def test_it_cannot_invent_a_grok_cli_for_a_scanned_user(self):
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.home))


class ScanningAnotherHomeNeverRunsWhatIsInIt(unittest.TestCase):
    """The owner of a scanned home chooses what is in it, so nothing there runs.

    A per-user scan reads other people's homes as root, or as SYSTEM on Windows.
    A fresh-install filename carries no version, so reading one by running the
    file would turn "owns a home" into "runs code as root". Not skipped on any
    platform on purpose: ``safe_exec_argv`` is a POSIX gate and refuses nothing
    on Windows, which is where these scans mostly run.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "victim"
        self.addCleanup(self._tmp.cleanup)

    def _plant(self, name: str) -> Path:
        """A fresh-install shape whose name carries no version, so it invites a probe."""
        return _executable(self.home / ".grok" / "bin" / name)

    def _detect_watching_for_execution(self):
        # Patched where the probe would actually reach for it, so a returning
        # fallback shows up as a call rather than as a plausible version string.
        with patch(f"{_GROK_MOD}.run_command") as run_command:
            run_command.return_value = "grok 1.2.3"
            row = _detect_grok_cli(GrokCliDetector(), self.home)
        return row, run_command

    def test_a_planted_posix_binary_is_never_executed(self):
        planted = self._plant("grok")
        row, run_command = self._detect_watching_for_execution()
        run_command.assert_not_called()
        self.assertEqual(row["install_path"], str(planted))
        self.assertEqual(row["version"], "Unknown")

    def test_a_planted_windows_binary_is_never_executed(self):
        """The same hole, under the name a Windows install uses."""
        planted = self._plant("grok.exe")
        row, run_command = self._detect_watching_for_execution()
        run_command.assert_not_called()
        self.assertEqual(row["install_path"], str(planted))
        self.assertEqual(row["version"], "Unknown")

    @unittest.skipIf(os.name == "nt", "the switch links the agent host; its installer is POSIX")
    def test_a_switched_install_still_reports_its_real_version(self):
        """Not a regression: the version is in the link target, so it costs no exec."""
        _switched_home(self.home)
        row, run_command = self._detect_watching_for_execution()
        run_command.assert_not_called()
        self.assertEqual(row["version"], "1.0.82")


@unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
class AGrokHomeLinkedOutOfTheHomeIsNotThatUsersInstall(unittest.TestCase):
    """One user must not be credited with another's install by planting a link.

    The scanned home's own ``.grok`` is the boundary, so pointing it at someone
    else's would otherwise file their install, and their version, under the
    planter. ``path_containment.owned_boundary`` is the rule this reuses.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.bob, self.alice = root / "bob", root / "alice"
        self.bob.mkdir(parents=True)
        _switched_home(self.bob)
        self.alice.mkdir(parents=True)

    def test_a_linked_grok_home_reports_nothing_for_the_planter(self):
        _link(self.alice / ".grok", self.bob / ".grok")
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.alice))

    def test_the_owner_still_reports_their_own_install(self):
        """The check must cost the real owner nothing."""
        row = _detect_grok_cli(StubGrokCliDetector(), self.bob)
        self.assertIsNotNone(row)
        self.assertEqual(row["version"], "1.0.82")

    def test_a_linked_grok_home_cannot_silence_a_real_cursor_cli(self):
        """The guard direction too: the link must not suppress what alice does have."""
        _unswitched_home(self.alice)
        _link(self.alice / ".grok", self.bob / ".grok")
        row = _detect_cursor_cli(StubCursorCliDetector(), self.alice)
        self.assertIsNotNone(row)
        self.assertEqual(row["name"], "Cursor CLI")


class AScanOfYourOwnHomeStillReadsTheVersion(unittest.TestCase):
    """No privilege boundary on a self-scan, so the version stays available.

    ``GrokCliDetector.detect`` resolves ``Path.home()``: the scanner is the owner,
    and running your own binary as yourself escalates nothing.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "mine"
        self.addCleanup(self._tmp.cleanup)
        _executable(self.home / ".grok" / "bin" / "grok")

    def test_a_fresh_install_version_comes_from_the_binary(self):
        with patch(f"{_HOME}.home", return_value=self.home), \
                patch(f"{_GROK_MOD}.run_command", return_value="grok 1.2.3") as run_command:
            row = GrokCliDetector().detect()
        run_command.assert_called_once()
        self.assertEqual(row["name"], "Grok CLI")
        self.assertEqual(row["version"], "1.2.3")

    def test_a_relocated_install_survives_a_preserved_environment(self):
        """``sudo -E``: the home comes from the environment, the privilege does not.

        The detector resolves its home from the environment, so the same
        environment names the account -- and the confirmation has to read it
        there too. Deriving the account from the running process instead found
        the relocated install and then disowned it, leaving a device that has
        the Grok CLI out of the inventory altogether.
        """
        import scripts.coding_discovery_tools.agent_host_identity as ahi

        relocated = Path(self._tmp.name) / "elsewhere" / "grokroot"
        _executable(relocated / "bin" / "grok")

        with patch(f"{_HOME}.home", return_value=self.home), \
                patch.dict(os.environ, {"GROK_HOME": str(relocated)}), \
                patch.object(ahi, "_is_own_passwd_home", return_value=False), \
                patch(f"{_GROK_MOD}.run_command", return_value="grok 1.2.3"):
            row = GrokCliDetector().detect()

        self.assertIsNotNone(row, "a relocated install the environment declared was dropped")
        self.assertEqual(row["install_path"], str(relocated / "bin" / "grok"))


class TheTwoCursorGroupDetectorsNeverDoubleCount(unittest.TestCase):
    """Both register under the ``cursor`` group id, so this pins what that means."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.home.mkdir(parents=True)
        self.addCleanup(self._tmp.cleanup)

    def test_the_detector_is_built_for_every_supported_os_and_no_other(self):
        for os_name in ("Darwin", "Linux", "Windows"):
            self.assertIsNotNone(ToolDetectorFactory.create_grok_cli_detector(os_name), os_name)
        self.assertIsNone(ToolDetectorFactory.create_grok_cli_detector("Plan9"))

    def test_it_is_registered_under_the_cursor_group(self):
        groups = {
            d.tool_name: d.agent_group_id
            for d in ToolDetectorFactory.create_all_tool_detectors("Darwin")
        }
        self.assertEqual(groups.get("Grok CLI"), "cursor")
        self.assertEqual(groups.get("Cursor CLI"), "cursor")

    @unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
    def test_one_install_yields_exactly_one_row(self):
        """Switched or not, a single install is one product, never both brands."""
        for build, expected in ((_unswitched_home, "Cursor CLI"), (_switched_home, "Grok CLI")):
            with self.subTest(shape=build.__name__):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                home = build(Path(tmp.name) / "home")
                rows = [
                    _detect_cursor_cli(StubCursorCliDetector(), home),
                    _detect_grok_cli(StubGrokCliDetector(), home),
                ]
                named = [r["name"] for r in rows if r]
                self.assertEqual(named, [expected])

    @unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
    def test_a_preserved_environment_cannot_make_one_install_two_products(self):
        """Both detectors resolve ``Path.home()``, so both must read the same
        environment: one reading ``$GROK_HOME`` and the other not reported the
        same binary as Grok CLI and as Cursor CLI at once."""
        import scripts.coding_discovery_tools.agent_host_identity as ahi
        from scripts.coding_discovery_tools.macos.cursor_cli.cursor_cli import (
            MacOSCursorCliDetector,
        )

        relocated = Path(self._tmp.name) / "elsewhere" / "grokroot"
        binary = _executable(relocated / "bin" / "grok")

        with patch(f"{_HOME}.home", return_value=self.home), \
                patch.dict(os.environ, {"GROK_HOME": str(relocated)}), \
                patch.object(ahi, "_is_own_passwd_home", return_value=False), \
                patch(f"{_GROK_MOD}.run_command", return_value="grok 1.2.3"), \
                patch.object(MacOSCursorCliDetector, "_check_cursor_command",
                             return_value=str(binary)):
            grok_row = GrokCliDetector().detect()
            cursor_row = MacOSCursorCliDetector().detect()

        named = [r["name"] for r in (grok_row, cursor_row) if r]
        self.assertEqual(named, ["Grok CLI"],
                         "one install reported under both brands")

    @unittest.skipIf(os.name == "nt", "builds POSIX symlink layouts")
    def test_both_products_installed_side_by_side_report_separately(self):
        """Two real installs are two rows; that is not double counting."""
        _unswitched_home(self.home)
        host = _executable(self.home / ".grok" / "downloads" / "grok-linux-x64")
        _link(self.home / ".grok" / "bin" / "grok", host)
        self.assertEqual(_detect_cursor_cli(StubCursorCliDetector(), self.home)["name"], "Cursor CLI")
        self.assertEqual(_detect_grok_cli(StubGrokCliDetector(), self.home)["name"], "Grok CLI")


class TheGrokCliCarriesItsOwnHookSpec(unittest.TestCase):
    """It borrows Cursor's two ``[compat.cursor]`` hook files and nothing else.

    Resolving it to Cursor's spec instead would hand it Cursor's machine-wide
    policy file, which is not one of its sources, and report a hook it never runs.
    """

    def test_it_reads_the_two_compat_files(self):
        user, project, managed = hook_files_for(GROK_CLI_TOOL_NAME)
        self.assertEqual(user, [".cursor/hooks.json"])
        self.assertEqual(project, [".cursor/hooks.json"])

    def test_no_managed_tier_is_claimed(self):
        self.assertEqual(hook_files_for(GROK_CLI_TOOL_NAME)[2], [])

    def test_cursors_own_managed_tier_is_untouched(self):
        self.assertTrue(hook_files_for("Cursor CLI")[2])
        self.assertTrue(hook_files_for("Cursor")[2])


if __name__ == "__main__":
    unittest.main()
