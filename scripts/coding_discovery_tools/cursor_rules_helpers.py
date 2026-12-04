"""
Shared helper functions for Cursor rules extraction.

This module contains OS-agnostic functions used by both macOS and Windows
Cursor rules extractors to avoid code duplication.
"""

import fnmatch
import os
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from .agent_host_identity import grok_config_dir
from .mcp_extraction_helpers import _MCP_PROJECT_SKIP_ID, is_home_dotdir_descendant
from .project_dir_index import dispatch_matches
from .toml_mcp_helpers import GROK_DIR_NAME
from .constants import traverses_other_tool_config_dir
from .path_containment import _real, home_for_path, is_within, owned_boundary
from .rule_read_helpers import extract_rule_file_contained


#: Cursor's legacy project rules file. It predates ``.cursor/`` and a repo that
#: never migrated has nothing else, so it has to be matched as a project-root
#: marker in its own right rather than found beside that directory.
LEGACY_RULES_MARKERS = frozenset({".cursorrules"})

#: Where the Cursor CLI reads rules from inside one ``.cursor`` directory, as
#: its own loader lists them: ``rules/`` and ``agents/`` to any depth, beside
#: any ``*.mdc`` in the directory itself. Here so the three platforms cannot
#: drift apart about which files the tool reads.
CURSOR_CLI_RULES_SUBDIR = "rules"
CURSOR_CLI_AGENTS_SUBDIR = "agents"
CURSOR_CLI_AGENT_PATTERNS = ("*.md", "*.mdc", "*.markdown")


def cursor_cli_rule_files(cursor_dir: Path) -> List[Path]:
    """The rule files the CLI reads from one ``.cursor`` directory, in name order.

    ``rules/`` and ``agents/`` are read to any depth, which is what the vendor's
    globs do; reading only their top level dropped a nested rule.

    Directory links are not followed, so a link cannot widen the set and the
    result does not depend on the Python version -- ``Path.glob``'s ``**``
    changed there. Each file is still read through the caller's containment check.
    """
    found: List[Path] = []
    found += _rule_files_in(cursor_dir, ("*.mdc",), recurse=False)
    found += _rule_files_in(cursor_dir / CURSOR_CLI_RULES_SUBDIR, ("*.mdc",),
                            recurse=True)
    found += _rule_files_in(cursor_dir / CURSOR_CLI_AGENTS_SUBDIR,
                            CURSOR_CLI_AGENT_PATTERNS, recurse=True)

    unique: List[Path] = []
    seen = set()
    for path in found:
        if str(path) not in seen:
            seen.add(str(path))
            unique.append(path)
    return unique


def _rule_files_in(base: Path, patterns: Iterable[str], recurse: bool) -> List[Path]:
    """Files directly in ``base``, or at any depth below it, matching ``patterns``."""
    matches: List[Path] = []
    try:
        if not base.is_dir():
            return matches
        if recurse:
            for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
                dirnames.sort()
                matches += [Path(dirpath) / n for n in sorted(filenames)
                            if _matches_any(n, patterns)]
        else:
            matches += [e for e in sorted(base.iterdir(), key=lambda q: q.name)
                        if _matches_any(e.name, patterns)]
    except OSError:
        pass
    return matches


def _matches_any(name: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


#: ``AGENTS.md`` is a project-root rules file in its own right -- no directory
#: beside it either. The vendor documents it for the terminal agent at the repo
#: root and in any working directory below it, and the editor extractors already
#: collect it, so the CLI that shares that binary reports it too.
AGENTS_MD_MARKERS = frozenset({"AGENTS.md"})

#: Every project-root rules file matched as a file rather than beside a directory.
PROJECT_RULES_MARKERS = LEGACY_RULES_MARKERS | AGENTS_MD_MARKERS

#: The Grok CLI's own global rules file, beside its ``config.toml`` in the config
#: root the Cursor extractors never read.
GROK_GLOBAL_RULES_FILENAME = "AGENTS.md"

#: The Grok CLI's own rules directory, under its config root and under a
#: project's ``.grok``. The vendor documents both as always scanned -- unlike the
#: Cursor directories it reads, which a compatibility setting can turn off.
GROK_RULES_DIR_NAME = "rules"


def is_user_scope_rules_file(rules_file: Path) -> bool:
    """True when this project-root marker is another tool's file, not a project's.

    A rules file inside a tool's per-user config dir is that tool's:
    ``~/.codex/AGENTS.md`` is Codex's global rules and
    ``~/.claude/plugins/<pkg>/AGENTS.md`` a plugin's bundled copy. Asks the same
    registry the rest of the walk asks, so a dot-named directory that is no
    tool's -- ``~/dev/.worktrees/app``, a dotfiles checkout -- stays an ordinary
    project, and no home layout has to be recognised for either answer.
    """
    return traverses_other_tool_config_dir(Path(rules_file).parent)

def symlinked_legacy_rules_file(project_root_path: Path) -> Optional[Path]:
    """The project's ``.cursorrules`` when it is a link inside the project.

    The shared marker index judges the link itself, so a linked legacy file never
    reaches the marker handler. A link to a rules file elsewhere in the same repo
    or to one a dotfile manager keeps elsewhere in the same home is a real layout
    and was reported before the marker route, so it still is. See
    ``legacy_rules_file_is_readable`` for how far out of the project it may point.
    """
    legacy = project_root_path / ".cursorrules"
    try:
        if not legacy.is_symlink():
            return None
    except OSError:
        return None
    return legacy if legacy_rules_file_is_readable(legacy) else None

def rules_link_boundary(rules_file: Path, fallback: Path) -> Path:
    """How far out of its project a vetted rules link may point.

    The home that owns the file, so a link that stays in one account's tree is
    read: a dotfile manager keeps a rule outside the config dir, and a repo
    shares one above a package root. A link out of one home into another is
    still refused, which is the threat a root scan carries. ``fallback`` bounds
    a file no canonical layout names a home for.

    One definition for every rules route, so they cannot disagree about how far
    a link may reach.
    """
    home = home_for_path(rules_file)
    return Path(home) if home is not None else fallback


def add_marker_rules_file(
    rules_file: Path,
    find_root_func,
    add_func,
    projects_by_root: Dict[str, List[Dict]],
    vetted_link: bool = False,
) -> None:
    """Read a marker the index dispatched and file it under its project root.

    Read through a descriptor, as the index's other marker route already does:
    the index judges a path and the handler reads it, so a path swapped for a
    link in between would otherwise be followed, and a privileged scan would
    report one account's file as another's project rules.

    Whether a link is allowed is the caller's answer, not the file's. The index
    never dispatches one, so its markers are read with links refused; asking the
    file would just repeat the index's own check, open to the same swap. The
    directory route sets ``vetted_link``, and even then the link is followed
    only into the boundary it was vetted against, enforced on the descriptor.

    The owner match is not asked, for the same reason the ``.cursor`` reader
    does not ask it of a project: a repo deployed under root carries its user's
    rules legitimately, and dropping them stops nothing.
    """
    rule_info = extract_rule_file_contained(
        rules_file, find_root_func, scope="project",
        link_boundary=(rules_link_boundary(rules_file, rules_file.parent)
                       if vetted_link else None),
        check_owner=False,
    )
    if not rule_info:
        return
    project_root = rule_info.get("project_root")
    if project_root:
        add_func(rule_info, project_root, projects_by_root)


def legacy_rules_file_is_readable(legacy_file: Path) -> bool:
    """True when this ``.cursorrules`` may be read for the project it sits in.

    A plain file always. A link only within the home that owns the project: a
    dotfile manager keeps the real file outside the repo, which is a real layout,
    while a root scan reads every home, where a link out of one would report
    another account's file as this project's rules.

    No canonical layout names a home for every path, and a home on another mount
    is nothing but an ordinary directory to look at -- so where no home answers,
    the project itself is the bound. That keeps a link within the repo, the
    common shape, and gives up only a link reaching out of a repo kept outside
    every home, because there the same reach is how one account's file would be
    read as another's.
    """
    try:
        if not legacy_file.is_file():
            return False
        if not legacy_file.is_symlink():
            return True
        return is_within(legacy_file,
                         _real(rules_link_boundary(legacy_file, legacy_file.parent)))
    except OSError:
        return False


def is_cursor_rule_md_file(filename: str) -> bool:
    """
    Check if filename is a Cursor rule .md file.

    Matches .md files that are not hidden (dot-prefixed) and not AGENTS.md,
    to prevent AGENTS.md from being detected as both a rule and an agent
    instruction file.

    Args:
        filename: The filename to check

    Returns:
        True if the filename is a valid Cursor rule .md file
    """
    return (
        filename.lower().endswith(".md")
        and not filename.startswith(".")
        and not is_agents_md_file(filename)
    )


def is_agents_md_file(filename: str) -> bool:
    """
    Check if filename is an AGENTS.md file (case-insensitive).

    Args:
        filename: The filename to check

    Returns:
        True if the filename matches AGENTS.md (case-insensitive)
    """
    return filename.lower() == "agents.md"


def add_contained_rule(
    rule_file: Path,
    find_root_func,
    add_func,
    projects_by_root: Dict[str, List[Dict]],
    project_root_str: Optional[str] = None,
    scope: str = "project"
) -> None:
    """Read one rule file inside its own boundary and file it under the project.

    A root scan reads every home, so a rules file that is a link out of one
    would report another account's file as this user's rules. A link that stays
    inside the boundary is read: a dotfile manager keeps a global rule outside
    the config dir, and a shared rules directory is an ordinary repo layout.

    The owner match is not asked, as on the marker route: an admin pushes org
    rules into a home owned by root, and dropping them stops nothing a link
    boundary does not already stop.

    ``project_root_str`` is the row's key, and defaults to the file's own
    project root.
    """
    root = project_root_str if project_root_str is not None else find_root_func(rule_file)
    if not root:
        return
    # Bounded by the home that owns the file, the same limit the marker route
    # takes. A user-scope read is already bounded by the home the caller
    # enumerated, which states that limit more precisely than the path can.
    boundary = (Path(root) if scope == "user"
                else rules_link_boundary(rule_file, Path(root)))
    rule_info = extract_rule_file_contained(
        rule_file, find_root_func, scope=scope,
        link_boundary=boundary, check_owner=False,
    )
    if rule_info:
        add_func(rule_info, str(root), projects_by_root)


def _extract_files_from_dir(
    directory: Path,
    find_root_func,
    add_func,
    projects_by_root: Dict[str, List[Dict]],
    project_root_str: str,
    scope: str
) -> None:
    """Extract .mdc and .md rule files from a single directory."""
    for mdc_file in directory.glob("*.mdc"):
        add_contained_rule(mdc_file, find_root_func, add_func,
                            projects_by_root, project_root_str, scope)
    for md_file in directory.glob("*.md"):
        if is_cursor_rule_md_file(md_file.name):
            add_contained_rule(md_file, find_root_func, add_func,
                                projects_by_root, project_root_str, scope)


def extract_cursor_rules_from_dir(
    base_dir: Path,
    find_root_func,
    add_func,
    projects_by_root: Dict[str, List[Dict]],
    project_root_str: str,
    scope: str = "user"
) -> None:
    """
    Extract .mdc and .md rule files from a cursor directory and its rules/ subdirectory.

    Args:
        base_dir: Path to the cursor directory (e.g., ~/.cursor/)
        find_root_func: Function to find project root
        add_func: Function to add rule to project dict
        projects_by_root: Dictionary to populate with rules
        project_root_str: Project root path string for these rules
        scope: Rule scope ("user" or "project")
    """
    _extract_files_from_dir(
        base_dir, find_root_func, add_func,
        projects_by_root, project_root_str, scope
    )
    rules_dir = base_dir / "rules"
    if rules_dir.exists() and rules_dir.is_dir():
        _extract_files_from_dir(
            rules_dir, find_root_func, add_func,
            projects_by_root, project_root_str, scope
        )


def collect_grok_global_rules(user_homes: Iterable[Path]) -> List[Dict]:
    """Each given user's own global rules, de-duplicated by config root.

    Two files the vendor documents as read in every project the CLI runs in, so
    both are reported against the home that owns them: ``AGENTS.md`` in the
    config root, and every ``*.md`` in the ``rules/`` directory beside it. Each
    is read on its own -- a user may keep either, both or neither, and neither
    is a failure. Two homes resolving to one config root are reported once.
    """
    projects: List[Dict] = []
    seen = set()
    for user_home in user_homes:
        config_dir = grok_config_dir(user_home)
        if config_dir is None:
            continue
        key = _real(config_dir)
        if key in seen:
            continue
        seen.add(key)
        home = Path(user_home)
        # Bounded by the root the files sit in: a relocated root is outside the
        # home, so bounding to the home would refuse what it points at.
        boundary = home if owned_boundary(home, config_dir) else Path(config_dir)
        rules = _grok_global_rules_file(config_dir, home, boundary)
        rules.extend(collect_grok_rules_dir(config_dir / GROK_RULES_DIR_NAME,
                                            home, boundary, scope="user"))
        if rules:
            projects.append({"project_root": str(home), "rules": rules})
    return projects


def _grok_global_rules_file(config_dir: Path, home: Path, boundary: Path) -> List[Dict]:
    """``<grok home>/AGENTS.md`` as a one-item list, or an empty one."""
    rules_file = Path(config_dir) / GROK_GLOBAL_RULES_FILENAME
    try:
        if not rules_file.is_file():
            return []
    except OSError:
        return []
    rule_info = extract_rule_file_contained(
        rules_file, lambda _f, root=home: root, scope="user",
        user_home=boundary, check_owner=False,
    )
    return [rule_info] if rule_info else []


def collect_grok_rules_dir(
    rules_dir: Path,
    project_root: Path,
    boundary: Path,
    scope: str = "project",
) -> List[Dict]:
    """Every ``*.md`` directly inside one Grok rules directory.

    The vendor loads each file whatever its name and does not descend, so
    neither the ``.cursor`` reader's name filter nor a recursive walk applies.
    Read in name order, which is the order the CLI loads them in.

    The owner match is not asked, as on every other rules route: an admin pushes
    org rules into a home owned by root, and the boundary already stops the link
    out of it that a root scan would otherwise follow.
    """
    collected: List[Dict] = []
    try:
        if not rules_dir.is_dir():
            return collected
        names = sorted(rules_dir.glob("*.md"))
    except OSError:
        return collected
    for md_file in names:
        rule_info = extract_rule_file_contained(
            md_file, lambda _f, root=project_root: root, scope=scope,
            link_boundary=boundary, check_owner=False,
        )
        if rule_info:
            collected.append(rule_info)
    return collected


def extract_grok_rules_from_dir(
    grok_dir: Path,
    projects: List[Dict],
    global_grok_dir: Optional[Path] = None,
) -> None:
    """Append the rules in one ``.grok`` directory's ``rules/``.

    ``global_grok_dir`` is the user's own Grok home, skipped here because the
    global pass already read it.
    """
    if global_grok_dir is not None and _real(grok_dir) == _real(global_grok_dir):
        return
    # The boundary comes from the project the walk found, never from the
    # ``.grok`` inside it: a linked ``.grok`` resolves to its target, so a
    # boundary taken from it would always contain itself.
    project_root = grok_dir.parent
    rules = collect_grok_rules_dir(grok_dir / GROK_RULES_DIR_NAME,
                                   project_root, project_root)
    if rules:
        projects.append({"project_root": str(project_root), "rules": rules})


def walk_for_grok_rules_dirs(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    global_grok_dir: Optional[Path],
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0,
) -> None:
    """Walk a subtree for ``<project>/.grok/rules/`` via the shared index.

    The prune, the skip id and this signature are deliberately the ones
    ``walk_for_grok_toml_mcp_configs`` uses, so the two walks are served one
    index instead of each building its own over the same tree.

    ``current_depth`` is unused and exists for call-site compatibility with the
    shared project-level helpers, which pass it positionally.
    """
    def prune(item: Path) -> bool:
        return should_skip_func(item) or is_home_dotdir_descendant(item)

    dispatch_matches(
        root_path, current_dir, prune, _MCP_PROJECT_SKIP_ID,
        lambda name: name.lower() == GROK_DIR_NAME,
        lambda grok_dir: extract_grok_rules_from_dir(grok_dir, projects, global_grok_dir),
    )
