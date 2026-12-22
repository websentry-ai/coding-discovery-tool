"""An elevated Windows scan never runs a tool binary from a folder a standard user can write.

As SYSTEM, a version probe of ``C:\\Users\\<user>\\...\\claude.exe`` runs whatever that user
put there. Only Program Files and System32 binaries may run; the rest report no version.
A non-elevated scan runs exactly what it ran before.
"""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.coding_discovery_tools import utils
from scripts.coding_discovery_tools.windows.claude_code.claude_code import WindowsClaudeDetector
from scripts.coding_discovery_tools.windows.codex.codex import WindowsCodexDetector
from scripts.coding_discovery_tools.windows.copilot_cli.copilot_cli import WindowsCopilotCliDetector
from scripts.coding_discovery_tools.windows.cursor_cli.cursor_cli import WindowsCursorCliDetector
from scripts.coding_discovery_tools.windows.gemini_cli.gemini_cli import WindowsGeminiCliDetector
from scripts.coding_discovery_tools.windows.openclaw.detect_openclaw import WindowsOpenClawDetector
from scripts.coding_discovery_tools.windows.opencode.opencode import WindowsOpenCodeDetector

_MOD = "scripts.coding_discovery_tools.utils"
_DONE = subprocess.CompletedProcess([], 0, stdout="1.2.3", stderr="")


class ElevatedWindowsScanExecGate(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        root = Path(self.tmp)
        self.program_files = root / "Program Files"
        self.profile_exe = self._touch(root / "Users" / "bob" / ".local" / "bin" / "claude.exe")
        self.admin_exe = self._touch(self.program_files / "ClaudeCode" / "claude.exe")
        self.elevated = True
        self.admin_only_acl = True
        for target, kwargs in (
            ("platform.system", {"return_value": "Windows"}),
            ("_running_as_root", {"side_effect": lambda: self.elevated}),
            ("_trusted_program_files_roots", {"side_effect": lambda: [str(self.program_files)]}),
            ("_windows_system_dir", {"return_value": None}),
            ("_only_admins_can_write", {"side_effect": lambda path: self.admin_only_acl}),
        ):
            p = patch(f"{_MOD}.{target}", **kwargs)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def _touch(path: Path) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
        return str(path)

    def test_profile_binary_is_not_run(self):
        with patch(f"{_MOD}.subprocess.run", return_value=_DONE) as run:
            self.assertIsNone(utils.run_command([self.profile_exe, "--version"]))
        run.assert_not_called()

    def test_program_files_binary_still_runs(self):
        with patch(f"{_MOD}.subprocess.run", return_value=_DONE) as run:
            self.assertEqual(utils.run_command([self.admin_exe, "--version"]), "1.2.3")
        self.assertEqual(run.call_args.args[0], [self.admin_exe, "--version"])

    def test_program_files_binary_a_user_can_write_is_not_run(self):
        self.admin_only_acl = False
        with patch(f"{_MOD}.subprocess.run", return_value=_DONE) as run:
            self.assertIsNone(utils.run_command([self.admin_exe, "--version"]))
        run.assert_not_called()

    def test_unelevated_scan_runs_profile_binary_unchanged(self):
        self.elevated = False
        with patch(f"{_MOD}.subprocess.run", return_value=_DONE) as run:
            self.assertEqual(utils.run_command([self.profile_exe, "--version"]), "1.2.3")
        self.assertEqual(run.call_args.args[0], [self.profile_exe, "--version"])
        self.assertEqual(utils.safe_shell_argv(["codex", "--version"]), ["codex", "--version"])

    def test_no_detector_shells_out_to_a_profile_binary(self):
        probes = {
            "claude": lambda: WindowsClaudeDetector().get_version(),
            "claude by path": lambda: WindowsClaudeDetector().get_version(self.profile_exe),
            "codex": lambda: WindowsCodexDetector().get_version(),
            "gemini": lambda: WindowsGeminiCliDetector().get_version(),
            "opencode": lambda: WindowsOpenCodeDetector().get_version(),
            "cursor-agent": lambda: WindowsCursorCliDetector().get_version(),
            "cursor-agent by path": lambda: WindowsCursorCliDetector().get_version(self.profile_exe),
            "copilot": lambda: WindowsCopilotCliDetector().get_version(),
            "copilot by path": lambda: WindowsCopilotCliDetector().get_version(self.profile_exe),
            "openclaw": lambda: WindowsOpenClawDetector().get_version(),
            "openclaw by path": lambda: WindowsOpenClawDetector().get_version(self.profile_exe),
        }
        for name, probe in probes.items():
            with self.subTest(name), \
                    patch(f"{_MOD}.shutil.which", return_value=self.profile_exe), \
                    patch("scripts.coding_discovery_tools.windows_extraction_helpers._running_as_local_system",
                          return_value=True), \
                    patch("subprocess.run", return_value=_DONE) as run:
                self.assertIsNone(probe())
                run.assert_not_called()

    def test_shell_probe_runs_an_admin_only_binary_by_its_path(self):
        with patch(f"{_MOD}.shutil.which", return_value=self.admin_exe), \
                patch("subprocess.run", return_value=_DONE) as run:
            self.assertEqual(WindowsCodexDetector().get_version(), "1.2.3")
        self.assertEqual(run.call_args.args[0], [self.admin_exe, "--version"])

    def test_shell_probe_skips_a_path_cmd_would_parse(self):
        odd = os.path.join(os.path.dirname(self.admin_exe), "a&b", "codex.cmd")
        with patch(f"{_MOD}.shutil.which", return_value=odd), \
                patch("subprocess.run", return_value=_DONE) as run:
            self.assertIsNone(WindowsCodexDetector().get_version())
        run.assert_not_called()

    def test_shell_probe_with_nothing_on_path_runs_nothing(self):
        with patch(f"{_MOD}.shutil.which", return_value=None), \
                patch("subprocess.run", return_value=_DONE) as run:
            self.assertIsNone(WindowsGeminiCliDetector().get_version())
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
