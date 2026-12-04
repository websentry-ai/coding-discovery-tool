"""
Shared helper functions for Cursor rules extraction.

This module contains OS-agnostic functions used by both macOS and Windows
Cursor rules extractors to avoid code duplication.
"""

from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .agent_host_identity import grok_config_dir
from .mcp_extraction_helpers import is_home_dotdir_descendant
from .path_containment import _real, is_within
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
    """True when this project-root marker is not a project's file at all.

    Two shapes, each of which would otherwise invent a project that does not
    exist: a file directly in a home, which is the user's own, and one inside a
    hidden directory, which is some tool's own config -- ``~/.codex/AGENTS.md``
    is Codex's global rules, not a Cursor project's. Only the macOS walk prunes
    the second, so the handler all three platforms share has to.

    A file sitting directly in a home laid out some other way (``/srv/home/<u>``)
    is still taken for a project rooted at that home: there is nothing in the
    path to tell a home from a project, and every guard in this codebase draws
    that line at the canonical layouts.
    """
    path = Path(rules_file)
    # Inside a hidden directory: somebody's config dir whatever the home layout,
    # which is the shape that does not depend on recognising the home at all.
    # The second check catches the same thing further down a canonical home.
    if path.parent.name.startswith(".") or is_home_dotdir_descendant(path):
        return True
    # Directly in a home. ``/root`` is one, and an MDM scan runs as root.
    parts = path.parts
    if len(parts) >= 3 and parts[1] == "root":
        return len(parts) == 3
    return len(parts) == 4 and parts[1] in ("Users", "home")


def _owning_home(path: Path) -> Optional[Path]:
    """The home ``path`` sits under, on the canonical layouts above, or None.

    ``/root`` included: it is a home that is not under a users dir.
    """
    parts = Path(path).parts
    if len(parts) >= 3 and parts[1] == "root":
        return Path(*parts[:2])
    if len(parts) >= 4 and parts[1] in ("Users", "home"):
        return Path(*parts[:3])
    return None


def symlinked_legacy_rules_file(project_root_path: Path) -> Optional[Path]:
    """The project's ``.cursorrules`` when it is a link inside the project.

    The shared marker index judges the link itself, so a linked legacy file never
    reaches the marker handler. A link to a rules file elsewhere in the same repo
    or to one a dotfile manager keeps elsewhere in the same home is a real layout
    and was reported before the marker route, so it still is -- but only within
    that home: a root scan reads every home, where a link out of one would report
    another account's file as this project's rules.
    """
    legacy = project_root_path / ".cursorrules"
    try:
        if not legacy.is_symlink():
            return None
    except OSError:
        return None
    return legacy if legacy_rules_file_is_readable(legacy) else None


def legacy_rules_file_is_readable(legacy_file: Path) -> bool:
    """True when this ``.cursorrules`` may be read for the project it sits in.

    A plain file always. A link only when it resolves inside the home that owns
    the project: a dotfile manager keeps the real file outside the repo, which is
    a real layout, while a root scan reads every home, where a link out of the
    home would report another account's file as this project's rules. Off a
    canonical layout there is no home to bound it to, so the project is.
    """
    try:
        if not legacy_file.is_file():
            return False
        if not legacy_file.is_symlink():
            return True
        boundary = _owning_home(legacy_file) or legacy_file.parent
        return is_within(legacy_file, _real(boundary))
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


def _extract_files_from_dir(
    directory: Path,
    extract_func,
    find_root_func,
    add_func,
    projects_by_root: Dict[str, List[Dict]],
    project_root_str: str,
    scope: str
) -> None:
    """Extract .mdc and .md rule files from a single directory."""
    for mdc_file in directory.glob("*.mdc"):
        rule_info = extract_func(mdc_file, find_root_func, scope=scope)
        if rule_info:
            add_func(rule_info, project_root_str, projects_by_root)
    for md_file in directory.glob("*.md"):
        if is_cursor_rule_md_file(md_file.name):
            rule_info = extract_func(md_file, find_root_func, scope=scope)
            if rule_info:
                add_func(rule_info, project_root_str, projects_by_root)


def extract_cursor_rules_from_dir(
    base_dir: Path,
    extract_func,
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
        extract_func: Function to extract a single rule file
        find_root_func: Function to find project root
        add_func: Function to add rule to project dict
        projects_by_root: Dictionary to populate with rules
        project_root_str: Project root path string for these rules
        scope: Rule scope ("user" or "project")
    """
    _extract_files_from_dir(
        base_dir, extract_func, find_root_func, add_func,
        projects_by_root, project_root_str, scope
    )
    rules_dir = base_dir / "rules"
    if rules_dir.exists() and rules_dir.is_dir():
        _extract_files_from_dir(
            rules_dir, extract_func, find_root_func, add_func,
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
        rule_info = extract_rule_file_contained(
            rules_file, lambda _f, root=home: root, scope="user", user_home=home
        )
        if rule_info:
            projects.append({"project_root": str(home), "rules": [rule_info]})
    return projects
