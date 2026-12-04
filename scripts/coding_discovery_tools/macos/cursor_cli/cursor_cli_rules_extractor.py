"""
Cursor CLI rules extraction for macOS systems.

Extracts Cursor CLI configuration files (.mdc files) from all projects
on the user's machine, grouping them by project root.

- user: Global user rules in ~/.cursor/rules/*.mdc
- project: Project-specific rules in .cursor/*.mdc, .cursor/rules/*.mdc, .cursorrules
"""

import logging
from pathlib import Path
from typing import List, Dict

from ...coding_tool_base import BaseCursorCliRulesExtractor
from ...macos_extraction_helpers import (
    add_rule_to_project,
    build_project_list,
    find_cursor_project_root,
    extract_project_level_rules_with_fallback,
    walk_for_tool_directories,
    is_running_as_root,
    scan_user_directories,
)
from ...cursor_rules_helpers import (
    PROJECT_RULES_MARKERS,
    add_contained_rule,
    add_marker_rules_file,
    cursor_cli_rule_files,
    is_user_scope_rules_file,
    symlinked_legacy_rules_file,
)

logger = logging.getLogger(__name__)


class MacOSCursorCliRulesExtractor(BaseCursorCliRulesExtractor):
    """Extractor for Cursor CLI rules on macOS systems."""

    def extract_all_cursor_cli_rules(self) -> List[Dict]:
        """
        Extract all Cursor CLI rules from all projects on macOS.
        """
        projects_by_root = {}

        logger.info("Extracting user-level Cursor CLI rules...")
        self._extract_user_level_rules(projects_by_root)

        root_path = Path("/")

        logger.info(f"Searching for Cursor CLI rules from root: {root_path}")
        self._extract_project_level_rules(root_path, projects_by_root)

        return build_project_list(projects_by_root)

    def _extract_user_level_rules(self, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract user-level Cursor CLI rules from ~/.cursor/.
        """
        def extract_for_user(user_home: Path) -> None:
            user_cursor_dir = user_home / ".cursor"

            if not user_cursor_dir.exists() or not user_cursor_dir.is_dir():
                return

            for rule_file in cursor_cli_rule_files(user_cursor_dir):
                add_contained_rule(rule_file, find_cursor_project_root,
                                   add_rule_to_project, projects_by_root,
                                   str(user_home), "user")

        if is_running_as_root():
            scan_user_directories(extract_for_user)
        else:
            extract_for_user(Path.home())

    def _extract_project_level_rules(self, root_path: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract project-level rules recursively from all projects.
        """
        def walk_for_cursor_dirs(root: Path, current: Path, projects: Dict, current_depth: int = 0) -> None:
            walk_for_tool_directories(
                root, current, ".cursor", self._extract_rules_from_cursor_directory,
                projects, current_depth,
                file_marker_names=PROJECT_RULES_MARKERS,
                extract_from_file_func=self._extract_project_rules_file,
            )

        extract_project_level_rules_with_fallback(
            root_path,
            ".cursor",
            self._extract_rules_from_cursor_directory,
            walk_for_cursor_dirs,
            projects_by_root,
            file_marker_names=PROJECT_RULES_MARKERS,
            extract_from_file_func=self._extract_project_rules_file,
        )

    def _extract_rules_from_cursor_directory(self, cursor_dir: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract all rule files from a .cursor directory (project scope).
        """
        # The row key is the project the directory sits in. Deriving it from
        # the file instead would invent one per subdirectory, now that these
        # are read to any depth.
        for rule_file in cursor_cli_rule_files(cursor_dir):
            add_contained_rule(rule_file, find_cursor_project_root,
                               add_rule_to_project, projects_by_root,
                               str(cursor_dir.parent))

        linked_legacy = symlinked_legacy_rules_file(cursor_dir.parent)
        if linked_legacy is not None:
            self._extract_project_rules_file(linked_legacy, projects_by_root,
                                             vetted_link=True)

    def _extract_project_rules_file(self, rules_file: Path, projects_by_root: Dict[str, List[Dict]],
                                    vetted_link: bool = False) -> None:
        """One project's rules file, found as a project-root marker.

        ``.cursorrules`` and ``AGENTS.md`` are each read at a project root with
        no ``.cursor/`` directory beside them, so keying off that directory
        missed such a project whole.
        """
        # A file in another tool's config dir is that tool's:
        # ``~/.codex/AGENTS.md`` is Codex's global rules.
        if is_user_scope_rules_file(rules_file):
            return

        add_marker_rules_file(rules_file, find_cursor_project_root,
                              add_rule_to_project, projects_by_root,
                              vetted_link=vetted_link)
