"""
Tests for Claude Code subscription plan detection.

Covers:
- find_claude_binary_for_user: locating the claude binary in various install paths
- get_claude_subscription_type: parsing 'claude auth status' output per user

Uses tempfile for real filesystem checks (binary discovery) and
unittest.mock for subprocess calls (auth status parsing).
"""

import json
import os
import platform
import stat
import subprocess
import tempfile
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

from scripts.coding_discovery_tools.user_tool_detector import find_claude_binary_for_user
from scripts.coding_discovery_tools.utils import (
    get_claude_subscription_type,
    _get_plan_from_keychain,
    _get_plan_from_credentials_file,
)

_MOD = "scripts.coding_discovery_tools.utils"


class TestGetPlanFromKeychain(unittest.TestCase):
    """Tests for _get_plan_from_keychain direct Keychain reader."""

    def setUp(self):
        # Identity, so these assert branch logic rather than the runner's PATH.
        helpers = patch(
            "scripts.coding_discovery_tools.utils._safe_helper",
            side_effect=lambda name: name,
        )
        helpers.start()
        self.addCleanup(helpers.stop)

    def _mock_result(self, stdout="", returncode=0):
        mock = MagicMock(spec=subprocess.CompletedProcess)
        mock.stdout = stdout
        mock.returncode = returncode
        return mock

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_plan_from_keychain(self, _mock_root, mock_run):
        """Extracts subscriptionType from keychain credentials JSON."""
        creds = {"claudeAiOauth": {"subscriptionType": "max", "accessToken": "sk-..."}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        self.assertEqual(_get_plan_from_keychain("testuser"), "max")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_when_no_entry(self, _mock_root, mock_run):
        """Returns None when keychain entry does not exist."""
        mock_run.return_value = self._mock_result(returncode=44)
        self.assertIsNone(_get_plan_from_keychain("unknown"))

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_invalid_json(self, _mock_root, mock_run):
        """Returns None when keychain value is not valid JSON."""
        mock_run.return_value = self._mock_result(stdout="not json")
        self.assertIsNone(_get_plan_from_keychain("testuser"))

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_when_no_oauth_key(self, _mock_root, mock_run):
        """Returns None when JSON lacks claudeAiOauth key."""
        mock_run.return_value = self._mock_result(stdout=json.dumps({"other": "data"}))
        self.assertIsNone(_get_plan_from_keychain("testuser"))

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_timeout(self, _mock_root, mock_run):
        """Returns None when security command times out."""
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="security", timeout=5)
        self.assertIsNone(_get_plan_from_keychain("testuser"))

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_os_error(self, _mock_root, mock_run):
        """Returns None when security binary is missing."""
        mock_run.side_effect = OSError("No such file")
        self.assertIsNone(_get_plan_from_keychain("testuser"))

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/Users/alice")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    def test_appends_keychain_path_when_root(
        self, _mock_container, _mock_uid, _mock_sys, _mock_home, _mock_root, mock_run
    ):
        """When running as root on Darwin, wraps with launchctl and appends keychain path."""
        creds = {"claudeAiOauth": {"subscriptionType": "pro"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        _get_plan_from_keychain("alice")
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[:3], ["launchctl", "asuser", "501"])
        self.assertEqual(cmd[3], "security")
        self.assertEqual(cmd[-1], "/Users/alice/Library/Keychains/login.keychain-db")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/home/alice")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Linux")
    def test_no_launchctl_when_root_on_linux(
        self, _mock_sys, _mock_home, _mock_root, mock_run
    ):
        """On Linux as root, does NOT prepend launchctl (macOS-only feature)."""
        creds = {"claudeAiOauth": {"subscriptionType": "pro"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        _get_plan_from_keychain("alice")
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[0], "security")
        self.assertNotIn("launchctl", cmd)

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/Users/alice")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=None)
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    def test_no_launchctl_when_uid_unknown_on_darwin(
        self, _mock_container, _mock_uid, _mock_sys, _mock_home, _mock_root, mock_run
    ):
        """On Darwin as root, falls back to plain security when UID cannot be resolved."""
        creds = {"claudeAiOauth": {"subscriptionType": "pro"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        _get_plan_from_keychain("alice")
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[0], "security")
        self.assertNotIn("launchctl", cmd)
        self.assertEqual(cmd[-1], "/Users/alice/Library/Keychains/login.keychain-db")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    def test_no_launchctl_when_not_root_on_darwin(
        self, _mock_container, _mock_sys, _mock_root, mock_run
    ):
        """On Darwin as non-root (no daemon container), runs security directly."""
        creds = {"claudeAiOauth": {"subscriptionType": "max"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        _get_plan_from_keychain("alice")
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[0], "security")
        self.assertNotIn("launchctl", cmd)

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    def test_wraps_with_launchctl_in_daemon_container(
        self, _mock_uid, _mock_container, _mock_sys, _mock_root, mock_run
    ):
        """In daemon container (non-root), wraps with launchctl asuser."""
        creds = {"claudeAiOauth": {"subscriptionType": "max"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        _get_plan_from_keychain("alice")
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[:3], ["launchctl", "asuser", "501"])

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=None)
    def test_unscoped_container_read_is_skipped(
        self, _mock_uid, _mock_container, _mock_sys, _mock_root, mock_run
    ):
        """Without the wrapper or a keychain path it reads the scanner's own keychain."""
        self.assertIsNone(_get_plan_from_keychain("alice"))
        mock_run.assert_not_called()

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/Users/testuser")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    def test_keychain_launchctl_succeeds_skips_cli(
        self, _mock_container, _mock_uid, _mock_sys, _mock_home, _mock_root, mock_run
    ):
        """When keychain with launchctl succeeds, get_claude_subscription_type skips CLI fallback."""
        creds = {"claudeAiOauth": {"subscriptionType": "pro"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        result = get_claude_subscription_type("testuser", "/usr/local/bin/claude")
        self.assertEqual(result, "pro")
        self.assertEqual(mock_run.call_count, 1)
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[0], "launchctl")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_does_not_append_keychain_path_when_not_root(self, _mock_root, mock_run):
        """When not root, does not pass explicit keychain path."""
        creds = {"claudeAiOauth": {"subscriptionType": "max"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        _get_plan_from_keychain("alice")
        cmd = mock_run.call_args[0][0]
        self.assertNotIn("/Users/alice/Library/Keychains/login.keychain-db", cmd)
        self.assertEqual(cmd[-1], "-w")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    def test_keychain_fast_path_skips_cli(self, _mock_container, _mock_root, mock_run):
        """When keychain succeeds, get_claude_subscription_type returns immediately without CLI."""
        creds = {"claudeAiOauth": {"subscriptionType": "team"}}
        mock_run.return_value = self._mock_result(stdout=json.dumps(creds))
        with patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin"):
            result = get_claude_subscription_type("testuser", "/usr/local/bin/claude")
        self.assertEqual(result, "team")
        # Only one subprocess call (keychain), not two (keychain + CLI)
        self.assertEqual(mock_run.call_count, 1)
        cmd = mock_run.call_args[0][0]
        self.assertEqual(cmd[0], "security")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    def test_keychain_failure_falls_through_to_cli(self, _mock_container, _mock_root, mock_run):
        """When keychain fails, falls through to CLI approach."""
        mock_run.side_effect = [
            self._mock_result(returncode=44),  # keychain: no entry
            self._mock_result(stdout=json.dumps({"subscriptionType": "pro"})),  # CLI: success
        ]
        with patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin"):
            result = get_claude_subscription_type("testuser", "/usr/local/bin/claude")
        self.assertEqual(result, "pro")
        self.assertEqual(mock_run.call_count, 2)


class TestFindClaudeBinaryForUser(unittest.TestCase):
    """Tests for find_claude_binary_for_user across installation locations."""

    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp()
        self.user_home = Path(self._tmp_dir)

    def tearDown(self):
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def _create_executable(self, rel_path: str) -> Path:
        """Create a fake executable file at the given relative path under user_home."""
        full_path = self.user_home / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        full_path.write_text("#!/bin/sh\n")
        full_path.chmod(stat.S_IRWXU)
        return full_path

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Darwin")
    def test_finds_homebrew_apple_silicon_binary(self, _mock_sys):
        """Homebrew Apple Silicon path is checked first on macOS."""
        brew_path = Path("/opt/homebrew/bin/claude")
        if not brew_path.exists():
            self.skipTest("/opt/homebrew/bin/claude does not exist on this machine")
        result = find_claude_binary_for_user(self.user_home)
        self.assertEqual(result, str(brew_path))

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Darwin")
    def test_finds_local_bin_binary(self, _mock_sys):
        """Official installer path ~/.local/bin/claude is detected when system paths absent."""
        local_bin = self._create_executable(".local/bin/claude")
        # Patch system-wide candidates to not exist so user-home path is found
        orig_exists = Path.exists

        def patched_exists(self_path):
            path_str = str(self_path)
            if path_str in ("/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
                return False
            return orig_exists(self_path)

        with patch.object(Path, "exists", patched_exists):
            result = find_claude_binary_for_user(self.user_home)
        self.assertEqual(result, str(local_bin))

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Darwin")
    def test_finds_bun_binary(self, _mock_sys):
        """Bun global install path ~/.bun/bin/claude is detected."""
        self._create_executable(".bun/bin/claude")
        result = find_claude_binary_for_user(self.user_home)
        # May match a system-wide path first if it exists; check our path is valid
        if result and result.startswith(str(self.user_home)):
            self.assertEqual(result, str(self.user_home / ".bun" / "bin" / "claude"))

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Darwin")
    def test_finds_nvm_binary(self, _mock_sys):
        """nvm-installed claude binary under .nvm/versions/node/*/bin is detected."""
        self._create_executable(".nvm/versions/node/v20.11.0/bin/claude")
        result = find_claude_binary_for_user(self.user_home)
        if result and result.startswith(str(self.user_home)):
            self.assertIn(os.path.join(".nvm", "versions", "node"), result)

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Darwin")
    def test_returns_none_when_not_found(self, _mock_sys):
        """Returns None when no claude binary exists in any known location."""
        # Patch system paths to not exist so we only rely on user_home paths
        with patch("pathlib.Path.exists", return_value=False):
            with patch("os.access", return_value=False):
                result = find_claude_binary_for_user(self.user_home)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Darwin")
    def test_priority_local_bin_over_bun(self, _mock_sys):
        """~/.local/bin/claude takes precedence over ~/.bun/bin/claude."""
        self._create_executable(".local/bin/claude")
        self._create_executable(".bun/bin/claude")
        result = find_claude_binary_for_user(self.user_home)
        if result and result.startswith(str(self.user_home)):
            self.assertEqual(result, str(self.user_home / ".local" / "bin" / "claude"))

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Windows")
    def test_windows_local_bin_binary(self, _mock_sys):
        """On Windows, checks .local/bin/claude.exe."""
        exe_path = self._create_executable(".local/bin/claude.exe")
        result = find_claude_binary_for_user(self.user_home)
        self.assertEqual(result, str(exe_path))

    @patch("scripts.coding_discovery_tools.user_tool_detector.platform.system", return_value="Windows")
    def test_windows_npm_binary(self, _mock_sys):
        """On Windows, checks AppData/Roaming/npm/claude.cmd."""
        cmd_path = self._create_executable("AppData/Roaming/npm/claude.cmd")
        result = find_claude_binary_for_user(self.user_home)
        self.assertEqual(result, str(cmd_path))


class TestGetClaudeSubscriptionType(unittest.TestCase):
    """Tests for get_claude_subscription_type CLI fallback parsing.

    The keychain fast-path is patched to return None so every test
    exercises the CLI-based fallback path.
    """

    def setUp(self):
        self.claude_binary = "/usr/local/bin/claude"
        self.username = "testuser"
        # Identity, so these keep asserting branch logic rather than PATH layout;
        # the absolute form is pinned by test_root_execs_resolve_to_absolute_helpers.
        helpers = patch(
            "scripts.coding_discovery_tools.utils._safe_helper",
            side_effect=lambda name: name,
        )
        helpers.start()
        self.addCleanup(helpers.stop)
        # Pins a non-elevated scan; CI's Windows runner is elevated.
        unelevated = patch("scripts.coding_discovery_tools.utils._running_as_root", return_value=False)
        unelevated.start()
        self.addCleanup(unelevated.stop)
        patcher = patch(
            "scripts.coding_discovery_tools.utils._get_plan_from_keychain",
            return_value=None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mock_result(self, stdout="", returncode=0, stderr=""):
        """Create a mock subprocess.CompletedProcess."""
        mock = MagicMock(spec=subprocess.CompletedProcess)
        mock.stdout = stdout
        mock.returncode = returncode
        mock.stderr = stderr
        return mock

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_parses_max_plan(self, _mock_root, mock_run):
        """Extracts 'max' subscriptionType from valid JSON output."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "max"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "max")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_parses_pro_plan(self, _mock_root, mock_run):
        """Extracts 'pro' subscriptionType from valid JSON output."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "pro"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "pro")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_parses_team_plan(self, _mock_root, mock_run):
        """Extracts 'team' subscriptionType from valid JSON output."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "team"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "team")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_parses_enterprise_plan(self, _mock_root, mock_run):
        """Extracts 'enterprise' subscriptionType from valid JSON output."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "enterprise"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "enterprise")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_not_logged_in(self, _mock_root, mock_run):
        """Returns None when subscriptionType is null (user not logged in)."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": False, "subscriptionType": None})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_command_failure(self, _mock_root, mock_run):
        """Returns None when claude auth status exits with non-zero."""
        mock_run.return_value = self._mock_result(stdout="", returncode=1)
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_timeout(self, _mock_root, mock_run):
        """Returns None when subprocess times out."""
        mock_run.side_effect = subprocess.TimeoutExpired(cmd="claude", timeout=15)
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_invalid_json(self, _mock_root, mock_run):
        """Returns None when command output is not valid JSON."""
        mock_run.return_value = self._mock_result(stdout="not json at all")
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_os_error(self, _mock_root, mock_run):
        """Returns None when subprocess raises OSError (binary not found)."""
        mock_run.side_effect = OSError("No such file or directory")
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.utils._get_compatible_shell", return_value="/bin/zsh")
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    def test_uses_launchctl_asuser_when_root_on_macos(
        self, _mock_root, _mock_sys, mock_run, _mock_uid, _mock_shell
    ):
        """On macOS as root: launchctl asuser adopts the namespace, sudo drops the uid."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "max"})
        )
        get_claude_subscription_type(self.username, self.claude_binary)
        args = mock_run.call_args_list[0][0][0]
        self.assertEqual(args[0], "launchctl")
        self.assertEqual(args[1], "asuser")
        self.assertEqual(args[2], "501")
        self.assertEqual(args[3:7], ["sudo", "-n", "-u", self.username])
        self.assertEqual(args[7], "/bin/zsh")
        self.assertEqual(args[8], "-lc")
        self.assertIn("auth status --json", args[9])

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_runs_directly_when_not_root(self, _mock_root, mock_run):
        """When not running as root, command runs directly without su."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "pro"})
        )
        get_claude_subscription_type(self.username, self.claude_binary)
        args = mock_run.call_args[0][0]
        self.assertEqual(args, [self.claude_binary, "auth", "status", "--json"])

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Windows")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_runs_directly_on_windows(self, _mock_root, _mock_sys, mock_run):
        """On Windows, command runs directly regardless of privileges."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "team"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "team")
        args = mock_run.call_args[0][0]
        self.assertEqual(args, [self.claude_binary, "auth", "status", "--json"])

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_api_key_auth_returns_api_key_when_no_subscription_type(self, _mock_root, mock_run):
        """Returns 'api_key' when subscriptionType is absent but authMethod is 'api_key'."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({
                "loggedIn": True,
                "authMethod": "api_key",
                "apiProvider": "firstParty",
                "apiKeySource": "ANTHROPIC_API_KEY",
            })
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "api_key")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_api_key_helper_auth_returns_api_key(self, _mock_root, mock_run):
        """Returns 'api_key' when authMethod is 'api_key_helper' (contains 'api_key')."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({
                "loggedIn": True,
                "authMethod": "api_key_helper",
                "apiProvider": "firstParty",
                "apiKeySource": "apiKeyHelper",
            })
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "api_key")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_subscription_type_takes_priority_over_api_key_auth(self, _mock_root, mock_run):
        """When both subscriptionType and authMethod are present, subscriptionType wins."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({
                "loggedIn": True,
                "subscriptionType": "max",
                "authMethod": "api_key",
            })
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "max")

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_returns_none_on_missing_subscription_key(self, _mock_root, mock_run):
        """Returns None when JSON response lacks subscriptionType key."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)

    @patch("scripts.coding_discovery_tools.utils._get_compatible_shell", return_value="/bin/bash")
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    def test_falls_back_to_su_when_launchctl_fails(
        self, _mock_root, _mock_sys, mock_run, _mock_uid, _mock_shell
    ):
        """On macOS as root, falls back to 'su -' when launchctl asuser fails."""
        mock_run.side_effect = [
            self._mock_result(stdout="", returncode=1, stderr="service error"),
            self._mock_result(
                stdout=json.dumps({"loggedIn": True, "subscriptionType": "pro"})
            ),
        ]
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "pro")
        first_args = mock_run.call_args_list[0][0][0]
        self.assertEqual(first_args[0], "launchctl")
        second_args = mock_run.call_args_list[1][0][0]
        self.assertEqual(second_args[0], "su")

    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=None)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    def test_skips_launchctl_when_uid_unknown(
        self, _mock_root, _mock_sys, mock_run, _mock_uid
    ):
        """Skips launchctl asuser when UID cannot be resolved, uses su directly."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "team"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "team")
        args = mock_run.call_args[0][0]
        self.assertEqual(args[0], "su")

    @patch("scripts.coding_discovery_tools.utils._get_compatible_shell", return_value="/bin/bash")
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/Users/testuser")
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_uses_launchctl_in_daemon_container(
        self, _mock_root, _mock_sys, mock_run, _mock_uid, _mock_container,
        _mock_home, _mock_shell
    ):
        """In daemon container (non-root), uses launchctl asuser then direct."""
        mock_run.side_effect = [
            self._mock_result(stdout="", returncode=1, stderr="error"),
            self._mock_result(
                stdout=json.dumps({"loggedIn": True, "subscriptionType": "max"})
            ),
        ]
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "max")
        first_args = mock_run.call_args_list[0][0][0]
        self.assertEqual(first_args[0], "launchctl")
        second_args = mock_run.call_args_list[1][0][0]
        self.assertEqual(second_args[0], self.claude_binary)

    @patch("scripts.coding_discovery_tools.utils._get_compatible_shell", return_value="/bin/bash")
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/Users/testuser")
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_daemon_container_overrides_home_on_direct_exec(
        self, _mock_root, _mock_sys, mock_run, _mock_uid, _mock_container,
        _mock_home, _mock_shell
    ):
        """In daemon container, direct execution overrides HOME to real user home."""
        mock_run.side_effect = [
            self._mock_result(stdout="", returncode=1, stderr="error"),
            self._mock_result(
                stdout=json.dumps({"loggedIn": True, "subscriptionType": "pro"})
            ),
        ]
        get_claude_subscription_type(self.username, self.claude_binary)
        # Second call (direct exec) should have env with HOME override
        kwargs = mock_run.call_args_list[1][1]
        self.assertEqual(kwargs["env"]["HOME"], "/Users/testuser")

    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=False)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=False)
    def test_runs_directly_when_not_root_no_container(
        self, _mock_root, mock_run, _mock_container
    ):
        """When not root and not in daemon container, runs directly."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "pro"})
        )
        get_claude_subscription_type(self.username, self.claude_binary)
        args = mock_run.call_args[0][0]
        self.assertEqual(args, [self.claude_binary, "auth", "status", "--json"])

    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Linux")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    def test_runs_directly_on_linux_as_root(self, _mock_root, _mock_sys, mock_run):
        """On Linux as root, command runs directly (no launchctl or su)."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": True, "subscriptionType": "enterprise"})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "enterprise")
        args = mock_run.call_args[0][0]
        self.assertEqual(args, [self.claude_binary, "auth", "status", "--json"])

    @patch("scripts.coding_discovery_tools.utils._get_compatible_shell", return_value="/bin/bash")
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    def test_not_logged_in_short_circuits_fallback(
        self, _mock_root, _mock_sys, mock_run, _mock_uid, _mock_shell
    ):
        """When launchctl succeeds but user is not logged in, does not try su."""
        mock_run.return_value = self._mock_result(
            stdout=json.dumps({"loggedIn": False, "subscriptionType": None})
        )
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertIsNone(result)
        # Only one subprocess call (launchctl), no su fallback
        self.assertEqual(mock_run.call_count, 1)


    @patch("scripts.coding_discovery_tools.utils._get_compatible_shell", return_value="/bin/bash")
    @patch("scripts.coding_discovery_tools.utils._get_real_home", return_value="/Users/testuser")
    @patch("scripts.coding_discovery_tools.utils._is_daemon_container", return_value=True)
    @patch("scripts.coding_discovery_tools.utils._get_uid_for_user", return_value=501)
    @patch("scripts.coding_discovery_tools.utils.subprocess.run")
    @patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Darwin")
    @patch("scripts.coding_discovery_tools.utils._is_root", return_value=True)
    def test_root_darwin_container_falls_through_to_direct_exec(
        self, _mock_root, _mock_sys, mock_run, _mock_uid, _mock_container,
        _mock_home, _mock_shell
    ):
        """When root on Darwin in daemon container, falls through to direct exec if launchctl and su fail."""
        mock_run.side_effect = [
            self._mock_result(stdout="", returncode=1, stderr="launchctl error"),
            self._mock_result(stdout="", returncode=1, stderr="su error"),
            self._mock_result(
                stdout=json.dumps({"loggedIn": True, "subscriptionType": "pro"})
            ),
        ]
        result = get_claude_subscription_type(self.username, self.claude_binary)
        self.assertEqual(result, "pro")
        self.assertEqual(mock_run.call_count, 3)
        # Third call is direct execution with HOME override
        kwargs = mock_run.call_args_list[2][1]
        self.assertEqual(kwargs["env"]["HOME"], "/Users/testuser")


class TestHelpers(unittest.TestCase):
    """Tests for helper functions used in subscription detection."""

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_uid_for_user_success(self, mock_pwd):
        """Returns UID when user is found."""
        from scripts.coding_discovery_tools.utils import _get_uid_for_user
        mock_pwd.getpwnam.return_value = MagicMock(pw_uid=501)
        self.assertEqual(_get_uid_for_user("testuser"), 501)

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_uid_for_user_not_found(self, mock_pwd):
        """Returns None when user is not found."""
        from scripts.coding_discovery_tools.utils import _get_uid_for_user
        mock_pwd.getpwnam.side_effect = KeyError("user not found")
        self.assertIsNone(_get_uid_for_user("unknown"))

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_real_home_success(self, mock_pwd):
        """Returns home directory when user is found."""
        from scripts.coding_discovery_tools.utils import _get_real_home
        mock_pwd.getpwnam.return_value = MagicMock(pw_dir="/Users/testuser")
        self.assertEqual(_get_real_home("testuser"), "/Users/testuser")

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_real_home_not_found(self, mock_pwd):
        """Returns None when user is not found."""
        from scripts.coding_discovery_tools.utils import _get_real_home
        mock_pwd.getpwnam.side_effect = KeyError("user not found")
        self.assertIsNone(_get_real_home("unknown"))

    @patch("scripts.coding_discovery_tools.utils.Path.home")
    def test_is_daemon_container_true(self, mock_home):
        """Detects Daemon Container path."""
        from scripts.coding_discovery_tools.utils import _is_daemon_container
        mock_home.return_value = Path(
            "/Users/pugazh/Library/Daemon Containers/ABC123/Data/Downloads"
        )
        self.assertTrue(_is_daemon_container())

    @patch("scripts.coding_discovery_tools.utils.Path.home")
    def test_is_daemon_container_false(self, mock_home):
        """Returns False for normal home directory."""
        from scripts.coding_discovery_tools.utils import _is_daemon_container
        mock_home.return_value = Path("/Users/pugazh")
        self.assertFalse(_is_daemon_container())

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_compatible_shell_zsh(self, mock_pwd):
        """Returns /bin/zsh for a user whose login shell is zsh."""
        from scripts.coding_discovery_tools.utils import _get_compatible_shell
        mock_pwd.getpwnam.return_value = MagicMock(pw_shell="/bin/zsh")
        self.assertEqual(_get_compatible_shell("zshuser"), "/bin/zsh")

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_compatible_shell_bash(self, mock_pwd):
        """Returns /bin/bash for a user whose login shell is bash."""
        from scripts.coding_discovery_tools.utils import _get_compatible_shell
        mock_pwd.getpwnam.return_value = MagicMock(pw_shell="/bin/bash")
        self.assertEqual(_get_compatible_shell("bashuser"), "/bin/bash")

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_compatible_shell_fish_falls_back(self, mock_pwd):
        """Falls back to /bin/bash when user shell is fish (not in allowlist)."""
        from scripts.coding_discovery_tools.utils import _get_compatible_shell
        mock_pwd.getpwnam.return_value = MagicMock(pw_shell="/usr/local/bin/fish")
        self.assertEqual(_get_compatible_shell("fishuser"), "/bin/bash")

    @patch("scripts.coding_discovery_tools.utils.pwd")
    def test_get_compatible_shell_lookup_fails(self, mock_pwd):
        """Falls back to /bin/bash when user lookup raises KeyError."""
        from scripts.coding_discovery_tools.utils import _get_compatible_shell
        mock_pwd.getpwnam.side_effect = KeyError("user not found")
        self.assertEqual(_get_compatible_shell("unknown"), "/bin/bash")


class TestGetPlanFromCredentialsFile(unittest.TestCase):
    """Reading the cached plan from <user_home>/.claude/.credentials.json."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.home = Path(self.tmp)
        self.claude = self.home / ".claude"
        self.claude.mkdir()
        self.creds = self.claude / ".credentials.json"

    def _write(self, obj):
        self.creds.write_text(json.dumps(obj), encoding="utf-8")

    def test_reads_subscription_type(self):
        self._write({"claudeAiOauth": {"subscriptionType": "max", "accessToken": "x"}})
        self.assertEqual(_get_plan_from_credentials_file(self.home), "max")

    def test_missing_file_returns_none(self):
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    def test_null_subscription_type_returns_none(self):
        # subscriptionType is legitimately null for unrecognized tiers -> fall back.
        self._write({"claudeAiOauth": {"subscriptionType": None, "accessToken": "x"}})
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    def test_missing_oauth_blob_returns_none(self):
        self._write({"mcpOAuth": {}})
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    def test_valid_tier_accepted(self):
        for good in ("max", "pro", "enterprise", "api_key", "free"):
            self._write({"claudeAiOauth": {"subscriptionType": good}})
            self.assertEqual(_get_plan_from_credentials_file(self.home), good)

    def test_malformed_subscription_type_rejected(self):
        # User-writable file: reject anything but a plain tier identifier so a
        # crafted value can't inject into logs / the report field.
        for bad in ("has space", "max\ninject", "x" * 65, "<script>", "", "a;b"):
            self._write({"claudeAiOauth": {"subscriptionType": bad}})
            self.assertIsNone(_get_plan_from_credentials_file(self.home), bad)

    def test_bad_json_returns_none(self):
        self.creds.write_text("{not json", encoding="utf-8")
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    def test_deeply_nested_json_returns_none(self):
        # Deeply nested JSON raises RecursionError (not ValueError); it must be
        # caught and return None, not propagate out of the fast path.
        self.creds.write_text("[" * 30000 + "]" * 30000, encoding="utf-8")
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    @unittest.skipIf(not hasattr(os, "mkfifo"), "POSIX FIFO")
    def test_fifo_returns_none_without_blocking(self):
        # A raced/planted FIFO must be skipped (non-blocking open + S_ISREG),
        # not block the scanner — this test would hang if the open blocked.
        os.mkfifo(str(self.creds))
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    @unittest.skipIf(not hasattr(os, "symlink") or os.name == "nt", "POSIX symlink")
    def test_symlinked_creds_refused(self):
        # O_NOFOLLOW refuses a symlinked credentials file (redirect into another
        # user's home in the real attack).
        target = self.home / "real.json"
        target.write_text(
            json.dumps({"claudeAiOauth": {"subscriptionType": "max"}}), encoding="utf-8")
        os.symlink(str(target), str(self.creds))
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    @unittest.skipIf(not hasattr(os, "symlink") or os.name == "nt", "POSIX symlink")
    def test_creds_resolving_outside_home_refused(self):
        # ~/.claude is a symlink/junction to a dir OUTSIDE this home; the file
        # inside is a real regular file, so O_NOFOLLOW/S_ISREG pass — the
        # containment check is what refuses the cross-user redirect.
        outside = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(outside, ignore_errors=True))
        Path(outside, ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"subscriptionType": "max"}}), encoding="utf-8")
        self.claude.rmdir()
        os.symlink(outside, str(self.claude))
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    def test_identity_mismatch_refused(self):
        # Simulate a TOCTOU swap: the containment-resolved path is a *different*
        # file than the opened fd, so the read must be refused.
        self._write({"claudeAiOauth": {"subscriptionType": "max"}})
        real_stat = os.stat
        def fake_stat(p, *a, **k):
            st = real_stat(p, *a, **k)
            return os.stat_result((st.st_mode, st.st_ino + 1, st.st_dev, st.st_nlink,
                                   st.st_uid, st.st_gid, st.st_size,
                                   int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
        with patch(f"{_MOD}.os.stat", side_effect=fake_stat):
            self.assertIsNone(_get_plan_from_credentials_file(self.home))

    @unittest.skipIf(os.name == "nt", "hardlink creation perms differ on Windows CI")
    def test_hardlinked_credentials_refused(self):
        # A hardlink (st_nlink > 1) — the cross-user vector on Windows where the
        # owner check can't apply — is refused cross-platform.
        self._write({"claudeAiOauth": {"subscriptionType": "max"}})
        os.link(str(self.creds), str(self.home / "second_link.json"))  # nlink -> 2
        self.assertIsNone(_get_plan_from_credentials_file(self.home))

    @unittest.skipIf(not hasattr(os, "geteuid"), "POSIX ownership")
    def test_owner_mismatch_refused(self):
        # The file must belong to the home's owner (rejects a hardlink to another
        # user's credentials). Simulate a differing home owner.
        self._write({"claudeAiOauth": {"subscriptionType": "max"}})
        home_str = str(self.home)
        real_stat = os.stat
        def fake_stat(p, *a, **k):
            st = real_stat(p, *a, **k)
            if str(p) == home_str:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink,
                                       st.st_uid + 99999, st.st_gid, st.st_size,
                                       int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))
            return st
        with patch(f"{_MOD}.os.stat", side_effect=fake_stat):
            self.assertIsNone(_get_plan_from_credentials_file(self.home))

    @patch(f"{_MOD}.platform.system", return_value="Linux")
    def test_used_as_fastpath_before_cli(self, _sys):
        # The file read resolves the plan cross-platform without touching the CLI.
        self._write({"claudeAiOauth": {"subscriptionType": "max"}})
        with patch(f"{_MOD}.subprocess.run") as mock_run:
            self.assertEqual(
                get_claude_subscription_type("alice", user_home=self.home), "max")
            mock_run.assert_not_called()

    @patch(f"{_MOD}.platform.system", return_value="Darwin")
    @patch(f"{_MOD}._is_root", return_value=False)
    @patch(f"{_MOD}._get_plan_from_keychain", return_value=None)
    @patch(f"{_MOD}._get_plan_from_credentials_file")
    @patch(f"{_MOD}.subprocess.run")
    def test_credentials_file_skipped_on_macos(self, mock_run, mock_file, _kc, _root, _sys):
        # On macOS the keychain/CLI are authoritative; a stale credentials file
        # must not shadow the CLI, so the file is not consulted at all.
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="")
        get_claude_subscription_type("alice", user_home=self.home)
        mock_file.assert_not_called()


class TestClaudeMaxPlanRefinement(unittest.TestCase):
    """Claude reports Max and Ultra both as "max". The scan refines it from the account
    profile in ~/.claude.json, through the real plan detection on its Linux path."""

    def setUp(self):
        import scripts.coding_discovery_tools.utils as utils_mod
        utils_mod._SENTRY_DSN = ""
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        patcher = patch("scripts.coding_discovery_tools.utils.platform.system", return_value="Linux")
        patcher.start()
        self.addCleanup(patcher.stop)

    def detect(self, subscription="max", profile=None):
        (self.home / ".claude").mkdir(exist_ok=True)
        (self.home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"subscriptionType": subscription}}))
        if profile is not None:
            (self.home / ".claude.json").write_text(profile if isinstance(profile, str) else json.dumps(profile))
        return get_claude_subscription_type("someone", None, user_home=self.home)

    def account(self, **fields):
        return {"oauthAccount": fields}

    def test_the_20x_tier_is_ultra(self):
        self.assertEqual(self.detect(profile=self.account(organizationRateLimitTier="default_claude_max_20x",
                                                          planDisplayName="Ultra")), "ultra")

    def test_the_5x_tier_stays_max(self):
        self.assertEqual(self.detect(profile=self.account(organizationRateLimitTier="default_claude_max_5x",
                                                          planDisplayName="Max")), "max")

    def test_a_profile_cached_before_the_rename_still_maps_by_tier(self):
        self.assertEqual(self.detect(profile=self.account(organizationRateLimitTier="default_claude_max_20x",
                                                          planDisplayName="Max 20x")), "ultra")

    def test_an_unknown_tier_keeps_max(self):
        self.assertEqual(self.detect(profile=self.account(organizationRateLimitTier="default_claude_pro",
                                                          planDisplayName="Pro")), "max")

    def test_no_profile_keeps_max(self):
        self.assertEqual(self.detect(), "max")

    def test_a_malformed_profile_keeps_max(self):
        self.assertEqual(self.detect(profile="{not json"), "max")

    @unittest.skipIf(os.name == "nt", "POSIX symlink")
    def test_a_symlinked_profile_is_not_read(self):
        real = Path(self.tmp.name) / "elsewhere.json"
        real.write_text(json.dumps(self.account(organizationRateLimitTier="default_claude_max_20x")))
        (self.home / ".claude.json").symlink_to(real)
        self.assertEqual(self.detect(), "max")

    def test_other_plans_are_never_rewritten(self):
        ultra_profile = self.account(organizationRateLimitTier="default_claude_max_20x", planDisplayName="Ultra")
        for plan in ("pro", "team", "enterprise", "api_key"):
            with self.subTest(plan=plan):
                self.assertEqual(self.detect(subscription=plan, profile=ultra_profile), plan)

    def test_a_non_string_tier_keeps_max(self):
        for tier in ([], {"a": 1}, 20):
            with self.subTest(tier=tier):
                self.assertEqual(self.detect(profile=self.account(organizationRateLimitTier=tier,
                                                                  planDisplayName="Ultra")), "max")

    def test_a_non_object_account_keeps_max(self):
        for profile in ({"oauthAccount": ["x"]}, ["x"], 7):
            with self.subTest(profile=profile):
                self.assertEqual(self.detect(profile=profile), "max")

    def test_a_cached_name_without_a_tier_keeps_max(self):
        self.assertEqual(self.detect(profile=self.account(planDisplayName="Max 20x")), "max")

    def write_profile(self, tier):
        (self.home / ".claude.json").write_text(json.dumps(self.account(organizationRateLimitTier=tier)))

    def test_the_macos_keychain_path_is_refined(self):
        self.write_profile("default_claude_max_20x")
        with patch(f"{_MOD}.platform.system", return_value="Darwin"), \
                patch(f"{_MOD}._is_root", return_value=False), \
                patch(f"{_MOD}._get_plan_from_keychain", return_value="max"):
            self.assertEqual(get_claude_subscription_type("someone", None, user_home=self.home), "ultra")

    def test_the_claude_cli_fallback_is_refined(self):
        self.write_profile("default_claude_max_20x")
        status = MagicMock(spec=subprocess.CompletedProcess, returncode=0, stderr="",
                           stdout=json.dumps({"loggedIn": True, "subscriptionType": "max"}))
        with patch(f"{_MOD}._is_root", return_value=False), \
                patch(f"{_MOD}._safe_helper", side_effect=lambda name: name), \
                patch(f"{_MOD}.subprocess.run", return_value=status):
            self.assertEqual(get_claude_subscription_type("someone", "/usr/local/bin/claude",
                                                         user_home=self.home), "ultra")

    def test_a_profile_over_the_read_cap_keeps_max(self):
        account = json.dumps(self.account(organizationRateLimitTier="default_claude_max_20x"))
        padding = json.dumps({"projects": {"/p": {"history": "x" * (9 * 1024 * 1024)}}})
        self.assertEqual(self.detect(profile=padding[:-1] + "," + account[1:]), "max")

    @unittest.skipIf(os.name == "nt", "POSIX FIFO")
    def test_a_fifo_profile_keeps_max_without_blocking(self):
        os.mkfifo(self.home / ".claude.json")
        self.assertEqual(self.detect(), "max")



class TestPlanDiagnosticsCarryFailureDetail(unittest.TestCase):
    """Each failed plan-detection step records why it failed, for the Sentry alert."""

    def setUp(self):
        helpers = patch(f"{_MOD}._safe_helper", side_effect=lambda name: name)
        helpers.start()
        self.addCleanup(helpers.stop)

    @staticmethod
    def _result(stdout="", returncode=0, stderr=""):
        mock = MagicMock(spec=subprocess.CompletedProcess)
        mock.stdout = stdout
        mock.returncode = returncode
        mock.stderr = stderr
        return mock

    def _by_category(self, diagnostics):
        return {d["category"]: d["data"] for d in diagnostics}

    @unittest.skipIf(os.name == "nt", "the root exec gate is a no-op on Windows")
    @patch(f"{_MOD}._is_daemon_container", return_value=False)
    @patch(f"{_MOD}._get_real_home", return_value="/Users/alice")
    @patch(f"{_MOD}._get_compatible_shell", return_value="/bin/zsh")
    @patch(f"{_MOD}._get_uid_for_user", return_value=501)
    @patch(f"{_MOD}.platform.system", return_value="Darwin")
    @patch(f"{_MOD}._is_root", return_value=True)
    @patch(f"{_MOD}.subprocess.run")
    def test_root_mac_failures_record_exit_code_and_stderr(self, mock_run, *_):
        mock_run.side_effect = [
            self._result(returncode=44, stderr=(
                "security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.\n"
            )),
            self._result(returncode=1, stderr="\nexport DB=postgres://alice:hunter2@db: not a valid identifier\nsudo: a password is required\n"),
            subprocess.TimeoutExpired(cmd="su", timeout=15),
        ]
        diagnostics = []
        # The binary is user-owned, so the root direct exec is refused and never runs.
        with patch(f"{_MOD}._running_as_root", return_value=True), \
                patch(f"{_MOD}._is_safe_exec_path", return_value=False):
            plan = get_claude_subscription_type(
                "alice", "/Users/alice/.local/bin/claude", diagnostics=diagnostics
            )
        self.assertIsNone(plan)
        data = self._by_category(diagnostics)

        self.assertEqual(data["keychain"]["rc"], 44)
        self.assertEqual(data["keychain"]["stderr_code"], "keychain_item_not_found")

        # Login-shell profile noise comes first; only a fixed code is kept.
        self.assertEqual(data["launchctl_asuser"]["rc"], 1)
        self.assertEqual(data["launchctl_asuser"]["stderr_code"], "sudo_password_required")
        sent = json.dumps(diagnostics)
        for secret in ("hunter2", "postgres://", "alice:"):
            self.assertNotIn(secret, sent)

        self.assertEqual(data["su_fallback"]["error"], "timeout")
        self.assertNotIn("rc", data["su_fallback"])

        self.assertTrue(data["direct_exec"]["gate_refused"])
        self.assertNotIn("rc", data["direct_exec"])
        self.assertEqual(mock_run.call_count, 3)

    @patch(f"{_MOD}._running_as_root", return_value=False)
    @patch(f"{_MOD}._is_root", return_value=False)
    @patch(f"{_MOD}.platform.system", return_value="Linux")
    @patch(f"{_MOD}.subprocess.run")
    def test_direct_exec_failure_records_exit_code_and_stderr(self, mock_run, *_):
        mock_run.return_value = self._result(returncode=1, stderr="Error: not logged in\n")
        diagnostics = []
        get_claude_subscription_type("alice", "/usr/local/bin/claude", diagnostics=diagnostics)
        data = self._by_category(diagnostics)["direct_exec"]
        self.assertEqual((data["rc"], data["stderr_code"]), (1, "not_logged_in"))
        self.assertFalse(data["gate_refused"])

    @patch(f"{_MOD}._running_as_root", return_value=False)
    @patch(f"{_MOD}._is_root", return_value=False)
    @patch(f"{_MOD}.platform.system", return_value="Linux")
    @patch(f"{_MOD}.subprocess.run")
    def test_profile_noise_before_the_error_does_not_pick_the_code(self, mock_run, *_):
        mock_run.return_value = self._result(
            returncode=1,
            stderr="/Users/alice/.zprofile:3: command not found: pyenv\nError: permission denied\n",
        )
        diagnostics = []
        get_claude_subscription_type("alice", "/usr/local/bin/claude", diagnostics=diagnostics)
        data = self._by_category(diagnostics)["direct_exec"]
        self.assertEqual((data["rc"], data["stderr_code"]), (1, "permission_denied"))

    @patch(f"{_MOD}._running_as_root", return_value=False)
    @patch(f"{_MOD}._is_root", return_value=False)
    @patch(f"{_MOD}.platform.system", return_value="Linux")
    @patch(f"{_MOD}.subprocess.run")
    def test_unknown_last_error_is_not_masked_by_a_known_profile_line(self, mock_run, *_):
        mock_run.return_value = self._result(
            returncode=1,
            stderr="/Users/alice/.zprofile:3: command not found: pyenv\nError: something new broke\n",
        )
        diagnostics = []
        get_claude_subscription_type("alice", "/usr/local/bin/claude", diagnostics=diagnostics)
        data = self._by_category(diagnostics)["direct_exec"]
        self.assertEqual((data["rc"], data["stderr_code"]), (1, "other"))

    @patch(f"{_MOD}._running_as_root", return_value=False)
    @patch(f"{_MOD}._is_root", return_value=False)
    @patch(f"{_MOD}.platform.system", return_value="Linux")
    @patch(f"{_MOD}.subprocess.run")
    def test_unknown_stderr_is_sent_as_other_not_text(self, mock_run, *_):
        mock_run.return_value = self._result(
            returncode=3, stderr="proxy https://alice:s3cr3t@proxy.corp refused\n"
        )
        diagnostics = []
        get_claude_subscription_type("alice", "/usr/local/bin/claude", diagnostics=diagnostics)
        data = self._by_category(diagnostics)["direct_exec"]
        self.assertEqual((data["rc"], data["stderr_code"]), (3, "other"))
        self.assertNotIn("s3cr3t", json.dumps(diagnostics))

    @patch(f"{_MOD}._is_daemon_container", return_value=False)
    @patch(f"{_MOD}._get_real_home", return_value="/Users/alice")
    @patch(f"{_MOD}._get_uid_for_user", return_value=501)
    @patch(f"{_MOD}.platform.system", return_value="Darwin")
    @patch(f"{_MOD}._is_root", return_value=True)
    @patch(f"{_MOD}.subprocess.run")
    def test_keychain_success_records_no_error_fields(self, mock_run, *_):
        creds = {"claudeAiOauth": {"subscriptionType": "max", "accessToken": "secret-token"}}
        mock_run.return_value = self._result(stdout=json.dumps(creds))
        diagnostics = []
        plan = get_claude_subscription_type(
            "alice", "/usr/local/bin/claude", diagnostics=diagnostics
        )
        self.assertEqual(plan, "max")
        self.assertEqual(self._by_category(diagnostics)["keychain"], {"plan": "max"})
        self.assertNotIn("secret-token", json.dumps(diagnostics))


_SIGNED_OUT = json.dumps({
    "loggedIn": False, "authMethod": "none", "apiProvider": "firstParty",
    "configDirectory": "/Users/alice/.claude",
})


@unittest.skipIf(os.name == "nt", "the root exec gate is a no-op on Windows")
class TestSignedOutUserIsNotADetectionFailure(unittest.TestCase):
    """A signed-out CLI exits 1 with a JSON answer; that is no plan, not a failed detection."""

    def setUp(self):
        for target, kwargs in (
            ("_safe_helper", {"side_effect": lambda name: name}),
            ("_is_daemon_container", {"return_value": False}),
            ("_get_real_home", {"return_value": "/Users/alice"}),
            ("_get_compatible_shell", {"return_value": "/bin/zsh"}),
            ("_get_uid_for_user", {"return_value": 501}),
            ("_is_root", {"return_value": True}),
            ("_running_as_root", {"return_value": True}),
            ("_is_safe_exec_path", {"return_value": False}),
        ):
            p = patch(f"{_MOD}.{target}", **kwargs)
            p.start()
            self.addCleanup(p.stop)
        system = patch(f"{_MOD}.platform.system", return_value="Darwin")
        system.start()
        self.addCleanup(system.stop)

    @staticmethod
    def _result(stdout="", returncode=0, stderr=""):
        mock = MagicMock(spec=subprocess.CompletedProcess)
        mock.stdout = stdout
        mock.returncode = returncode
        mock.stderr = stderr
        return mock

    def _detect(self, *results):
        diagnostics = []
        with patch(f"{_MOD}.subprocess.run", side_effect=list(results)) as run:
            plan = get_claude_subscription_type(
                "alice", "/Users/alice/.local/bin/claude", diagnostics=diagnostics
            )
        return plan, diagnostics, run.call_count

    _NO_KEYCHAIN_ITEM = dict(returncode=44, stderr=(
        "security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.\n"))

    def test_signed_out_answer_stops_detection_without_an_alert(self):
        from scripts.coding_discovery_tools.utils import plan_failure_is_actionable
        plan, diagnostics, calls = self._detect(
            self._result(**self._NO_KEYCHAIN_ITEM),
            self._result(stdout=_SIGNED_OUT, returncode=1),
        )
        self.assertIsNone(plan)
        launchctl = {d["category"]: d["data"] for d in diagnostics}["launchctl_asuser"]
        self.assertTrue(launchctl["ok"])
        self.assertIs(launchctl["logged_in"], False)
        self.assertEqual(launchctl["api_provider"], "firstParty")
        self.assertEqual(launchctl["rc"], 1)
        # The CLI answered for the right user, so no su or root exec follows.
        self.assertEqual(calls, 2)
        self.assertNotIn("Users/alice/.claude", json.dumps(diagnostics))
        self.assertFalse(plan_failure_is_actionable(diagnostics))

    def test_a_step_that_never_answers_still_alerts(self):
        from scripts.coding_discovery_tools.utils import plan_failure_is_actionable
        plan, diagnostics, _ = self._detect(
            self._result(**self._NO_KEYCHAIN_ITEM),
            self._result(returncode=1, stderr="sudo: a password is required\n"),
            subprocess.TimeoutExpired(cmd="su", timeout=15),
        )
        self.assertIsNone(plan)
        self.assertTrue(plan_failure_is_actionable(diagnostics))

    def test_signed_in_without_a_plan_still_alerts(self):
        from scripts.coding_discovery_tools.utils import plan_failure_is_actionable
        signed_in = json.dumps({"loggedIn": True, "authMethod": "claude.ai"})
        plan, diagnostics, _ = self._detect(
            self._result(**self._NO_KEYCHAIN_ITEM),
            self._result(stdout=signed_in),
        )
        self.assertIsNone(plan)
        launchctl = {d["category"]: d["data"] for d in diagnostics}["launchctl_asuser"]
        self.assertIs(launchctl["logged_in"], True)
        self.assertTrue(plan_failure_is_actionable(diagnostics))


    def test_token_sign_in_has_no_plan_to_find(self):
        from scripts.coding_discovery_tools.utils import plan_failure_is_actionable, plan_skip_reason
        token = json.dumps({"loggedIn": True, "authMethod": "oauth_token", "apiKeySource": "ANTHROPIC_API_KEY"})
        plan, diagnostics, _ = self._detect(
            self._result(**self._NO_KEYCHAIN_ITEM),
            self._result(stdout=token),
        )
        self.assertIsNone(plan)
        self.assertEqual(plan_skip_reason(diagnostics), "no_subscription_sign_in")
        self.assertFalse(plan_failure_is_actionable(diagnostics))

    def test_older_cli_saying_not_logged_in_on_stderr_is_signed_out(self):
        from scripts.coding_discovery_tools.utils import plan_failure_is_actionable, plan_skip_reason
        plan, diagnostics, _ = self._detect(
            self._result(**self._NO_KEYCHAIN_ITEM),
            self._result(returncode=1, stderr="Not logged in. Run claude to sign in.\n"),
            self._result(returncode=1, stderr="Not logged in. Run claude to sign in.\n"),
        )
        self.assertIsNone(plan)
        self.assertEqual(plan_skip_reason(diagnostics), "signed_out")
        self.assertFalse(plan_failure_is_actionable(diagnostics))


if __name__ == "__main__":
    unittest.main()
