"""relative_depth must give the same answer as len(relative_to(...).parts).

The walkers use it in place of ``relative_to`` to cap how deep they go, so any
difference would change what a scan reports. Each case is checked against
``relative_to`` itself on the matching pure path flavour, which lets the
Windows rules run on every OS.
"""

import os
import random
import sys
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.coding_discovery_tools.path_depth import relative_depth  # noqa: E402


def _expected(item, root, windows):
    flavour = PureWindowsPath if windows else PurePosixPath
    return len(flavour(item).relative_to(root).parts)


class _OracleMixin:
    def assertSameAsRelativeTo(self, item, root, windows):
        try:
            expected = _expected(item, root, windows)
        except ValueError:
            with self.assertRaises(ValueError, msg=f"{item!r} under {root!r}"):
                relative_depth(item, root, windows=windows)
            return
        self.assertEqual(
            relative_depth(item, root, windows=windows), expected,
            f"{item!r} under {root!r} (windows={windows})",
        )


class PosixDepthTest(_OracleMixin, unittest.TestCase):
    def test_depth_below_root(self):
        self.assertEqual(relative_depth("/home/dev/repo/.cursor", "/home/dev", windows=False), 2)
        self.assertEqual(relative_depth("/home/dev/a", "/home/dev", windows=False), 1)

    def test_item_equal_to_root_is_zero(self):
        self.assertEqual(relative_depth("/home/dev", "/home/dev", windows=False), 0)
        self.assertEqual(relative_depth("/", "/", windows=False), 0)

    def test_filesystem_root(self):
        self.assertEqual(relative_depth("/a/b/c", "/", windows=False), 3)

    def test_trailing_and_doubled_separators(self):
        for item, root in [
            ("/home/dev/a/b/", "/home/dev"),
            ("/home/dev/a/b", "/home/dev/"),
            ("/home/dev/a/b/", "/home/dev/"),
            ("/home//dev/a//b", "/home/dev"),
            ("/home/dev/./a/b", "/home/dev/."),
            ("/home/dev/", "/home/dev"),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=False)

    def test_not_under_root_raises(self):
        for item, root in [
            ("/home/other/a", "/home/dev"),
            ("/home/devx/a", "/home/dev"),  # shares a string prefix, not a parent
            ("/home", "/home/dev"),
            ("home/dev/a", "/home/dev"),  # relative item, absolute root
            ("/home/dev/a", "home/dev"),
        ]:
            with self.assertRaises(ValueError, msg=f"{item!r} under {root!r}"):
                relative_depth(item, root, windows=False)
            self.assertSameAsRelativeTo(item, root, windows=False)

    def test_case_matters_on_posix(self):
        with self.assertRaises(ValueError):
            relative_depth("/Home/Dev/a", "/home/dev", windows=False)

    def test_backslash_is_part_of_a_name_on_posix(self):
        self.assertSameAsRelativeTo("/home/dev/a\\b", "/home/dev", windows=False)
        self.assertEqual(relative_depth("/home/dev/a\\b", "/home/dev", windows=False), 1)

    def test_double_slash_anchor(self):
        # POSIX keeps a leading "//" as its own anchor, so "//x" is not under "/".
        for item, root in [
            ("//server/file", "/"),
            ("//", "/"),
            ("/a", "//"),
            ("//server/file", "//server"),
            ("//server/file", "//"),
            ("///a/b", "/"),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=False)
        with self.assertRaises(ValueError):
            relative_depth("//server/file", "/", windows=False)
        self.assertEqual(relative_depth("//server/file", "//server", windows=False), 1)

    def test_relative_paths(self):
        for item, root in [("a/b/c", "a"), ("a/b", "."), (".", "."), ("a", "."), ("a", "b")]:
            self.assertSameAsRelativeTo(item, root, windows=False)

    def test_accepts_path_objects(self):
        item, root = PurePosixPath("/home/dev/x/y"), PurePosixPath("/home/dev")
        self.assertEqual(relative_depth(item, root, windows=False), 2)
        self.assertEqual(relative_depth(item, "/home/dev", windows=False), 2)


class WindowsDepthTest(_OracleMixin, unittest.TestCase):
    def test_depth_below_root(self):
        self.assertEqual(
            relative_depth(r"C:\Users\dev\repo\.cursor", r"C:\Users\dev", windows=True), 2
        )

    def test_case_insensitive(self):
        for item, root in [
            (r"C:\Users\Dev\Repo", r"c:\users\dev"),
            (r"c:\users\dev\repo", r"C:\USERS\DEV"),
            (r"C:\Users\İsmail\x", r"c:\users\i̇smail"),  # str.lower, like pathlib
        ]:
            self.assertSameAsRelativeTo(item, root, windows=True)
        self.assertEqual(relative_depth(r"C:\Users\Dev\Repo", r"c:\users\dev", windows=True), 1)

    def test_either_slash(self):
        for item, root in [
            ("C:/Users/dev/a/b", r"C:\Users\dev"),
            (r"C:\Users\dev\a\b", "C:/Users/dev"),
            (r"C:/Users\dev/a\b", r"c:\users/DEV"),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=True)
            self.assertEqual(relative_depth(item, root, windows=True), 2)

    def test_item_equal_to_root_is_zero(self):
        self.assertEqual(relative_depth(r"C:\Users\dev", "c:/users/dev", windows=True), 0)
        self.assertEqual(relative_depth("C:\\", "c:/", windows=True), 0)

    def test_trailing_separators(self):
        for item, root in [
            ("C:\\Users\\dev\\a\\", "C:\\Users\\dev"),
            ("C:\\Users\\dev\\a", "C:\\Users\\dev\\"),
            ("C:/Users/dev/a/", "C:/Users/dev/"),
            ("C:\\Users\\\\dev\\a", "C:\\Users\\dev"),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=True)

    def test_drive_root(self):
        self.assertEqual(relative_depth(r"C:\a\b", "C:\\", windows=True), 2)

    def test_unc_share(self):
        for item, root in [
            (r"\\server\share\dev\a", r"\\server\share"),
            (r"\\server\share\dev\a", r"\\SERVER\share\dev"),
            (r"\\server\other\dev", r"\\server\share"),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=True)

    def test_root_without_drive(self):
        # "\\" is rooted but has no drive, so a UNC or drive path is not under it.
        for item, root in [
            (r"\\server\share\Dev", "\\"),
            (r"C:\a", "\\"),
            (r"\a\b", "\\"),
            (r"\a\b", r"\a"),
            ("/a/b", "/"),
            (r"\\server\share\Dev", r"\server"),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=True)
        with self.assertRaises(ValueError):
            relative_depth(r"\\server\share\Dev", "\\", windows=True)

    def test_not_under_root_raises(self):
        for item, root in [
            (r"D:\Users\dev\a", r"C:\Users\dev"),
            (r"C:\Users\devx\a", r"C:\Users\dev"),
            (r"C:\Users", r"C:\Users\dev"),
            (r"Users\dev\a", r"C:\Users\dev"),
        ]:
            with self.assertRaises(ValueError, msg=f"{item!r} under {root!r}"):
                relative_depth(item, root, windows=True)
            self.assertSameAsRelativeTo(item, root, windows=True)

    def test_drive_relative_and_dot_roots(self):
        for item, root in [
            ("C:foo\\bar", "C:"),
            ("C:\\foo", "C:"),
            ("foo\\bar", "."),
            ("C:\\foo", "."),
        ]:
            self.assertSameAsRelativeTo(item, root, windows=True)

    def test_accepts_path_objects(self):
        item, root = PureWindowsPath(r"C:\Users\Dev\x\y"), PureWindowsPath(r"c:\users\dev")
        self.assertEqual(relative_depth(item, root, windows=True), 2)


class RunningOsDepthTest(unittest.TestCase):
    """Default rules follow the OS, with real Path objects as the walkers pass them."""

    def test_real_paths(self):
        root = Path.home()
        item = root / "repo" / ".cursor" / "rules"
        self.assertEqual(relative_depth(item, root), len(item.relative_to(root).parts))
        self.assertEqual(relative_depth(root, root), 0)
        with self.assertRaises(ValueError):
            relative_depth(root.parent, root)

    def test_default_rules_match_os(self):
        if os.name == "nt":
            self.assertEqual(relative_depth("C:/A/b", "c:\\a"), 1)
        else:
            with self.assertRaises(ValueError):
                relative_depth("/A/b", "/a")


class RandomizedDepthTest(_OracleMixin, unittest.TestCase):
    """Many generated pairs, so cases nobody thought to list are covered too."""

    NAMES = ["a", "A", "b", "dev", "Dev", "ab", ".", "..", "x y", "ß", "İ", "c:", "C:x", "?", "UNC"]

    def _path(self, rng, windows):
        anchors = (["C:\\", "c:/", "D:\\", "\\\\srv\\share\\", "\\", "/", "\\\\?\\C:\\", "C:", ""] if windows else ["/", "//", "///", ""])
        seps = ["\\", "/", "\\\\"] if windows else ["/", "//"]
        parts = [rng.choice(self.NAMES) for _ in range(rng.randint(0, 4))]
        path = rng.choice(anchors)
        for i, part in enumerate(parts):
            path += part + (rng.choice(seps) if i < len(parts) - 1 else "")
        if parts and rng.random() < 0.2:
            path += rng.choice(seps)
        return path or "."

    def test_matches_relative_to(self):
        rng = random.Random(7647)
        for windows in (False, True):
            for _ in range(3000):
                root = self._path(rng, windows)
                if rng.random() < 0.6:
                    # Most pairs should be nested, or the test only covers mismatches.
                    tail = self._path(rng, windows).lstrip("\\/")
                    tail = tail if not windows else tail.split(":")[-1].lstrip("\\/")
                    item = root.rstrip("\\/") + ("\\" if windows else "/") + tail
                else:
                    item = self._path(rng, windows)
                self.assertSameAsRelativeTo(item, root, windows=windows)


if __name__ == "__main__":
    unittest.main()
