"""
Cursor rules extraction for macOS systems.

Extracts Cursor IDE configuration files (.mdc files) from all projects
on the user's machine, grouping them by project root.

Supports two scopes:
- user: Global user rules in ~/.cursor/rules/*.mdc
- project: Project-specific rules in .cursor/*.mdc, .cursor/rules/*.mdc, .cursorrules
"""

import logging
from pathlib import Path
from typing import List, Dict

from ...coding_tool_base import BaseCursorRulesExtractor
from ...constants import MAX_SEARCH_DEPTH, scan_dir_entries
from ...cursor_rules_helpers import (
    is_user_scope_rules_file,
    is_cursor_rule_md_file, is_agents_md_file, extract_cursor_rules_from_dir,
    LEGACY_RULES_MARKERS,
    legacy_rules_file_for_project_dir,
)
from ...macos_extraction_helpers import (
    add_rule_to_project,
    build_project_list,
    extract_and_add_rule,
    extract_single_rule_file,
    find_cursor_project_root,
    extract_project_level_rules_with_fallback,
    is_user_level_tool_dir,
    walk_for_tool_directories,
    is_running_as_root,
    scan_user_directories,
    should_skip_path,
    should_skip_system_path,
)

logger = logging.getLogger(__name__)


class MacOSCursorRulesExtractor(BaseCursorRulesExtractor):
    """Extractor for Cursor rules on macOS systems."""

    def extract_all_cursor_rules(self) -> List[Dict]:
        """
        Extract all Cursor rules from all projects on macOS.

        Extracts rules from two scopes:
        - user: Global user rules in ~/.cursor/rules/*.mdc (scope="user")
        - project: Project-specific rules (scope="project")

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root directory
            - rules: List of rule file dicts (with scope field)
        """
        projects_by_root = {}

        # Extract user-level rules from ~/.cursor/
        logger.info("Extracting user-level Cursor rules...")
        self._extract_user_level_rules(projects_by_root)

        # Extract project-level rules from system root (for MDM deployment)
        root_path = Path("/")

        logger.info(f"Searching for Cursor rules from root: {root_path}")
        self._extract_project_level_rules(root_path, projects_by_root)

        # Convert dictionary to list of project objects
        return build_project_list(projects_by_root)

    def _extract_user_level_rules(self, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract user-level Cursor rules from ~/.cursor/.

        When running as root, scans all user directories.

        Args:
            projects_by_root: Dictionary to populate with rules grouped by project root
        """
        def extract_for_user(user_home: Path) -> None:
            """Extract user-level rules for a specific user."""
            user_cursor_dir = user_home / ".cursor"

            if not user_cursor_dir.exists() or not user_cursor_dir.is_dir():
                return

            extract_cursor_rules_from_dir(
                user_cursor_dir, extract_single_rule_file, find_cursor_project_root,
                add_rule_to_project, projects_by_root, str(user_home), scope="user"
            )

        # When running as root, scan all user directories
        if is_running_as_root():
            scan_user_directories(extract_for_user)
        else:
            extract_for_user(Path.home())

    def _extract_project_level_rules(self, root_path: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract project-level rules recursively from all projects.
        
        Args:
            root_path: Root directory to search from (system root for MDM)
            projects_by_root: Dictionary to populate with rules grouped by project root
        """
        def walk_for_cursor_dirs(root: Path, current: Path, projects: Dict, current_depth: int = 0) -> None:
            """Wrapper to use shared walk helper with tool-specific extraction."""
            walk_for_tool_directories(
                root, current, ".cursor", self._extract_rules_from_cursor_directory,
                projects, current_depth,
                file_marker_names=LEGACY_RULES_MARKERS,
                extract_from_file_func=self._extract_legacy_rules_file,
            )
        
        extract_project_level_rules_with_fallback(
            root_path,
            ".cursor",
            self._extract_rules_from_cursor_directory,
            walk_for_cursor_dirs,
            projects_by_root,
            file_marker_names=LEGACY_RULES_MARKERS,
            extract_from_file_func=self._extract_legacy_rules_file,
        )


    def _extract_rules_from_cursor_directory(self, cursor_dir: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract all rule files from a .cursor directory (project scope).

        Args:
            cursor_dir: Path to .cursor directory
            projects_by_root: Dictionary to populate with rules grouped by project root
        """
        if is_user_level_tool_dir(cursor_dir):
            return

        # Extract .mdc and .md files from .cursor/ and .cursor/rules/
        project_root_path = cursor_dir.parent
        extract_cursor_rules_from_dir(
            cursor_dir, extract_single_rule_file, find_cursor_project_root,
            add_rule_to_project, projects_by_root, str(project_root_path), scope="project"
        )

        try:
            for item in project_root_path.iterdir():
                if item.is_file() and is_agents_md_file(item.name):
                    extract_and_add_rule(
                        item, find_cursor_project_root, add_rule_to_project,
                        projects_by_root, scope="project"
                    )
                    break  # Only one AGENTS.md per directory
        except (PermissionError, OSError):
            pass

        # Walk for nested AGENTS.md in subdirectories (skip root -- already handled above)
        try:
            for subdir in project_root_path.iterdir():
                try:
                    if subdir.is_dir() and not subdir.name.startswith(".") and not subdir.is_symlink():
                        if not should_skip_path(subdir) and not should_skip_system_path(subdir):
                            self._walk_for_agents_md(project_root_path, subdir, projects_by_root, current_depth=1)
                except (PermissionError, OSError):
                    continue
        except (PermissionError, OSError):
            pass

        # Collected here, not through the marker handler: this directory says
        # its parent is a project, which that handler cannot know.
        legacy = legacy_rules_file_for_project_dir(cursor_dir.parent)
        if legacy is not None:
            self._collect_rules_file(legacy, projects_by_root)

    def _extract_legacy_rules_file(self, legacy_file: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """One project's legacy ``.cursorrules``, found as a project-root marker.

        Matched as a file in its own right, not beside a ``.cursor/`` directory:
        the legacy format predates that directory and a repo that never migrated
        has nothing else, so keying off the directory missed the project whole.
        """
        # A file directly in a home would invent a project rooted at the whole
        # home, which the directory callback refuses too, and one inside a tool's
        # config dir is that tool's. The CLI reads the home as a working
        # directory and does collect that one.
        if is_user_level_tool_dir(legacy_file) or is_user_scope_rules_file(legacy_file):
            return

        self._collect_rules_file(legacy_file, projects_by_root)

    def _collect_rules_file(self, rules_file: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """Read one project rules file and file it under its project root."""
        extract_and_add_rule(
            rules_file, find_cursor_project_root, add_rule_to_project,
            projects_by_root, scope="project"
        )

    def _walk_for_agents_md(
        self,
        root_path: Path,
        current_dir: Path,
        projects_by_root: Dict[str, List[Dict]],
        current_depth: int = 0
    ) -> None:
        """
        Walk project subdirectories looking for nested AGENTS.md files.

        Args:
            root_path: Project root path (for depth calculation)
            current_dir: Current directory being walked
            projects_by_root: Dictionary to populate with rules
            current_depth: Current recursion depth
        """
        if current_depth > MAX_SEARCH_DEPTH:
            return

        try:
            for _entry in scan_dir_entries(current_dir):
                item = Path(_entry.path)
                try:
                    if should_skip_path(item) or should_skip_system_path(item):
                        continue

                    if _entry.is_dir():
                        if item.name.startswith("."):
                            continue

                        if _entry.is_symlink():
                            continue

                        if (item / ".cursor").is_dir():
                            continue

                        self._walk_for_agents_md(root_path, item, projects_by_root, current_depth + 1)

                    elif _entry.is_file() and is_agents_md_file(item.name):
                        extract_and_add_rule(
                            item, find_cursor_project_root, add_rule_to_project,
                            projects_by_root, scope="project"
                        )

                except (PermissionError, OSError):
                    continue
                except Exception as e:
                    logger.debug(f"Error processing {item}: {e}")
                    continue

        except (PermissionError, OSError):
            pass
        except Exception as e:
            logger.debug(f"Error walking for AGENTS.md in {current_dir}: {e}")


