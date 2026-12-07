"""install.ps1 run as SYSTEM must not let the logged-on user's profile reach git or python."""
import re
import unittest
from pathlib import Path

INSTALL_PS1 = Path(__file__).resolve().parents[1] / "install.ps1"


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


if __name__ == "__main__":
    unittest.main()
