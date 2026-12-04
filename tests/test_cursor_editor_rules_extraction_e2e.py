"""The Cursor editor extractors, executed against a real project tree.

These extractors were covered only by searching their source text, so a round of
review that moved the legacy ``.cursorrules`` read into its own marker handler
could cut the enclosing method in half -- orphaning the AGENTS.md sweeps and
leaving an undefined name behind -- with the whole suite still green. Reading the
source proves a call is written; only running it proves the project comes back.

So each test here drives ``_extract_project_level_rules`` over a temp tree and
asserts on the files it actually collects.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.coding_discovery_tools.macos.cursor.cursor_rules_extractor import (
    MacOSCursorRulesExtractor,
)
from scripts.coding_discovery_tools.windows.cursor.cursor_rules_extractor import (
    WindowsCursorRulesExtractor,
)
from scripts.coding_discovery_tools.macos.cursor_cli.cursor_cli_rules_extractor import (
    MacOSCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools.windows.cursor_cli.cursor_cli_rules_extractor import (
    WindowsCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools.linux.cursor_cli.cursor_cli_rules_extractor import (
    LinuxCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools import project_dir_index

# Both extractors are pure-Python path walks, so each runs here; the Windows one
# is exercised for its logic, not for Windows path semantics.
EDITOR_EXTRACTORS = (
    ("macOS", MacOSCursorRulesExtractor),
    ("Windows", WindowsCursorRulesExtractor),
)


# The CLI reads the same project files, so the legacy marker reaches it the same
# way; the Grok CLI runs these extractors too.
CLI_EXTRACTORS = (
    ("macOS CLI", MacOSCursorCliRulesExtractor),
    ("Windows CLI", WindowsCursorCliRulesExtractor),
)


# Each platform's "is this directly in a home" helper describes that platform's
# own layout, so only the running platform's extractors can be driven here. CI
# covers the other two.
PLATFORM_EXTRACTORS = {
    "darwin": (("macOS", MacOSCursorRulesExtractor),
               ("macOS CLI", MacOSCursorCliRulesExtractor)),
    "linux": (("Linux CLI", LinuxCursorCliRulesExtractor),),
    "win32": (("Windows", WindowsCursorRulesExtractor),
              ("Windows CLI", WindowsCursorCliRulesExtractor)),
}


def project_tree():
    """A temp tree under the home directory, where a real project would live.

    Not the default temp location: on macOS that is under ``/var/folders``, which
    the extractor's own system-path guard excludes, so a fixture planted there
    reports nothing and proves nothing.
    """
    return tempfile.TemporaryDirectory(dir=str(Path.home()))


def collected(extractor_cls, root: Path):
    """``{project root: sorted file names}`` for one real run of the extractor."""
    projects = {}
    extractor_cls()._extract_project_level_rules(root, projects)
    return {k: sorted(r["file_name"] for r in v) for k, v in projects.items()}


def plant(root: Path, rel: str, body: str = "rule body") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


class ADirectoryProjectReportsEveryRulesFile(unittest.TestCase):
    """A project with a ``.cursor`` directory: the directory's own rules, the
    root AGENTS.md beside it, and a nested one in a subdirectory."""

    def test_every_rules_file_in_the_project_is_collected(self):
        for label, cls in EDITOR_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/AGENTS.md")
                plant(root, "repo/service/AGENTS.md")

                found = collected(cls, root)

                self.assertEqual(
                    sorted(found.get(str(root / "repo"), [])),
                    ["AGENTS.md", "house.mdc"],
                    "the directory rules and the root AGENTS.md both belong to the project",
                )
                self.assertIn(
                    str(root / "repo" / "service"), found,
                    "a nested AGENTS.md is its own project and must not be dropped",
                )


class ALegacyOnlyProjectIsFound(unittest.TestCase):
    """No ``.cursor`` directory anywhere -- only the legacy file."""

    def test_the_project_is_reported(self):
        for label, cls in EDITOR_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "legacy-repo/.cursorrules")

                self.assertEqual(
                    collected(cls, root),
                    {str(root / "legacy-repo"): [".cursorrules"]},
                )


class AProjectHoldingBothReportsEachFileOnce(unittest.TestCase):
    """The legacy file beside a ``.cursor`` directory.

    Both the directory callback and the marker handler see this project, and
    ``add_rule_to_project`` appends without deduping, so a stray second read
    would show up here as a repeated file name.
    """

    def test_the_legacy_file_is_not_collected_twice(self):
        for label, cls in EDITOR_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/.cursorrules")

                names = collected(cls, root).get(str(root / "repo"), [])

                self.assertEqual(
                    names, [".cursorrules", "house.mdc"],
                    "each file once: a project holding both is still one project",
                )


class TheWalkSurvivesAnUnreadableProject(unittest.TestCase):
    """A directory the scan cannot read must not abort the rest of the walk."""

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    @unittest.skipIf(os.geteuid() == 0, "root reads an unreadable directory anyway")
    def test_a_later_project_is_still_reported(self):
        for label, cls in EDITOR_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                blocked = plant(root, "a-blocked/.cursorrules").parent
                plant(root, "z-readable/.cursorrules")
                os.chmod(blocked, 0o000)
                try:
                    found = collected(cls, root)
                finally:
                    os.chmod(blocked, 0o755)

                self.assertIn(str(root / "z-readable"), found)


class ASymlinkedLegacyFileIsStillCollected(unittest.TestCase):
    """``.cursorrules`` kept as a link to a rules file elsewhere in the repo.

    The shared marker index judges the link itself and so never dispatches one,
    which is deliberate -- a link is a way out of the scan root. The project's own
    ``.cursor`` directory callback reads it instead, which is where this read
    always lived.
    """

    @unittest.skipIf(os.name == "nt", "creating a symlink on Windows needs privilege")
    def test_the_linked_file_is_reported(self):
        for label, cls in EDITOR_EXTRACTORS + CLI_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                project_dir_index.clear_cache()
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/shared/rules.md", "legacy body")
                (root / "repo" / ".cursorrules").symlink_to(Path("shared/rules.md"))

                names = collected(cls, root).get(str(root / "repo"), [])

                self.assertIn(
                    ".cursorrules", names,
                    "a linked legacy file is in use and has to be reported",
                )
                self.assertEqual(
                    names.count(".cursorrules"), 1,
                    "the directory callback is the only route that reads it",
                )

    @unittest.skipIf(os.name == "nt", "creating a symlink on Windows needs privilege")
    def test_a_link_out_of_the_project_is_refused(self):
        """A root scan reads every home, so a link planted in one project would
        otherwise report another account's file as that project's rules."""
        for label, cls in EDITOR_EXTRACTORS + CLI_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                project_dir_index.clear_cache()
                root = Path(tmp)
                plant(root, "elsewhere/secret.txt", "another account's file")
                plant(root, "repo/.cursor/rules/house.mdc")
                (root / "repo" / ".cursorrules").symlink_to(root / "elsewhere" / "secret.txt")

                names = collected(cls, root).get(str(root / "repo"), [])

                self.assertNotIn(".cursorrules", names,
                                 "a link out of the project was followed")


class ACaseVariantFollowsTheFilesystem(unittest.TestCase):
    """``.CursorRules`` is the same file to Windows and APFS, another to Linux.

    The read this route replaced built the path and called ``exists()``, matching
    whatever the filesystem matched, so the index folds case exactly where that
    read did. Both semantics are driven here rather than left to whichever
    platform happens to run the suite.
    """

    def test_a_folding_filesystem_collects_it_once(self):
        for label, cls in EDITOR_EXTRACTORS + CLI_EXTRACTORS:
            for name in (".CursorRules", ".CURSORRULES"):
                with self.subTest(extractor=label, spelling=name), project_tree() as tmp:
                    project_dir_index.clear_cache()
                    root = Path(tmp)
                    plant(root, "repo/.cursor/rules/house.mdc")
                    plant(root, f"repo/{name}")
                    with mock.patch.object(project_dir_index, "_FOLD_MARKER_CASE", True):
                        names = collected(cls, root).get(str(root / "repo"), [])
                    legacy = [n for n in names if n.lower() == ".cursorrules"]
                    self.assertEqual(len(legacy), 1, f"collected {legacy}")

    def test_a_case_sensitive_filesystem_matches_the_name_exactly(self):
        """Asserted on the index itself: the extractors reach it through routes
        that differ per platform, while the marker rule is one rule.
        """
        for name, folded, dispatched in ((".cursorrules", False, True),
                                         (".CursorRules", False, False),
                                         ("OpenCode.json", False, False),
                                         ("opencode.json", False, True)):
            with self.subTest(spelling=name), project_tree() as tmp:
                project_dir_index.clear_cache()
                root = Path(tmp)
                plant(root, f"repo/{name}")
                seen = []
                with mock.patch.object(project_dir_index, "_FOLD_MARKER_CASE", folded):
                    project_dir_index.dispatch_file_matches(
                        root, root, lambda p: False, "case-test",
                        {".cursorrules", "opencode.json"}, seen.append,
                    )
                self.assertEqual(bool(seen), dispatched, f"{name} -> {seen}")


class AUserLevelLegacyFileIsNotAProject(unittest.TestCase):
    """``~/.cursorrules`` belongs to the user, not to a project.

    The marker route indexes files by name, so it reaches this one as readily as
    a project's. Reported project-scope it would invent a project rooted at the
    whole home -- and on Linux and Windows nothing in the walk prunes it, so the
    handler is the only place that can refuse it.
    """

    def test_nothing_is_reported_for_it(self):
        self.assertIn(sys.platform, PLATFORM_EXTRACTORS,
                      "this platform's extractors are not covered")
        legacy = Path.home() / ".cursorrules"
        if not legacy.exists():   # never clobber a real one
            legacy.write_text("user level body")
            self.addCleanup(legacy.unlink)

        for label, cls in PLATFORM_EXTRACTORS[sys.platform]:
            with self.subTest(extractor=label):
                projects = {}
                cls()._extract_legacy_rules_file(legacy, projects)
                self.assertEqual(
                    projects, {},
                    "a home-level legacy file is not a project's rules file",
                )


if __name__ == "__main__":
    unittest.main()
