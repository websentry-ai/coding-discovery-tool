"""The brand a Cursor install reports is decided by its version, not its path.

Established from the vendor's own packages, downloaded and compared: the 3.32
Linux package creates a ``grok-build`` launcher unconditionally and keeps
``cursor`` only inside a conditional, while 3.31 creates ``cursor`` alone. The
3.32 macOS build ships as ``Grok Build.app``. So 3.32 is the first release that
is Grok Build, and the version says so on every platform.

No path does. The Linux package is called ``cursor`` and installs to
``/usr/share/cursor`` either side of the rename, and Windows keeps both its
install directory and ``Cursor.exe``, so before this change a machine running
Grok Build reported itself as Cursor on two of the three platforms. A path can
also disagree with the build at it: an in-place update can leave a copy of the
bundle under the old name holding current content, which was observed on a real
updated Mac.

A version that cannot be read must not rename anything, so each caller keeps
the answer it had without this rule.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools.cursor_brand import (  # noqa: E402
    CURSOR_NAME, GROK_BUILD_NAME, cursor_brand_for_version,
)


class ThreeThirtyTwoIsTheRenameBoundary(unittest.TestCase):
    """The rule itself, at and around the version the vendor renamed at."""

    def test_the_last_cursor_release_is_cursor(self):
        for version in ("3.31", "3.31.0", "3.31.7", "3.31.99"):
            self.assertEqual(CURSOR_NAME, cursor_brand_for_version(version), version)

    def test_the_first_grok_build_release_is_grok_build(self):
        for version in ("3.32", "3.32.0", "3.32.24"):
            self.assertEqual(GROK_BUILD_NAME, cursor_brand_for_version(version), version)

    def test_everything_older_is_cursor(self):
        for version in ("1.0.0", "2.9.9", "3.0.1", "3.9.0"):
            self.assertEqual(CURSOR_NAME, cursor_brand_for_version(version), version)

    def test_everything_newer_is_grok_build(self):
        for version in ("3.33.0", "3.100.0", "4.0.0", "10.1.2"):
            self.assertEqual(GROK_BUILD_NAME, cursor_brand_for_version(version), version)

    def test_a_minor_is_compared_as_a_number_not_a_string(self):
        """``3.9`` must not outrank ``3.32`` the way string order would."""
        self.assertEqual(CURSOR_NAME, cursor_brand_for_version("3.9.0"))
        self.assertEqual(GROK_BUILD_NAME, cursor_brand_for_version("3.320.0"))

    def test_a_whole_version_line_is_accepted(self):
        """The Linux probe can hand over a ``--version`` line rather than a bare
        version, so the leading ``N.N`` is what counts."""
        self.assertEqual(GROK_BUILD_NAME, cursor_brand_for_version("cursor 3.32.24 (abc)"))
        self.assertEqual(CURSOR_NAME, cursor_brand_for_version("cursor 3.31.7 (abc)"))

    def test_an_unreadable_version_keeps_the_callers_answer(self):
        """A failed version probe must not be able to rename a tool."""
        for version in (None, "", "unknown", "Unknown", "not a version", "x.y.z"):
            self.assertEqual("whatever the caller had",
                             cursor_brand_for_version(version, default="whatever the caller had"),
                             repr(version))

    def test_the_default_default_is_the_legacy_name(self):
        self.assertEqual(CURSOR_NAME, cursor_brand_for_version(None))


class AMacReportsTheBuildNotTheBundleName(unittest.TestCase):
    """The case seen on a real updated Mac: a bundle whose name and contents
    disagree, because an in-place update left a copy under the old name."""

    def _detector(self):
        from scripts.coding_discovery_tools.macos.cursor.cursor import MacOSCursorDetector
        return MacOSCursorDetector()

    def test_a_cursor_named_bundle_holding_a_grok_build_is_grok_build(self):
        d = self._detector()
        self.assertEqual(GROK_BUILD_NAME,
                         d.reported_name(Path("/Applications/Cursor.app"), "3.32.24"))

    def test_a_grok_build_named_bundle_holding_an_old_build_is_cursor(self):
        """A rollback leaves the new bundle name over an older build."""
        d = self._detector()
        self.assertEqual(CURSOR_NAME,
                         d.reported_name(Path("/Applications/Grok Build.app"), "3.31.7"))

    def test_without_a_version_the_bundle_name_still_answers(self):
        d = self._detector()
        self.assertEqual(CURSOR_NAME, d.reported_name(Path("/Applications/Cursor.app")))
        self.assertEqual(GROK_BUILD_NAME, d.reported_name(Path("/Applications/Grok Build.app")))

    def test_detect_reports_the_brand_its_version_says(self):
        """Through ``detect``, with only the plist read stubbed."""
        d = self._detector()
        bundle = Path("/Applications/Cursor.app")
        with mock.patch.object(type(d), "_resolve_app_path", return_value=bundle), \
             mock.patch.object(type(d), "get_version", return_value="3.32.24"):
            found = d.detect()
        self.assertEqual(GROK_BUILD_NAME, found["name"])
        self.assertEqual("3.32.24", found["version"])
        self.assertEqual(str(bundle), found["install_path"])

    def test_detect_reads_the_version_once(self):
        """The plist read is a subprocess; the name must not cost a second one."""
        d = self._detector()
        with mock.patch.object(type(d), "_resolve_app_path",
                               return_value=Path("/Applications/Grok Build.app")), \
             mock.patch.object(type(d), "get_version", return_value="3.32.24") as probe:
            d.detect()
        self.assertEqual(1, probe.call_count)


class ALinuxBoxReportsTheBrandToo(unittest.TestCase):
    """Before this change the Linux detector returned a hardcoded ``Cursor``, so a
    real 3.32 box reported the wrong brand -- confirmed by installing the real
    3.32 package on a Linux VM and running the detector against it."""

    def _module(self):
        from scripts.coding_discovery_tools.linux.cursor import cursor as mod
        return mod

    def _detect_with_version(self, version_line):
        """Drive the real ``detect`` on a box carrying the launcher only on PATH.

        The probe resolves the name itself before running it, and which resolver
        it uses depends on privilege, so both are stubbed along with the
        privilege check and the on-disk candidates. Left real, the result would
        depend on whether the host running the suite has Cursor installed.
        """
        mod = self._module()

        def fake_run_command(argv, *a, **kw):
            if argv[:1] == ["which"]:
                return "/usr/bin/cursor\n" if argv[1] in mod._BINARY_NAMES else ""
            if "--version" in argv:
                return version_line
            return ""

        resolve = lambda name: f"/usr/bin/{name}"  # noqa: E731
        with mock.patch.object(mod, "run_command", side_effect=fake_run_command), \
             mock.patch.object(mod, "_running_as_root", return_value=True), \
             mock.patch.object(mod, "_which_no_cwd", side_effect=resolve), \
             mock.patch.object(mod.shutil, "which", side_effect=resolve), \
             mock.patch.object(mod, "_SYSTEM_PATHS", []), \
             mock.patch.object(mod, "get_linux_user_homes", return_value=[]):
            return mod.LinuxCursorDetector().detect()

    def test_a_real_three_thirty_two_box_reports_grok_build(self):
        found = self._detect_with_version("3.32.24")
        self.assertEqual(GROK_BUILD_NAME, found["name"])
        self.assertEqual("3.32.24", found["version"])

    def test_a_three_thirty_one_box_still_reports_cursor(self):
        found = self._detect_with_version("3.31.7")
        self.assertEqual(CURSOR_NAME, found["name"])

    def test_an_unreadable_version_keeps_reporting_cursor(self):
        """No regression for a box whose launcher will not answer ``--version``."""
        found = self._detect_with_version("")
        self.assertEqual(CURSOR_NAME, found["name"])


class AWindowsBoxReportsTheBrandToo(unittest.TestCase):
    """Windows renamed nothing on disk -- not the install directory, not
    ``Cursor.exe`` -- so the version is the only signal it has."""

    def _module(self):
        from scripts.coding_discovery_tools.windows.cursor import cursor as mod
        return mod

    def _detect_with(self, version, has_exe=True):
        mod = self._module()
        root = Path("C:/Program Files/cursor")

        def fake_exists(self):
            name = self.name.lower()
            if name == "cursor.exe":
                return has_exe
            if name == "app":
                return not has_exe
            return True

        with mock.patch.object(mod.WindowsCursorDetector, "_get_search_paths",
                               return_value=[root]), \
             mock.patch.object(mod.WindowsCursorDetector, "_get_version_for_path",
                               return_value=version), \
             mock.patch.object(Path, "exists", fake_exists):
            return mod.WindowsCursorDetector().detect()

    def test_a_three_thirty_two_install_reports_grok_build(self):
        found = self._detect_with("3.32.24")
        self.assertEqual(GROK_BUILD_NAME, found["name"])

    def test_a_three_thirty_one_install_reports_cursor(self):
        self.assertEqual(CURSOR_NAME, self._detect_with("3.31.7")["name"])

    def test_an_install_found_without_an_exe_keeps_the_legacy_name(self):
        """Found by its resources alone, so there is no version to read."""
        found = self._detect_with(None, has_exe=False)
        self.assertEqual(CURSOR_NAME, found["name"])
        self.assertIsNone(found["version"])


class TheThreePlatformsAgree(unittest.TestCase):
    """The drift this change removes: the same product reporting two brands
    depending on which OS scanned it."""

    def test_one_version_gives_one_brand_everywhere(self):
        for version, expected in (("3.31.7", CURSOR_NAME), ("3.32.24", GROK_BUILD_NAME)):
            self.assertEqual(expected, cursor_brand_for_version(version), version)

    def test_every_cursor_detector_shares_the_one_rule(self):
        """A platform that grew its own copy of the rule would drift again."""
        import inspect
        from scripts.coding_discovery_tools.linux.cursor import cursor as linux_mod
        from scripts.coding_discovery_tools.macos.cursor import cursor as macos_mod
        from scripts.coding_discovery_tools.windows.cursor import cursor as windows_mod
        for mod in (linux_mod, macos_mod, windows_mod):
            source = inspect.getsource(mod)
            self.assertIn("cursor_brand_for_version", source, mod.__name__)
            # The literal must live in the shared rule, not be re-hardcoded here.
            self.assertNotIn('"3.32"', source, mod.__name__)


if __name__ == "__main__":
    unittest.main()
