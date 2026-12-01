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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.coding_discovery_tools.agent_host_identity import (  # noqa: E402
    PRODUCT_CURSOR_CLI,
    PRODUCT_GROK,
    agent_command_product,
    grok_bin_dir,
    grok_home,
    version_from_agent_host_link,
)
from scripts.coding_discovery_tools.user_tool_detector import (  # noqa: E402
    _detect_cursor_cli,
    _detect_grok_cli,
)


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

    def test_a_fresh_install_falls_back_to_running_the_binary(self):
        """Its filename carries no version, so `--version` is the only source."""
        host = _executable(self.home / ".grok" / "downloads" / "grok-linux-x64")
        _link(self.home / ".grok" / "bin" / "grok", host)
        detector = StubGrokCliDetector()
        row = _detect_grok_cli(detector, self.home)
        self.assertEqual(row["version"], "9.9.9")
        self.assertEqual(len(detector.version_calls), 1)

    def test_an_unswitched_cursor_cli_is_not_reported_as_grok(self):
        """The names are shared, so this is the false positive to stay clear of."""
        _unswitched_home(self.home)
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.home))

    def test_nothing_installed_reports_nothing(self):
        self.assertIsNone(_detect_grok_cli(StubGrokCliDetector(), self.home))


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


if __name__ == "__main__":
    unittest.main()
