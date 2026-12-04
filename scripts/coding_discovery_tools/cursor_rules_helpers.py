"""
Shared helper functions for Cursor rules extraction.

This module contains OS-agnostic functions used by both macOS and Windows
Cursor rules extractors to avoid code duplication.
"""

from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .agent_host_identity import grok_config_dir
from .constants import traverses_other_tool_config_dir
from .path_containment import _real, home_for_path, is_within, owned_boundary
from .rule_read_helpers import extract_rule_file_contained


#: Cursor's legacy project rules file. It predates ``.cursor/`` and a repo that
#: never migrated has nothing else, so it has to be matched as a project-root
#: marker in its own right rather than found beside that directory.
LEGACY_RULES_MARKERS = frozenset({".cursorrules"})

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

def legacy_link_boundary(legacy_file: Path) -> Path:
    """How far out of its project a vetted ``.cursorrules`` link may point.

    The home that owns the project, or the project itself where no canonical
    layout names one. One definition, so the check and the read that follows it
    cannot disagree about how far the link may reach.
    """
    home = home_for_path(legacy_file)
    return Path(home) if home is not None else legacy_file.parent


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
        link_boundary=legacy_link_boundary(rules_file) if vetted_link else None,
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
        return is_within(legacy_file, _real(legacy_link_boundary(legacy_file)))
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

    The owner match is asked only of a user's own global rules, where a foreign
    owner is a real signal. Against a project directory it would drop the rules
    of a repo deployed under root while stopping nothing.

    ``project_root_str`` is both that boundary and the row's key, and defaults
    to the file's own project root.
    """
    root = project_root_str if project_root_str is not None else find_root_func(rule_file)
    if not root:
        return
    rule_info = extract_rule_file_contained(
        rule_file, find_root_func, scope=scope,
        link_boundary=Path(root), check_owner=scope == "user",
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
    """Each given user's own ``<grok home>/AGENTS.md``, de-duplicated by path.

    The vendor documents it as the global rules file, read in every project the
    CLI runs in, so it is reported against the home that owns it. A user who
    never wrote one has none, which is the common case and not a failure.
    """
    projects: List[Dict] = []
    seen = set()
    for user_home in user_homes:
        config_dir = grok_config_dir(user_home)
        if config_dir is None:
            continue
        rules_file = config_dir / GROK_GLOBAL_RULES_FILENAME
        try:
            if not rules_file.is_file():
                continue
        except OSError:
            continue
        key = _real(rules_file)
        if key in seen:
            continue
        seen.add(key)
        home = Path(user_home)
        # Bounded by the root the file sits in: a relocated root is outside the
        # home, so bounding to the home would refuse the file it points at.
        boundary = home if owned_boundary(home, config_dir) else Path(config_dir)
        rule_info = extract_rule_file_contained(
            rules_file, lambda _f, root=home: root, scope="user", user_home=boundary
        )
        if rule_info:
            projects.append({"project_root": str(home), "rules": [rule_info]})
    return projects
