"""
Shared helper functions for macOS rules extraction.

These functions are used by both Cursor and Claude Code rules extractors
on macOS to avoid code duplication.
"""

import logging
import os
import plistlib
import stat
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Optional, Tuple

from .constants import MAX_CONFIG_FILE_SIZE, MAX_SEARCH_DEPTH, SKIP_DIRS, SKIP_SYSTEM_DIRS
from .mcp_extraction_helpers import is_home_dotdir_descendant
from .project_dir_index import (
    dispatch_matches, dispatch_file_matches, marker_glob_pattern,
)
from .path_depth import relative_depth

logger = logging.getLogger(__name__)

MACHINE_APPS_DIR = Path("/Applications")


def path_scope_root(candidate: Path, user_home: Path) -> Optional[Path]:
    """The root that owns ``candidate``: machine-wide, or the scanned user's home."""
    if candidate.parent == MACHINE_APPS_DIR:
        return MACHINE_APPS_DIR
    return user_home if user_home in candidate.parents else None


def path_in_scope(candidate: Path, user_home: Path) -> bool:
    """True when ``candidate`` is really inside a root we attribute to this user.

    Lexical containment is not enough: a link anywhere below the root redirects out
    of it, and ``dir_state`` follows links, so one user's evidence could be attributed
    to another. Every component below the root is checked, hidden ones (``.Trash``)
    rejected outright. A component we cannot lstat is kept, not dropped: unknown is
    not absence.
    """
    root = path_scope_root(candidate, user_home)
    if root is None:
        return False
    current = root
    for part in candidate.relative_to(root).parts:
        if part.startswith("."):
            return False
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            return True
        if stat.S_ISLNK(mode):
            return False
    return True


_PLIST_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_BINARY", 0)
)


def read_bundle_version(app_bundle: Path) -> Optional[str]:
    """CFBundleShortVersionString, read without following a redirected Info.plist."""
    return _read_bundle_string(app_bundle, "CFBundleShortVersionString")


def read_bundle_identifier(app_bundle: Path) -> Optional[str]:
    """CFBundleIdentifier, read without following a redirected Info.plist."""
    return _read_bundle_string(app_bundle, "CFBundleIdentifier")


def _read_bundle_string(app_bundle: Path, key: str) -> Optional[str]:
    """A string value from the bundle's Info.plist.

    The bundle can sit under a user-writable home, so the plist is opened
    O_NOFOLLOW and must be a regular file: a symlink to a FIFO would otherwise
    block the whole scan under root.
    """
    info_plist = app_bundle / "Contents" / "Info.plist"
    try:
        if not stat.S_ISREG(os.lstat(info_plist).st_mode):
            return None
        fd = os.open(info_plist, _PLIST_OPEN_FLAGS)
    except OSError as e:
        logger.debug(f"Could not open {info_plist}: {e}")
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            plist = plistlib.load(fh)
    except Exception as e:
        logger.debug(f"Could not parse {info_plist}: {e}")
        return None
    value = plist.get(key) if isinstance(plist, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def macos_app_candidates(app_path: Path, user_home: Optional[Path] = None) -> List[Path]:
    """``app_path``, then the same bundle under the scanned user's ``~/Applications``,
    where a non-admin install lands. Only machine-wide paths gain the sibling."""
    candidates = [app_path]
    if app_path.parent == MACHINE_APPS_DIR:
        home = user_home if user_home is not None else Path.home()
        candidates.append(home / "Applications" / app_path.name)
    return candidates


def is_running_as_root() -> bool:
    """
    Check if the current process is running as root user.
    
    Uses os.getuid() to check if UID is 0, which is portable across
    Unix-like systems (macOS, Linux, etc.).
    
    Returns:
        True if running as root (UID 0), False otherwise
    """
    try:
        return os.getuid() == 0
    except AttributeError:
        # Windows has no uid, and Path.home() raises when the profile env is unset.
        return False


def add_rule_to_project(
    rule_info: Dict,
    project_root: str,
    projects_by_root: Dict[str, List[Dict]]
) -> None:
    """
    Add a rule to the appropriate project in the dictionary.
    
    Args:
        rule_info: Rule file information dict
        project_root: Project root path as string
        projects_by_root: Dictionary to update
    """
    if project_root not in projects_by_root:
        projects_by_root[project_root] = []

    # Remove project_root from rule since it's now at project level
    rule_without_root = {k: v for k, v in rule_info.items() if k != 'project_root'}
    projects_by_root[project_root].append(rule_without_root)


def build_project_list(projects_by_root: Dict[str, List[Dict]]) -> List[Dict]:
    """
    Convert projects dictionary to list format.
    
    Args:
        projects_by_root: Dictionary mapping project_root to list of rules
        
    Returns:
        List of project dicts with project_root and rules
    """
    return [
        {
            "project_root": project_root,
            "rules": rules
        }
        for project_root, rules in projects_by_root.items()
    ]


def should_skip_path(path: Path) -> bool:
    """
    Check if path should be skipped during search.
    
    Skips paths containing directories like node_modules, .git, venv, etc.
    
    Args:
        path: Path to check
        
    Returns:
        True if path should be skipped, False otherwise
    """
    # Same result as ``any(part in SKIP_DIRS for part in path.parts)``, but the
    # membership test runs as one C-level set intersection instead of a Python loop.
    return not SKIP_DIRS.isdisjoint(path.parts)


# Precomputed so the per-path check is a single C-level ``str.startswith`` over a
# tuple rather than a Python generator that re-iterates every skip dir per path.
_SKIP_SYSTEM_PREFIXES = tuple(SKIP_SYSTEM_DIRS)
_SKIP_SYSTEM_SOURCE = SKIP_SYSTEM_DIRS


def should_skip_system_path(path: Path) -> bool:
    """
    Check if path is in a system directory that should be skipped.

    Args:
        path: Path to check

    Returns:
        True if path should be skipped, False otherwise
    """
    global _SKIP_SYSTEM_PREFIXES, _SKIP_SYSTEM_SOURCE  # pylint: disable=global-statement
    # SKIP_SYSTEM_DIRS stays authoritative: rebuild only when it is swapped, so
    # the steady-state cost is one identity check.
    if SKIP_SYSTEM_DIRS is not _SKIP_SYSTEM_SOURCE:
        _SKIP_SYSTEM_SOURCE = SKIP_SYSTEM_DIRS
        _SKIP_SYSTEM_PREFIXES = tuple(SKIP_SYSTEM_DIRS)
    # Same result as ``any(path_str.startswith(d) for d in SKIP_SYSTEM_DIRS)``.
    return str(path).startswith(_SKIP_SYSTEM_PREFIXES)


def extract_and_add_rule(
    file_path: Path,
    find_project_root_func,
    add_func,
    projects_by_root: Dict[str, List[Dict]],
    scope: str = "project"
) -> Optional[Dict]:
    """
    Extract a rule file and add it to the projects dictionary.

    Args:
        file_path: Path to the rule file
        find_project_root_func: Function to find project root (tool-specific)
        add_func: Function to add rule to project (e.g., add_rule_to_project)
        projects_by_root: Dictionary to update
        scope: Scope of the rule ("user", "project", etc.)

    Returns:
        The extracted rule_info dict, or None if extraction failed
    """
    rule_info = extract_single_rule_file(file_path, find_project_root_func, scope=scope)
    if rule_info:
        project_root = rule_info.get('project_root')
        if project_root:
            add_func(rule_info, project_root, projects_by_root)
    return rule_info


def is_user_level_tool_dir(tool_dir: Path) -> bool:
    """
    Check if a tool directory (e.g., .cursor, .claude) is at the user level.

    On macOS, user-level means directly under /Users/<username>/.

    Args:
        tool_dir: Path to the tool directory

    Returns:
        True if this is a user-level tool directory
    """
    parent = tool_dir.parent
    users_dir = Path("/Users")
    try:
        if parent.parent == users_dir:
            return True
    except Exception:
        pass
    return False


def extract_single_rule_file(rule_file: Path, find_project_root_func, scope: str = None) -> Optional[Dict]:
    """
    Extract a single rule file with metadata.
    
    Args:
        rule_file: Path to the rule file
        find_project_root_func: Function to find project root (tool-specific)
        
    Returns:
        Dict with file info (file_path, file_name, project_root, content,
        size, last_modified, truncated) or None if extraction fails
    """
    try:
        if not rule_file.exists() or not rule_file.is_file():
            return None

        file_metadata = get_file_metadata(rule_file)
        project_root = find_project_root_func(rule_file)
        content, truncated = read_file_content(rule_file, file_metadata['size'])

        if scope is None or scope == "project":
            scope = _detect_rule_scope(rule_file)

        return {
            "file_path": str(rule_file),
            "file_name": rule_file.name,
            "project_root": str(project_root) if project_root else None,
            "content": content,
            "size": file_metadata['size'],
            "last_modified": file_metadata['last_modified'],
            "truncated": truncated,
            "scope": scope
        }

    except PermissionError as e:
        logger.warning(f"Permission denied reading {rule_file}: {e}")
        return None
    except UnicodeDecodeError as e:
        logger.warning(f"Unable to decode {rule_file} as text: {e}")
        return None
    except Exception as e:
        logger.warning(f"Error reading rule file {rule_file}: {e}")
        return None


def _detect_rule_scope(rule_file: Path) -> str:
    """
    Detect the scope of a rule file based on its location.

    Uses path structure (/Users/<anyone>/.<config_dir>/...) instead of
    Path.home() so that scope detection works correctly when running
    as root via MDM (where Path.home() is /var/root).
    """
    config_dir_names = {".cursor", ".claude", ".windsurf", ".antigravity", ".roo", ".cline", ".clinerules", ".kilocode", ".gemini"}
    try:
        parts = rule_file.resolve().parts
        # On macOS: ('/', 'Users', '<username>', '.<config_dir>', ...)
        if len(parts) >= 4 and parts[1] == "Users" and parts[3].startswith(".") and parts[3] in config_dir_names:
            return "user"
        return "project"
    except Exception:
        return "project"


def find_cursor_project_root(rule_file: Path) -> Path:
    """
    Find the project root directory for a Cursor rule file.
    
    Determines project root based on file location:
    - .cursor/*.mdc -> parent of .cursor
    - .cursor/rules/*.mdc -> parent of .cursor (2 levels up from rules)
    - .cursorrules -> directory containing the file
    
    Args:
        rule_file: Path to the rule file
        
    Returns:
        Project root path
    """
    parent = rule_file.parent
    
    # Case 1: File is directly in .cursor directory
    if parent.name == ".cursor":
        return parent.parent
    
    # Case 2: File is in .cursor/rules/ subdirectory
    if parent.name == "rules" and parent.parent.name == ".cursor":
        return parent.parent.parent
    
    # Case 3: Legacy .cursorrules file (in project root)
    if rule_file.name == ".cursorrules":
        return parent
    
    # Fallback: use the directory containing the file
    return parent


def find_claude_project_root(rule_file: Path) -> Path:
    """
    Find the project root directory for a Claude Code rule file.
    
    Determines project root based on file location:
    - .clauderules in root -> directory containing the file
    - .claude/.clauderules -> parent of .claude (2 levels up)
    - claude.md in root -> directory containing the file
    - .claude/claude.md -> parent of .claude (2 levels up)
    
    Args:
        rule_file: Path to the rule file
        
    Returns:
        Project root path
    """
    parent = rule_file.parent

    if parent.name == "rules" and parent.parent.name == ".claude":
        return parent.parent.parent

    if parent.name == ".claude":
        return parent.parent

    for ancestor in rule_file.parents:
        if ancestor.name == ".claude":
            return ancestor.parent

    return parent


def find_windsurf_project_root(rule_file: Path) -> Path:
    """
    Find the project root directory for a Windsurf rule file.
    
    Determines project root based on file location:
    - .windsurf/rules/* -> parent of .windsurf (2 levels up from rules)
    - ~/.windsurf/global_rules.md -> home directory (special case for global rules)
    
    Args:
        rule_file: Path to the rule file
        
    Returns:
        Project root path
    """
    parent = rule_file.parent
    
    # Case 1: File is in .windsurf/rules/ subdirectory
    if parent.name == "rules" and parent.parent.name == ".windsurf":
        return parent.parent.parent
    
    # Case 2: Global rules file in ~/.windsurf/global_rules.md
    # Use the .windsurf directory's parent (which would be home directory)
    if parent.name == ".windsurf" and rule_file.name == "global_rules.md":
        return parent.parent
    
    # Case 3: File is directly in .windsurf directory (shouldn't happen per docs, but handle it)
    if parent.name == ".windsurf":
        return parent.parent
    
    # Fallback: use the directory containing the file
    return parent


def find_gemini_cli_project_root(rule_file: Path) -> Path:
    """
    Find the project root directory for a Gemini CLI rule file.
    
    For Gemini CLI rules:
    - Global rules in ~/.gemini/GEMINI.md -> home directory
    - Project rules: GEMINI.md in current directory or parent -> directory containing GEMINI.md
    - Sub-directory rules: GEMINI.md in subdirectories -> directory containing GEMINI.md
    
    Args:
        rule_file: Path to the rule file (GEMINI.md)
        
    Returns:
        Project root path
    """
    parent = rule_file.parent
    
    # Case 1: Global rules in ~/.gemini/GEMINI.md
    # Return the .gemini directory's parent (which would be home directory)
    if parent.name == ".gemini" and rule_file.name.upper() == "GEMINI.MD":
        return parent.parent  # Home directory
    
    # Case 2: Project or sub-directory rules
    # For Gemini CLI, the directory containing GEMINI.md is the project root
    # (could be actual project root or a subdirectory)
    return parent


def get_file_metadata(rule_file: Path) -> Dict[str, str]:
    """
    Get file metadata (size and last modified timestamp).
    
    Args:
        rule_file: Path to the rule file
        
    Returns:
        Dict with 'size' (int) and 'last_modified' (str) keys
    """
    stat = rule_file.stat()
    return {
        'size': stat.st_size,
        'last_modified': datetime.utcfromtimestamp(stat.st_mtime).isoformat() + "Z"
    }


def read_file_content(rule_file: Path, file_size: int) -> Tuple[str, bool]:
    """
    Read file content, truncating if necessary.
    
    Args:
        rule_file: Path to the rule file
        file_size: Size of the file in bytes
        
    Returns:
        Tuple of (content, truncated) where truncated is True if file was truncated
    """
    if file_size > MAX_CONFIG_FILE_SIZE:
        logger.warning(
            f"Rule file {rule_file} exceeds size limit "
            f"({file_size} > {MAX_CONFIG_FILE_SIZE} bytes). Truncating."
        )
        return read_truncated_file(rule_file), True
    
    return rule_file.read_text(encoding='utf-8', errors='replace'), False


def read_truncated_file(file_path: Path) -> str:
    """
    Read file content up to max size bytes.
    
    Args:
        file_path: Path to the file
        
    Returns:
        Truncated file content as string
    """
    try:
        with open(file_path, 'rb') as f:
            content_bytes = f.read(MAX_CONFIG_FILE_SIZE)
            return content_bytes.decode('utf-8', errors='replace')
    except Exception as e:
        logger.warning(f"Error reading truncated file {file_path}: {e}")
        return ""


def should_process_directory(directory: Path, root_path: Path) -> bool:
    """
    Check if a directory should be processed.
    
    Args:
        directory: Path to directory
        root_path: Root search path
        
    Returns:
        True if directory should be processed
    """
    if should_skip_path(directory):
        return False

    try:
        depth = relative_depth(directory, root_path)
        return depth <= MAX_SEARCH_DEPTH
    except ValueError:
        return False


def should_process_file(file_path: Path, root_path: Path) -> bool:
    """
    Check if a file should be processed.
    
    Args:
        file_path: Path to file
        root_path: Root search path
        
    Returns:
        True if file should be processed
    """
    if should_skip_path(file_path):
        return False

    try:
        depth = relative_depth(file_path, root_path)
        return depth <= MAX_SEARCH_DEPTH
    except ValueError:
        return False


def get_top_level_directories(root_path: Path) -> List[Path]:
    """
    Get top-level directories from root path, skipping system directories.
    
    Args:
        root_path: Root path to iterate (typically Path("/"))
        
    Returns:
        List of top-level directory paths
    """
    top_level_dirs = []
    for item in root_path.iterdir():
        try:
            if item.is_dir() and not should_skip_system_path(item):
                top_level_dirs.append(item)
        except (PermissionError, OSError):
            continue
    return top_level_dirs


def scan_user_directories(check_func) -> Optional[Path]:
    """
    Scan /Users directory for tool installations when running as root.
    
    When running as root, this function scans all user directories in /Users
    to find tool installations. This is useful for MDM deployments where
    tools are installed per-user.
    
    Args:
        check_func: Function that takes a user_dir Path and returns a Path
                    if tool is found, or None if not found.
                    Signature: check_func(user_dir: Path) -> Optional[Path]
    
    Returns:
        Path to the first found tool installation, or None if not found
    """
    if not is_running_as_root():
        return None
    
    users_dir = Path("/Users")
    if not users_dir.exists():
        return None
    
    for user_dir in users_dir.iterdir():
        if user_dir.is_dir() and not user_dir.name.startswith('.'):
            try:
                result = check_func(user_dir)
                if result:
                    return result
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping user directory {user_dir}: {e}")
                continue
    
    return None


def extract_project_level_rules_with_fallback(
    root_path: Path,
    tool_dir_name: str,
    extract_from_dir_func,
    walk_for_dirs_func,
    projects_by_root: Dict[str, List[Dict]],
    file_marker_names=None,
    extract_from_file_func=None,
) -> None:
    """
    Shared helper for extracting project-level rules with root path handling.
    
    This function handles the common pattern of:
    1. If searching from root (/), get top-level directories and walk each
    2. If searching from non-root, use rglob to find tool directories
    3. Fallback to home directory if root access fails
    
    Args:
        root_path: Root directory to search from (Path("/") for system-wide, or home)
        tool_dir_name: Name of the tool directory to search for (e.g., ".cursor", ".windsurf")
        extract_from_dir_func: Function to extract rules from a found tool directory
                              Signature: func(tool_dir: Path, projects_by_root: Dict)
        walk_for_dirs_func: Function to recursively walk for tool directories
                           Signature: func(root_path: Path, current_dir: Path, 
                                          projects_by_root: Dict, current_depth: int)
        projects_by_root: Dictionary to populate with rules grouped by project root
    """
    # When searching from root, iterate top-level directories first to avoid system paths
    if root_path == Path("/"):
        try:
            # Get top-level directories, skipping system ones
            top_level_dirs = get_top_level_directories(root_path)
            
            # Search each top-level directory (like /Users, /opt, etc.)
            for top_dir in top_level_dirs:
                try:
                    walk_for_dirs_func(root_path, top_dir, projects_by_root, current_depth=1)
                except (PermissionError, OSError) as e:
                    logger.debug(f"Skipping {top_dir}: {e}")
                    continue
        except (PermissionError, OSError) as e:
            logger.warning(f"Error accessing root directory: {e}")
            # Fallback to home directory
            logger.info("Falling back to home directory search")
            home_path = Path.home()
            extract_project_level_rules_with_fallback(
                home_path, tool_dir_name, extract_from_dir_func,
                walk_for_dirs_func, projects_by_root,
                file_marker_names, extract_from_file_func,
            )
    else:
        # For non-root paths, use standard rglob
        for tool_dir in root_path.rglob(tool_dir_name):
            try:
                if not should_process_directory(tool_dir, root_path):
                    continue

                # Extract rules from this tool directory
                extract_from_dir_func(tool_dir, projects_by_root)
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {tool_dir}: {e}")
                continue
        if file_marker_names and extract_from_file_func is not None:
            for name in sorted(file_marker_names):
                for marker in root_path.rglob(marker_glob_pattern(name)):
                    try:
                        if marker.is_symlink() or not marker.is_file():
                            continue
                        if not should_process_directory(marker.parent, root_path):
                            continue
                        extract_from_file_func(marker, projects_by_root)
                    except (PermissionError, OSError) as e:
                        logger.debug(f"Skipping {marker}: {e}")
                        continue


# macOS project-walk prune (skip dirs + system dirs + hidden home-level tool
# dirs). The id keys the index cache; keep it unique per prune policy.
def _macos_project_skip(item: Path) -> bool:
    return (should_skip_path(item) or should_skip_system_path(item)
            or is_home_dotdir_descendant(item))


_MACOS_PROJECT_SKIP_ID = "macos_project"


def walk_for_tool_directories(
    root_path: Path,
    current_dir: Path,
    tool_dir_name: str,
    extract_from_dir_func,
    projects_by_root: Dict[str, List[Dict]],
    current_depth: int = 0,
    file_marker_names=None,
    extract_from_file_func=None,
) -> None:
    """
    Find each tool-specific dir under ``current_dir`` and extract from it.

    Routes through the shared directory index, falling back to an independent
    walk if the index faults. ``current_depth`` is unused (retained for call-site
    compatibility).

    Args:
        root_path: Root search path (for depth calculation)
        current_dir: Current directory being processed
        tool_dir_name: Name of the tool directory to look for (e.g., ".cursor")
        extract_from_dir_func: func(tool_dir: Path, projects_by_root: Dict)
        projects_by_root: Dictionary to populate with rules
    """
    def on_match(tool_dir: Path) -> None:
        try:
            extract_from_dir_func(tool_dir, projects_by_root)
        except (PermissionError, OSError):
            pass
        except Exception as e:
            logger.debug(f"Error processing {tool_dir}: {e}")

    dispatch_matches(
        root_path, current_dir, _macos_project_skip, _MACOS_PROJECT_SKIP_ID,
        lambda name: name == tool_dir_name, on_match,
        # The shared index stores only hidden dirs; a non-hidden marker must use
        # the direct walk or it would silently never match.
        markers_all_hidden=tool_dir_name.startswith("."),
    )

    if file_marker_names and extract_from_file_func is not None:
        # Project-root marker FILES (e.g. opencode.json) from the same index.
        def on_file(marker: Path) -> None:
            try:
                extract_from_file_func(marker, projects_by_root)
            except (PermissionError, OSError):
                pass
            except Exception as e:
                logger.debug(f"Error processing {marker}: {e}")

        dispatch_file_matches(
            root_path, current_dir, _macos_project_skip, _MACOS_PROJECT_SKIP_ID,
            file_marker_names, on_file,
        )


def extract_project_level_mcp_configs_with_fallback(
    root_path: Path,
    tool_dir_name: str,
    global_tool_dir: Path,
    extract_from_dir_func,
    walk_for_configs_func,
    should_skip_func
) -> List[Dict]:
    """
    Shared helper for extracting project-level MCP configs with root path handling.
    
    This function handles the common pattern of:
    1. If searching from root (/), get top-level directories and walk each
    2. If searching from non-root, use rglob to find tool directories
    3. Fallback to home directory if root access fails
    
    Args:
        root_path: Root directory to search from (Path("/") for system-wide, or home)
        tool_dir_name: Name of the tool directory to search for (e.g., ".cursor", ".windsurf")
        global_tool_dir: Path to the global tool directory to skip
        extract_from_dir_func: Function to extract MCP from a found tool directory
                              Signature: func(tool_dir: Path, projects: List, global_dir: Path)
        walk_for_configs_func: Function to recursively walk for MCP configs
                             Signature: func(root_path: Path, current_dir: Path, projects: List,
                                            global_dir: Path, should_skip: Callable, depth: int)
        should_skip_func: Function to check if a path should be skipped
    
    Returns:
        List of project dicts with MCP configs
    """
    projects = []
    
    try:
        # Get top-level directories, skipping system ones
        top_level_dirs = get_top_level_directories(root_path)
        
        # Search each top-level directory
        for top_dir in top_level_dirs:
            try:
                walk_for_configs_func(
                    root_path, top_dir, projects, global_tool_dir,
                    should_skip_func, current_depth=1
                )
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {top_dir}: {e}")
                continue
    except (PermissionError, OSError) as e:
        logger.warning(f"Error accessing root directory: {e}")
        # Fallback to home directory
        logger.info("Falling back to home directory search")
        home_path = Path.home()
        
        for tool_dir in home_path.rglob(tool_dir_name):
            try:
                if not should_process_directory(tool_dir, home_path):
                    continue
                extract_from_dir_func(tool_dir, projects, global_tool_dir)
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {tool_dir}: {e}")
                continue
    
    return projects
