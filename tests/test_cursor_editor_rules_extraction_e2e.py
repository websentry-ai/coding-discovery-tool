"""The Cursor rules extractors, executed against a real project tree."""

import contextlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.coding_discovery_tools import cursor_rules_helpers
from scripts.coding_discovery_tools import project_dir_index
from scripts.coding_discovery_tools.cursor_rules_helpers import (
    is_user_scope_rules_file,
    legacy_rules_file_is_readable,
)
from scripts.coding_discovery_tools.macos.cursor.cursor_rules_extractor import (
    MacOSCursorRulesExtractor,
)
from scripts.coding_discovery_tools.macos.cursor_cli.cursor_cli_rules_extractor import (
    MacOSCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools.windows.cursor.cursor_rules_extractor import (
    WindowsCursorRulesExtractor,
)
from scripts.coding_discovery_tools.windows.cursor_cli.cursor_cli_rules_extractor import (
    WindowsCursorCliRulesExtractor,
)
from scripts.coding_discovery_tools.linux.cursor import (
    cursor_rules_extractor as linux_editor_mod,
)
from scripts.coding_discovery_tools.linux.cursor_cli import (
    cursor_cli_rules_extractor as linux_cli_mod,
)


def _rooted(cls):
    """macOS and Windows take the search root as an argument."""
    def drive(root, projects):
        cls()._extract_project_level_rules(root, projects)
    return drive


def _homed(mod, cls):
    """The Linux extractors walk the user homes they discover, so the tree under."""
    def drive(root, projects):
        with mock.patch.object(mod, "get_linux_user_homes", return_value=[root]):
            cls()._extract_project_level_rules(projects)
    return drive


#: Every extractor that collects project rules on this platform.
ALL_EXTRACTORS = {
    "darwin": (("macOS", _rooted(MacOSCursorRulesExtractor)),
               ("macOS CLI", _rooted(MacOSCursorCliRulesExtractor))),
    "linux": (("Linux", _homed(linux_editor_mod, linux_editor_mod.LinuxCursorRulesExtractor)),
              ("Linux CLI", _homed(linux_cli_mod, linux_cli_mod.LinuxCursorCliRulesExtractor))),
    "win32": (("Windows", _rooted(WindowsCursorRulesExtractor)),
              ("Windows CLI", _rooted(WindowsCursorCliRulesExtractor))),
}.get(sys.platform, ())

#: Every extractor that collects AGENTS.md: the editors on their own sweep, the
#: CLI extractors through the shared marker index. The Linux editor is the one
#: left out -- it has no such sweep, so asserting it would be wrong.
AGENTS_EXTRACTORS = {
    "darwin": (("macOS", _rooted(MacOSCursorRulesExtractor)),
               ("macOS CLI", _rooted(MacOSCursorCliRulesExtractor))),
    "linux": (("Linux CLI", _homed(linux_cli_mod, linux_cli_mod.LinuxCursorCliRulesExtractor)),),
    "win32": (("Windows", _rooted(WindowsCursorRulesExtractor)),
              ("Windows CLI", _rooted(WindowsCursorCliRulesExtractor))),
}.get(sys.platform, ())

#: The extractors that reach ``AGENTS.md`` through the shared marker index, so a
#: project keeping one and nothing else is still found. The editors do not: their
#: sweep runs from a ``.cursor`` directory, so a project without one is invisible
#: to them -- as it is on staging, and not this change's to fix.
STANDALONE_AGENTS_EXTRACTORS = tuple(
    e for e in AGENTS_EXTRACTORS if e[0].endswith("CLI")
)

#: The extractors that find the legacy file through the shared marker index. The
#: Linux editor keeps its own walk and compares the name itself, so folding case
#: is not its rule to follow.
MARKER_EXTRACTORS = tuple(e for e in ALL_EXTRACTORS if e[0] != "Linux")

#: The classes whose project-rules read is a marker handler that can be called
#: directly, with the handler's name: the CLI extractors take ``AGENTS.md`` on
#: the same route, so theirs is not named for the legacy file alone.
HANDLER_CLASSES = {
    "darwin": (("macOS", MacOSCursorRulesExtractor, "_extract_legacy_rules_file"),
               ("macOS CLI", MacOSCursorCliRulesExtractor, "_extract_project_rules_file")),
    "linux": (("Linux CLI", linux_cli_mod.LinuxCursorCliRulesExtractor,
               "_extract_project_rules_file"),),
    "win32": (("Windows", WindowsCursorRulesExtractor, "_extract_legacy_rules_file"),
              ("Windows CLI", WindowsCursorCliRulesExtractor, "_extract_project_rules_file")),
}.get(sys.platform, ())

#: The handlers that are dispatched ``AGENTS.md``: the CLI ones. The editors
#: take the legacy name alone, so handing theirs an AGENTS.md would test a call
#: they never receive.
AGENTS_HANDLER_CLASSES = tuple(h for h in HANDLER_CLASSES if h[0].endswith("CLI"))

POSIX_ONLY = unittest.skipIf(os.name == "nt", "creating a symlink on Windows needs privilege")


def project_tree():
    """A temp tree under the home directory, where a real project would live."""
    return tempfile.TemporaryDirectory(dir=str(Path.home()))


def collected(drive, root: Path):
    """``{project root: sorted file names}`` for one real run of the extractor."""
    project_dir_index.clear_cache()
    projects = {}
    drive(root, projects)
    return {k: sorted(r["file_name"] for r in v) for k, v in projects.items()}


def plant(root: Path, rel: str, body: str = "rule body") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


class ADirectoryProjectReportsEveryRulesFile(unittest.TestCase):
    """A project with a ``.cursor`` directory: the directory's own rules, the."""

    def test_every_rules_file_in_the_project_is_collected(self):
        if not AGENTS_EXTRACTORS:
            self.skipTest("no extractor on this platform sweeps AGENTS.md")
        for label, drive in AGENTS_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/AGENTS.md")
                plant(root, "repo/service/AGENTS.md")

                found = collected(drive, root)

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
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "legacy-repo/.cursorrules")

                self.assertEqual(
                    collected(drive, root),
                    {str(root / "legacy-repo"): [".cursorrules"]},
                )


class AProjectHoldingBothReportsEachFileOnce(unittest.TestCase):
    """The legacy file beside a ``.cursor`` directory."""

    def test_the_legacy_file_is_not_collected_twice(self):
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/.cursorrules")

                names = collected(drive, root).get(str(root / "repo"), [])

                self.assertEqual(
                    sorted(names), [".cursorrules", "house.mdc"],
                    "each file once: a project holding both is still one project",
                )


class ASymlinkedLegacyFileIsStillCollected(unittest.TestCase):
    """``.cursorrules`` kept as a link to a rules file elsewhere."""

    @POSIX_ONLY
    def test_the_linked_file_is_reported(self):
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/shared/rules.md", "legacy body")
                (root / "repo" / ".cursorrules").symlink_to(Path("shared/rules.md"))

                names = collected(drive, root).get(str(root / "repo"), [])

                self.assertIn(".cursorrules", names,
                              "a linked legacy file is in use and has to be reported")
                self.assertEqual(names.count(".cursorrules"), 1,
                                 "the directory callback is the only route that reads it")

class ALinkedLegacyFileOffACanonicalHomeIsContained(unittest.TestCase):
    r"""A repo kept outside every home -- ``C:\dev\app``, ``/srv/app``."""

    @POSIX_ONLY
    def test_a_link_out_of_the_projects_own_home_is_still_refused(self):
        """The guard the case above must not undo."""
        with tempfile.TemporaryDirectory() as outside:
            secret = Path(outside) / "secret.txt"
            secret.write_text("another account's file")

            with project_tree() as tmp:
                repo = Path(tmp) / "repo"
                repo.mkdir()
                legacy = repo / ".cursorrules"
                legacy.symlink_to(secret)

                self.assertFalse(
                    legacy_rules_file_is_readable(legacy),
                    "a link out of the home that owns the project was followed",
                )


class ACaseVariantFollowsTheFilesystem(unittest.TestCase):
    """``.CursorRules`` is the same file to Windows and APFS, another to Linux."""

    @unittest.skipIf(sys.version_info < (3, 12), "glob gained case_sensitive in 3.12")
    def test_the_direct_walk_folds_without_the_filesystems_help(self):
        """The route with no index to key -- a scan rooted at a home globs the."""
        with project_tree() as tmp:
            root = Path(tmp)
            plant(root, "repo/.CursorRules")
            with mock.patch.object(project_dir_index, "_FOLD_MARKER_CASE", True):
                pattern = project_dir_index.marker_glob_pattern(".cursorrules")

            self.assertEqual(
                [p.name for p in root.rglob(pattern, case_sensitive=True)],
                [".CursorRules"],
            )
            self.assertEqual(
                list(root.rglob(".cursorrules", case_sensitive=True)), [],
                "the literal name is what stopped matching",
            )

class AnAgentsMdOnlyProjectIsFound(unittest.TestCase):
    """No ``.cursor`` directory and no legacy file -- only ``AGENTS.md``."""

    def test_the_project_is_reported(self):
        self.assertTrue(STANDALONE_AGENTS_EXTRACTORS,
                        "this platform's CLI extractor is not covered")
        for label, drive in STANDALONE_AGENTS_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "agents-repo/AGENTS.md", "# house rules")

                self.assertEqual(
                    collected(drive, root),
                    {str(root / "agents-repo"): ["AGENTS.md"]},
                )


class AHomeLevelAgentsMdIsAProjectAtTheHome(unittest.TestCase):
    """``~/AGENTS.md`` is the rule a session started in the home loads."""

    def test_it_is_reported_against_the_home(self):
        self.assertTrue(AGENTS_HANDLER_CLASSES,
                        "this platform's CLI extractor is not covered")
        agents = Path.home() / "AGENTS.md"
        if not agents.exists():   # never clobber a real one
            agents.write_text("user level body")
            self.addCleanup(agents.unlink)

        for label, cls, handler in AGENTS_HANDLER_CLASSES:
            with self.subTest(extractor=label):
                projects = {}
                getattr(cls(), handler)(agents, projects)
                self.assertEqual(
                    {str(Path.home()): ["AGENTS.md"]},
                    {root: [r["file_name"] for r in rules]
                     for root, rules in projects.items()},
                )


class AHomeLevelLegacyFileIsAProjectAtTheHome(unittest.TestCase):
    """``~/.cursorrules`` is read for a session started in the home."""

    def test_it_is_reported_against_the_home(self):
        self.assertTrue(HANDLER_CLASSES, "this platform's extractors are not covered")
        legacy = Path.home() / ".cursorrules"
        if not legacy.exists():   # never clobber a real one
            legacy.write_text("user level body")
            self.addCleanup(legacy.unlink)

        for label, cls, handler in HANDLER_CLASSES:
            with self.subTest(extractor=label):
                projects = {}
                getattr(cls(), handler)(legacy, projects)
                # The editor's own directory route has always refused a home-level
                # file, and this change is not the place to widen it.
                expected = ({str(Path.home()): [".cursorrules"]}
                            if label.endswith("CLI") else {})
                self.assertEqual(
                    expected,
                    {root: [r["file_name"] for r in rules]
                     for root, rules in projects.items()},
                )


class AMarkerSwappedAfterTheIndexCheckedItIsNotRead(unittest.TestCase):
    """The index judges a path, then the handler reads it."""

    @POSIX_ONLY
    def test_a_dispatched_marker_that_is_a_link_is_refused(self):
        self.assertTrue(HANDLER_CLASSES, "this platform's extractors are not covered")
        with tempfile.TemporaryDirectory() as elsewhere:
            secret = Path(elsewhere) / "secret.txt"
            secret.write_text("another account's file")

            for label, cls, handler in HANDLER_CLASSES:
                with self.subTest(extractor=label), project_tree() as tmp:
                    repo = Path(tmp) / "repo"
                    repo.mkdir()
                    marker = repo / ".cursorrules"
                    marker.symlink_to(secret)

                    projects = {}
                    getattr(cls(), handler)(marker, projects)

                    self.assertNotIn(
                        "another account's file",
                        [r.get("content") for rules in projects.values() for r in rules],
                        "the dispatched read followed a link",
                    )

@contextlib.contextmanager
def _homes_are(*trees: Path):
    """Make each given tree its own home, for the duration of the block."""
    roots = [str(t) for t in trees]

    def home_for_path(path):
        text = str(path)
        for tree in roots:
            if text == tree or text.startswith(tree + os.sep):
                return tree
        return None

    with mock.patch.object(cursor_rules_helpers, "home_for_path", home_for_path):
        yield


class _AlienOwner(object):
    """A stat result whose uid belongs to nobody in the tree under test."""

    def __init__(self, st):
        self._st = st

    def __getattr__(self, name):
        return getattr(self._st, name)

    @property
    def st_uid(self):
        return self._st.st_uid + 1


class ACursorDirectoryRuleIsReadInsideItsBoundary(unittest.TestCase):
    """A ``.cursor`` rule file is read only from within its own boundary."""

    @POSIX_ONLY
    def test_a_project_rule_that_links_out_of_the_home_is_refused(self):
        """The threat a privileged scan carries: one account's file read as."""
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp, \
                    project_tree() as elsewhere:
                root, other = Path(tmp), Path(elsewhere)
                secret = plant(other, "victim.mdc", "another account's file")
                plant(root, "repo/.cursor/rules/house.mdc", "the project's own rule")
                (root / "repo/.cursor/rules/stolen.mdc").symlink_to(secret)
                projects = {}
                with _homes_are(root, other):
                    drive(root, projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the project's own rule", bodies,
                              "the project's own rule is still read")
                self.assertNotIn("another account's file", bodies,
                                 "the read followed a link out of the home")

    @POSIX_ONLY
    def test_a_rule_shared_from_above_the_package_root_is_read(self):
        """A monorepo keeps one rule file above each package and links to it."""
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                shared = plant(root, "repo/shared/team.mdc", "the shared team rule")
                (root / "repo/packages/app/.cursor/rules").mkdir(parents=True)
                (root / "repo/packages/app/.cursor/rules/team.mdc").symlink_to(shared)
                projects = {}
                with _homes_are(root):
                    drive(root, projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the shared team rule", bodies,
                              "a rule shared above the package root was dropped")

    @POSIX_ONLY
    def test_a_user_rule_an_admin_pushed_is_read(self):
        """Org rules land in a home owned by root; the owner match dropped them."""
        for label, mod, cls in (
                ("Linux", linux_editor_mod, linux_editor_mod.LinuxCursorRulesExtractor),
                ("Linux CLI", linux_cli_mod, linux_cli_mod.LinuxCursorCliRulesExtractor)):
            with self.subTest(extractor=label), project_tree() as tmp:
                home = Path(tmp)
                plant(home, ".cursor/rules/org.mdc", "the admin's org rule")
                projects = {}
                real_fstat = os.fstat
                with mock.patch.object(mod, "get_linux_user_homes", return_value=[home]), \
                        mock.patch("os.fstat",
                                   lambda fd: _AlienOwner(real_fstat(fd))):
                    cls()._extract_user_level_rules(projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the admin's org rule", bodies,
                              "the owner match dropped an admin-pushed rule")

if __name__ == "__main__":
    unittest.main()
