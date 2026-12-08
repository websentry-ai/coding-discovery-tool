"""install.ps1 run as SYSTEM must not let the logged-on user's profile reach git or python."""
import re
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.coding_discovery_tools.windows.claude_code import claude_code

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALL_PS1 = REPO_ROOT / "install.ps1"
SCRIPTS = REPO_ROOT / "scripts" / "coding_discovery_tools"


class SystemProfileOrderTest(unittest.TestCase):
    def setUp(self):
        self.text = INSTALL_PS1.read_text(encoding="utf-8")

    def test_profile_switch_comes_after_git_and_the_python_probe(self):
        switch = self.text.index("$env:USERPROFILE  = $UserDir")
        self.assertLess(self.text.index("if (-not (Get-Repository))"), switch)
        self.assertLess(self.text.index("$pythonCmd = Get-PythonCommand"), switch)

    def test_python_skips_the_user_site_directory(self):
        lines = re.findall(r"(?m)^\s*\$pythonArgs = @\(.*$", self.text)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIn('@("-s", "-m", ', line)


class ScannerChildProcessTest(unittest.TestCase):
    """The scan inherits the user's profile env, so its children must not read that profile's config."""

    def _argv_literals(self, program):
        for path in SCRIPTS.rglob("*.py"):
            for match in re.finditer(rf'\[\s*"{program}",\s*"([^"]+)"', path.read_text(encoding="utf-8")):
                yield path.name, match.group(1)

    def test_system_scan_points_curl_at_an_empty_curlrc(self):
        install = INSTALL_PS1.read_text(encoding="utf-8")
        switch = install.index("$env:USERPROFILE  = $UserDir")
        system = install.index('if ($CurrentID -eq "NT AUTHORITY\\SYSTEM")')
        self.assertIn('foreach ($rc in ".curlrc", "_curlrc")', install)
        for line in ("(Join-Path $TEMP_DIR $rc)", "$env:CURL_HOME    = $TEMP_DIR"):
            self.assertLess(system, install.index(line))
            self.assertLess(install.index(line), switch)

    def test_every_powershell_skips_the_profile(self):
        for name, first in self._argv_literals("powershell"):
            self.assertEqual(first, "-NoProfile", f"powershell in {name} must pass -NoProfile")

    def test_npx_never_runs_as_system(self):
        with patch("scripts.coding_discovery_tools.windows_extraction_helpers._running_as_local_system",
                   return_value=True), \
             patch.object(claude_code, "run_command", return_value=None) as run:
            self.assertIsNone(claude_code.WindowsClaudeDetector().get_version())
        self.assertNotIn("npx", [call.args[0][0] for call in run.call_args_list])


if __name__ == "__main__":
    unittest.main()
