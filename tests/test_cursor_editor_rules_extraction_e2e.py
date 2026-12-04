"""The Cursor rules extractors, executed against a real project tree.

These were covered only by searching their source text, so a round of review
that moved the legacy ``.cursorrules`` read into its own marker handler could cut
the enclosing method in half -- orphaning the AGENTS.md sweeps and leaving an
undefined name behind -- with the whole suite still green. Reading the source
proves a call is written; only running it proves the project comes back.

Each test drives the extractors **this** platform would really dispatch to. They
embed their own OS's path layout, so running the macOS one on Linux fails on the
layout rather than on the behaviour under test; the rule they share is asserted
against the shared index instead, where it is one rule on every platform.
"""

import contextlib
import os
import shutil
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
    """The Linux extractors walk the user homes they discover, so the tree under
    test is handed to them as the one home to walk."""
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
    """A temp tree under the home directory, where a real project would live.

    Not the default temp location: on macOS that is under ``/var/folders``, which
    the extractor's own system-path guard excludes, so a fixture planted there
    reports nothing and proves nothing.
    """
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
    """A project with a ``.cursor`` directory: the directory's own rules, the
    root AGENTS.md beside it, and a nested one in a subdirectory."""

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
    """The legacy file beside a ``.cursor`` directory.

    Both the directory callback and the marker handler see this project, and
    ``add_rule_to_project`` appends without deduping, so a stray second read
    would show up here as a repeated file name.
    """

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


class AProjectUnderAHiddenDirectoryKeepsItsRules(unittest.TestCase):
    """``~/dev/.worktrees/app`` is a project, not a tool's config directory.

    A worktree kept under a dot-named directory, or a checkout a dotfile manager
    keeps in ``~/.dotfiles``, is where real work lives. Only another tool's
    config dir is refused, so these are read like any other project.
    """

    def test_the_legacy_file_is_reported(self):
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, ".worktrees/app/.cursor/rules/house.mdc")
                plant(root, ".worktrees/app/.cursorrules", "worktree body")

                names = collected(drive, root).get(str(root / ".worktrees" / "app"), [])

                self.assertIn(".cursorrules", names,
                              "a project under a hidden directory keeps its rules")
                self.assertEqual(names.count(".cursorrules"), 1,
                                 "one route reads it, not both")

    def test_a_standalone_file_is_reported_with_no_cursor_directory(self):
        """The legacy-only and AGENTS.md-only repos this change exists to find,
        in the layout the finding named."""
        for label, drive in STANDALONE_AGENTS_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, ".worktrees/app/AGENTS.md", "worktree body")
                plant(root, ".worktrees/legacy/.cursorrules", "legacy body")

                got = collected(drive, root)

                self.assertEqual(["AGENTS.md"],
                                 got.get(str(root / ".worktrees" / "app"), []))
                self.assertEqual([".cursorrules"],
                                 got.get(str(root / ".worktrees" / "legacy"), []))

    def test_an_ordinary_project_is_read_once(self):
        """The marker route owns this one, so the directory callback must not
        read it a second time."""
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc")
                plant(root, "repo/.cursorrules", "plain body")

                names = collected(drive, root).get(str(root / "repo"), [])

                self.assertEqual(names.count(".cursorrules"), 1, names)


class ASymlinkedLegacyFileIsStillCollected(unittest.TestCase):
    """``.cursorrules`` kept as a link to a rules file elsewhere.

    The shared marker index judges the link itself and so never dispatches one;
    the project's own directory callback reads it. Within the home -- the repo, or
    wherever a dotfile manager keeps it -- is a real layout; out of the home is
    another account's file, which a root scan must not report as this project's.
    """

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

    @POSIX_ONLY
    def test_a_link_kept_outside_the_project_is_collected(self):
        """The dotfile-manager layout: the repo holds the link, the real file
        lives with the user's other dotfiles."""
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "dotfiles/cursorrules", "shared across repos")
                plant(root, "repo/.cursor/rules/house.mdc")
                (root / "repo" / ".cursorrules").symlink_to(root / "dotfiles" / "cursorrules")

                names = collected(drive, root).get(str(root / "repo"), [])

                self.assertIn(".cursorrules", names,
                              "a link to the user's own file is in use")

    @POSIX_ONLY
    def test_a_link_out_of_the_home_is_refused(self):
        """A root scan reads every home, so a link planted in one project would
        otherwise report another account's file as that project's rules."""
        with tempfile.TemporaryDirectory() as outside:   # not under any home
            secret = Path(outside) / "secret.txt"
            secret.write_text("another account's file")

            for label, drive in ALL_EXTRACTORS:
                with self.subTest(extractor=label), project_tree() as tmp:
                    root = Path(tmp)
                    plant(root, "repo/.cursor/rules/house.mdc")
                    (root / "repo" / ".cursorrules").symlink_to(secret)

                    names = collected(drive, root).get(str(root / "repo"), [])

                    self.assertNotIn(".cursorrules", names,
                                     "a link out of the home was followed")


class ALinkedLegacyFileOffACanonicalHomeIsContained(unittest.TestCase):
    """A repo kept outside every home -- ``C:\\dev\\app``, ``/srv/app``.

    No canonical layout names a home for such a path, and homes on other mounts
    look like ordinary directories, so the project itself is the bound there. A
    link within the repo still reads; one reaching out of it does not, because
    that reach is also how a scan of every home would read one account's file as
    another's rules.
    """

    @POSIX_ONLY
    def test_a_link_within_the_project_is_read(self):
        with tempfile.TemporaryDirectory() as outside:   # not under any home
            repo = Path(outside) / "srv" / "app"
            (repo / "shared").mkdir(parents=True)
            real = repo / "shared" / "rules.md"
            real.write_text("house rules")
            legacy = repo / ".cursorrules"
            legacy.symlink_to(real)

            self.assertTrue(
                legacy_rules_file_is_readable(legacy),
                "a link to a file in the same repo is the common shape and is in use",
            )

    @POSIX_ONLY
    def test_a_link_reaching_out_of_the_project_is_refused(self):
        """What the bound gives up: a dotfile manager's file kept outside a repo
        that is itself outside every home."""
        with tempfile.TemporaryDirectory() as outside:
            repo = Path(outside) / "srv" / "app"
            repo.mkdir(parents=True)
            dotfiles = Path(tempfile.mkdtemp(dir=str(Path.home())))
            self.addCleanup(shutil.rmtree, dotfiles, ignore_errors=True)
            real = dotfiles / "cursorrules"
            real.write_text("shared across repos")
            legacy = repo / ".cursorrules"
            legacy.symlink_to(real)

            self.assertFalse(
                legacy_rules_file_is_readable(legacy),
                "no home answers for this project, so the project is the bound",
            )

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
    """``.CursorRules`` is the same file to Windows and APFS, another to Linux.

    ``AGENTS.md`` is the one marker that does not follow the filesystem: see
    ``_ALWAYS_FOLDED_KEYS``.

    The read this route replaced built the path and called ``exists()``, matching
    whatever the filesystem matched, so the index folds case exactly where that
    read did. Both semantics are driven here rather than left to whichever
    platform happens to run the suite.
    """

    def test_a_folding_filesystem_collects_it_once(self):
        for label, drive in MARKER_EXTRACTORS:
            for name in (".CursorRules", ".CURSORRULES"):
                with self.subTest(extractor=label, spelling=name), project_tree() as tmp:
                    root = Path(tmp)
                    plant(root, "repo/.cursor/rules/house.mdc")
                    plant(root, f"repo/{name}")
                    with mock.patch.object(project_dir_index, "_FOLD_MARKER_CASE", True):
                        names = collected(drive, root).get(str(root / "repo"), [])
                    legacy = [n for n in names if n.lower() == ".cursorrules"]
                    self.assertEqual(len(legacy), 1, f"collected {legacy}")

    @unittest.skipIf(sys.version_info < (3, 12), "glob gained case_sensitive in 3.12")
    def test_the_direct_walk_folds_without_the_filesystems_help(self):
        """The route with no index to key -- a scan rooted at a home globs the
        marker name. From 3.12 a literal name is matched by reading the
        directory, which is what ``case_sensitive=True`` forces here on any
        filesystem, so the name is globbed as a pattern instead.
        """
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

    def test_a_case_sensitive_filesystem_matches_the_name_exactly(self):
        """Asserted on the index itself: the extractors reach it through routes
        that differ per platform, while the marker rule is one rule.
        """
        for name, dispatched in ((".cursorrules", True), (".CursorRules", False),
                                 ("opencode.json", True), ("OpenCode.json", False),
                                 # AGENTS.md is the exception: the agent reads it
                                 # whatever its case, so the index does too.
                                 ("AGENTS.md", True), ("Agents.md", True)):
            with self.subTest(spelling=name), project_tree() as tmp:
                project_dir_index.clear_cache()
                root = Path(tmp)
                plant(root, f"repo/{name}")
                seen = []
                with mock.patch.object(project_dir_index, "_FOLD_MARKER_CASE", False):
                    project_dir_index.dispatch_file_matches(
                        root, root, lambda p: False, "case-test",
                        {".cursorrules", "opencode.json", "AGENTS.md"}, seen.append,
                    )
                self.assertEqual(bool(seen), dispatched, f"{name} -> {seen}")


class AnAgentsMdOnlyProjectIsFound(unittest.TestCase):
    """No ``.cursor`` directory and no legacy file -- only ``AGENTS.md``.

    The CLI reads it at the root of whatever repo it is run in, so a project that
    keeps its instructions there and nothing else is still a project with rules.
    """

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
    """``~/AGENTS.md`` is the rule a session started in the home loads.

    The CLI reads it from whatever directory it runs in, and the home is one of
    them, so it is collected and keyed there -- as Codex's extractor keys its own.
    """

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
    """``~/.cursorrules`` is read for a session started in the home.

    The CLI collects it and keys it to the home, as it does the home's
    ``AGENTS.md``. The editor keeps refusing it: its ``.cursor`` directory route
    has refused the home level since before this change.
    """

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
    """The index judges a path, then the handler reads it.

    A marker replaced by a link in between would be followed, and a privileged
    scan would report another account's file as this project's rules. The
    handler does not re-ask the file whether it is a link -- that is the index's
    own check and open to the same swap -- so the dispatched read refuses one
    outright, whatever the path has become by the time it is opened.
    """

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

    @POSIX_ONLY
    def test_a_vetted_link_is_still_read_but_only_into_its_boundary(self):
        """The directory route's own link: read when it stays in the home that
        owns the project, refused when it reaches past it, and both decided on
        the opened descriptor rather than on the path."""
        self.assertTrue(HANDLER_CLASSES, "this platform's extractors are not covered")
        with tempfile.TemporaryDirectory() as elsewhere:
            outside = Path(elsewhere) / "secret.txt"
            outside.write_text("another account's file")

            for label, cls, handler in HANDLER_CLASSES:
                with self.subTest(extractor=label), project_tree() as tmp:
                    repo = Path(tmp) / "repo"
                    (repo / "shared").mkdir(parents=True)
                    inside = repo / "shared" / "rules.md"
                    inside.write_text("house rules")

                    kept = repo / ".cursorrules"
                    kept.symlink_to(inside)
                    projects = {}
                    getattr(cls(), handler)(kept, projects, vetted_link=True)
                    self.assertIn(
                        "house rules",
                        [r.get("content") for rules in projects.values() for r in rules],
                        "a link the directory route vetted must still be read",
                    )

                    kept.unlink()
                    kept.symlink_to(outside)
                    projects = {}
                    getattr(cls(), handler)(kept, projects, vetted_link=True)
                    self.assertNotIn(
                        "another account's file",
                        [r.get("content") for rules in projects.values() for r in rules],
                        "a vetted link still may not reach out of its boundary",
                    )


class AToolsOwnConfigDirIsNotAProject(unittest.TestCase):
    """``~/.codex/AGENTS.md`` is Codex's global rules file.

    Every agent keeps one in its own config dir, and the marker route reaches
    those as readily as a project's, so reporting them project-scope invents a
    project per installed tool -- and reports the Grok CLI's own global file a
    second time, under a project root of ``~/.grok``. The line is the registry
    of tool config dirs the rest of the walk already uses, so a dot-named
    directory that is no tool's stays a project.
    """

    def test_only_another_tools_config_dir_is_refused(self):
        for path, refused in (
            (Path.home() / ".codex" / "AGENTS.md", True),
            (Path.home() / ".claude" / "AGENTS.md", True),
            (Path("/home/someone/.grok/AGENTS.md"), True),
            (Path("C:/Users/someone/.codex/AGENTS.md"), True),
            # an MDM scan runs as root, whose home is not under a users dir
            (Path("/root/.codex/AGENTS.md"), True),
            (Path("/root/repo/AGENTS.md"), False),
            # deeper in a config dir: a plugin's own bundled copy
            (Path("/root/.claude/plugins/marketplaces/repo/AGENTS.md"), True),
            (Path.home() / ".claude/plugins/marketplaces/repo/AGENTS.md", True),
            # the same, on a home no layout here recognises as one
            (Path("/srv/home/alice/.codex/plugins/pkg/AGENTS.md"), True),
            (Path("/srv/home/alice/.grok/AGENTS.md"), True),
            (Path("/srv/home/alice/repo/AGENTS.md"), False),
            # a dot-named directory that is no tool's: a worktree, a dotfiles
            # checkout. Refusing these dropped real projects whole.
            (Path.home() / "dev/.worktrees/app/AGENTS.md", False),
            (Path.home() / "dev/.worktrees/app/.cursorrules", False),
            (Path.home() / ".dotfiles/repo/.cursorrules", False),
            # the rule a session started in the home loads
            (Path.home() / "AGENTS.md", False),
            (Path("/root/AGENTS.md"), False),
            (Path.home() / "repo" / "AGENTS.md", False),
            (Path.home() / "repo" / "svc" / "AGENTS.md", False),
        ):
            with self.subTest(path=str(path)):
                self.assertIs(is_user_scope_rules_file(path), refused)

    def test_the_handler_refuses_a_real_one(self):
        """Planted and readable, so the refusal is the guard's and not the
        file's absence."""
        self.assertTrue(AGENTS_HANDLER_CLASSES,
                        "this platform's CLI extractor is not covered")
        # A dir the registry names, planted only if the real tool has not.
        config_dir = Path.home() / ".roo"
        created = not config_dir.exists()
        config_dir.mkdir(exist_ok=True)
        agents = config_dir / "AGENTS.md"
        if agents.exists():
            self.skipTest("a real .roo/AGENTS.md is here; never clobber one")
        agents.write_text("a tool's own global rules")
        self.addCleanup(lambda: shutil.rmtree(config_dir, ignore_errors=True)
                        if created else agents.unlink())

        for label, cls, handler in AGENTS_HANDLER_CLASSES:
            with self.subTest(extractor=label):
                projects = {}
                getattr(cls(), handler)(agents, projects)
                self.assertEqual(projects, {},
                                 "a tool's own config dir is not a project")


class TheLinuxEditorCollectsItsCursorDirectory(unittest.TestCase):
    """Rules under ``.cursor`` reach the report on Linux too.

    Driven on every platform, because its walk is pure path logic and the defect
    was not: both calls into the shared reader passed their arguments in a
    different order than it declares, so each raised ``TypeError`` and the walk
    swallowed it at debug level. The Linux editor reported no ``.cursor`` rules at
    all, user or project scope, while the suite stayed green.
    """

    def _collected(self, which):
        with project_tree() as tmp:
            root = Path(tmp)
            plant(root, "repo/.cursor/rules/house.mdc")
            plant(root, ".cursor/user.mdc")
            projects = {}
            with mock.patch.object(linux_editor_mod, "get_linux_user_homes",
                                   return_value=[root]):
                extractor = linux_editor_mod.LinuxCursorRulesExtractor()
                if which == "user":
                    extractor._extract_user_level_rules(projects)
                else:
                    extractor._extract_project_level_rules(projects)
            return sorted(r["file_name"] for v in projects.values() for r in v)

    def test_a_user_level_rule_is_collected(self):
        self.assertIn("user.mdc", self._collected("user"))

    def test_a_project_rule_is_collected(self):
        self.assertIn("house.mdc", self._collected("project"))


@contextlib.contextmanager
def _homes_are(*trees: Path):
    """Make each given tree its own home, for the duration of the block.

    The link boundary is the home that owns a rules file, and a fixture cannot
    plant two real homes without root -- so the rule is tested by telling the
    boundary which trees are homes, not by weakening what it checks.

    Matched on the path as written, as the real one is: resolving it first would
    read a link's target as the home that owns the link.
    """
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
    """A ``.cursor`` rule file is read only from within its own boundary.

    A root scan reads every home, and the reader followed whatever path it was
    handed: a user could link a rule file at another account's file and have its
    contents reported as their own rules. Driven for both Cursor families, which
    read the same files and so must agree about which of them they will read.
    """

    @POSIX_ONLY
    def test_a_project_rule_that_links_out_of_the_home_is_refused(self):
        """The threat a privileged scan carries: one account's file read as
        another's rules. Each tree is made its own home, because two real ones
        cannot be planted without root."""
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
        """A monorepo keeps one rule file above each package and links to it.

        The link stays in the account's own tree, so nothing a root scan is
        guarding against happens -- and the legacy file reaches the identical
        target, so refusing this one would be two limits for one threat.
        """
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
    def test_a_legacy_file_linked_out_of_the_home_is_refused_on_every_platform(self):
        """The marker read goes through a descriptor on every platform.

        Vetting the path and then re-reading it by path leaves a window a root
        scan can be walked through, and follows the link either way.
        """
        # The Linux editor is driven whatever the host: its marker read is the
        # one that went through a path rather than a descriptor, and the
        # platform list would leave it out everywhere but Linux.
        drivers = list(ALL_EXTRACTORS) + [
            ("Linux", _homed(linux_editor_mod,
                             linux_editor_mod.LinuxCursorRulesExtractor))]
        for label, drive in drivers:
            with self.subTest(extractor=label), project_tree() as tmp, \
                    project_tree() as elsewhere:
                root, other = Path(tmp), Path(elsewhere)
                secret = plant(other, "victim", "another account's file")
                plant(root, "own-repo/.cursorrules", "the project's own legacy file")
                (root / "linked-repo").mkdir()
                (root / "linked-repo" / ".cursorrules").symlink_to(secret)
                projects = {}
                with _homes_are(root, other):
                    drive(root, projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the project's own legacy file", bodies,
                              "the project's own file is still read")
                self.assertNotIn("another account's file", bodies,
                                 "the read followed a link out of the home")

    @POSIX_ONLY
    def test_a_user_rule_an_admin_pushed_is_read(self):
        """Org rules land in a home owned by root; the owner match dropped them
        while the link boundary already stopped what it guards against."""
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

    @POSIX_ONLY
    def test_a_shared_rules_directory_inside_the_project_is_read(self):
        """A rules directory linked to another one in the same repo is ordinary."""
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/shared/house.mdc", "the shared rule")
                (root / "repo/.cursor").mkdir(parents=True)
                (root / "repo/.cursor/rules").symlink_to(root / "repo/shared")
                projects = {}
                drive(root, projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the shared rule", bodies,
                              "a link kept inside the project is a real layout")

    @POSIX_ONLY
    def test_a_project_rule_owned_by_another_uid_is_still_read(self):
        """A repo deployed under root carries its user's rules legitimately.

        Owner-matching a project directory would drop them while stopping
        nothing, which is why the Grok config reader asks for no match either.
        """
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                plant(root, "repo/.cursor/rules/house.mdc", "the project's own rule")
                projects = {}
                real_fstat = os.fstat
                with mock.patch("os.fstat",
                                lambda fd: _AlienOwner(real_fstat(fd))):
                    drive(root, projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the project's own rule", bodies,
                              "the owner match was asked of a project directory")

    @POSIX_ONLY
    def test_a_marker_owned_by_another_uid_is_still_read(self):
        """The same call for the marker route: a project is not an owner."""
        for label, cls, handler in HANDLER_CLASSES:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                marker = plant(root, "repo/.cursorrules", "the project's own rule")
                projects = {}
                real_fstat = os.fstat
                with mock.patch("os.fstat", lambda fd: _AlienOwner(real_fstat(fd))):
                    getattr(cls(), handler)(marker, projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("the project's own rule", bodies,
                              "the owner match was asked of a project directory")

    @POSIX_ONLY
    def test_a_user_rule_that_links_out_of_the_home_is_refused(self):
        for label, mod, cls in (
                ("Linux", linux_editor_mod, linux_editor_mod.LinuxCursorRulesExtractor),
                ("Linux CLI", linux_cli_mod, linux_cli_mod.LinuxCursorCliRulesExtractor)):
            with self.subTest(extractor=label), project_tree() as tmp, \
                    project_tree() as elsewhere:
                home = Path(tmp)
                secret = plant(Path(elsewhere), "victim.mdc", "another account's file")
                plant(home, "dotfiles/house.mdc", "a dotfile-managed rule")
                (home / ".cursor/rules").mkdir(parents=True)
                (home / ".cursor/rules/house.mdc").symlink_to(home / "dotfiles/house.mdc")
                (home / ".cursor/rules/stolen.mdc").symlink_to(secret)
                projects = {}
                with mock.patch.object(mod, "get_linux_user_homes", return_value=[home]):
                    cls()._extract_user_level_rules(projects)
                bodies = [r["content"] for v in projects.values() for r in v]
                self.assertIn("a dotfile-managed rule", bodies,
                              "a link kept inside the home is a real layout")
                self.assertNotIn("another account's file", bodies,
                                 "the read followed a link out of the home")


class TheWalkSurvivesAnUnreadableProject(unittest.TestCase):
    """A directory the scan cannot read must not abort the rest of the walk."""

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_a_later_project_is_still_reported(self):
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("root reads an unreadable directory anyway")
        for label, drive in ALL_EXTRACTORS:
            with self.subTest(extractor=label), project_tree() as tmp:
                root = Path(tmp)
                blocked = plant(root, "a-blocked/.cursorrules").parent
                plant(root, "z-readable/.cursorrules")
                os.chmod(blocked, 0o000)
                try:
                    found = collected(drive, root)
                finally:
                    os.chmod(blocked, 0o755)

                self.assertIn(str(root / "z-readable"), found)


if __name__ == "__main__":
    unittest.main()
