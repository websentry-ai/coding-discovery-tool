"""
Cline rules extraction for Windows systems.

Extracts Cline configuration files from .clinerules directories and global rules
on the user's machine, grouping them by project root.
"""

import logging
import os
from pathlib import Path
from typing import List, Dict

from ...coding_tool_base import BaseClineRulesExtractor
from ...rule_read_helpers import read_rule_file_contained
from ...utils import windows_user_homes
from ...windows_extraction_helpers import (
    add_rule_to_project,
    build_project_list,
    walk_for_tool_directories,
)

logger = logging.getLogger(__name__)


def find_cline_project_root(rule_file: Path) -> Path:
    """
    Find the project root directory for a Cline rule file.
    
    For Cline rules:
    - Files in .clinerules/ directory -> parent of .clinerules (project root)
    - Global rules -> home directory
    
    Args:
        rule_file: Path to the rule file
        
    Returns:
        Project root path
    """
    parent = rule_file.parent
    
    # Case 1: File is in .clinerules directory (workspace rules)
    if parent.name == ".clinerules":
        return parent.parent
    
    # Case 2: Global rules (in ~/Documents/Cline/Rules or ~/Cline/Rules)
    # Return the directory containing the Rules folder as project root
    if parent.name == "Rules":
        # Check if it's in Documents/Cline or just Cline
        if parent.parent.name == "Cline":
            return parent.parent.parent  # ~/Documents or ~
    
    # Default: return parent directory
    return parent


def _drive(path: str) -> str:
    return os.path.normcase(os.path.splitdrive(path)[0])


def _redirect_is_trusted(home) -> bool:
    """A redirect is followed only for ``<drive>\\<dir>\\<name>`` (``C:\\Users\\me``): its
    parents are top-level and replacing them takes administrator rights. A redirect
    further down is user-writable, so it fails closed."""
    return len(Path(os.path.abspath(str(home))).parts) == 3


class WindowsClineRulesExtractor(BaseClineRulesExtractor):
    """Extractor for Cline rules on Windows systems."""

    def extract_all_cline_rules(self) -> List[Dict]:
        """
        Extract all Cline rules from all projects on Windows.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root directory
            - rules: List of rule file dicts (without project_root field)
        """
        projects_by_root = {}

        # Extract global rules
        self._extract_global_rules(projects_by_root)

        # Extract project-level rules from root drive (for MDM deployment)
        root_drive = Path.home().anchor  # Gets the root drive like "C:\"
        root_path = Path(root_drive)
        
        logger.info(f"Searching for Cline rules from root: {root_path}")
        self._extract_project_level_rules(root_path, projects_by_root)
        try:
            self._extract_relocated_profiles(projects_by_root)
        except Exception as e:  # noqa: BLE001 - an optional extra scan must not discard the drive scan
            logger.debug(f"Relocated profile scan failed: {e}")

        # Convert dictionary to list of project objects
        return build_project_list(projects_by_root)

    def _extract_relocated_profiles(self, projects_by_root: Dict[str, List[Dict]]) -> None:
        """Scan, at its real location, each profile that is listed on another drive or that a
        link or junction relocates (``C:\\Users`` -> ``D:\\Users``). Its projects carry real
        paths, which the containment check compares as written, so no redirected parent is
        trusted at read time. A profile's location is the one Windows records (admin-written
        ``ProfileList``) or its link target, so redirecting it takes administrator rights."""
        try:
            drive = _drive(Path.home().anchor)
            homes = [Path.home(), *windows_user_homes().values()]
        except (RuntimeError, OSError):
            return
        reals = set()
        for home in homes:
            try:
                real = os.path.realpath(str(home))
                if real.startswith("\\\\"):  # a network share is never scanned
                    continue
                if os.path.normcase(real) != os.path.normcase(os.path.abspath(str(home))):
                    if _redirect_is_trusted(home):
                        reals.add(real)
                    else:
                        logger.warning(f"Not following redirected profile {home}: only top-level redirects are trusted")
                elif _drive(real) != drive:
                    reals.add(real)
            except (OSError, ValueError):
                continue
        for real in sorted(reals):
            try:
                logger.info(f"Searching for Cline rules in relocated profile: {real}")
                found: Dict[str, List[Dict]] = {}
                self._extract_project_level_rules(Path(real), found)
                seen = {os.path.normcase(k) for k in projects_by_root}
                for root, rules in found.items():  # an earlier scan may already have reached it
                    if os.path.normcase(root) not in seen:
                        projects_by_root[root] = rules
            except Exception as e:  # noqa: BLE001 - one bad profile must not hide the others
                logger.warning(f"Relocated profile scan failed for {real}: {e}")

    def _extract_global_rules(self, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract global Cline rules from ~/Documents/Cline/Rules or ~/Cline/Rules.
        
        Args:
            projects_by_root: Dictionary to populate with rules grouped by project root
        """
        user_home = Path.home()
        
        # Primary location: ~/Documents/Cline/Rules
        global_rules_path = user_home / "Documents" / "Cline" / "Rules"
        
        # Fallback location: ~/Cline/Rules
        if not global_rules_path.exists():
            global_rules_path = user_home / "Cline" / "Rules"
        
        if global_rules_path.exists() and global_rules_path.is_dir():
            try:
                # Extract all .md files from global rules directory
                for rule_file in global_rules_path.glob("*.md"):
                    if rule_file.is_file():
                        # Use custom find_project_root function for Cline
                        rule_info = self._extract_single_rule_file_with_root(rule_file, user_home)
                        if rule_info:
                            project_root = rule_info.get('project_root')
                            if project_root:
                                add_rule_to_project(rule_info, project_root, projects_by_root)
            except Exception as e:
                logger.debug(f"Error extracting global Cline rules: {e}")

    def _extract_single_rule_file_with_root(self, rule_file: Path, user_home: Path = None) -> Dict:
        """
        Extract a single rule file with metadata using Cline-specific project root finder.
        
        Args:
            rule_file: Path to the rule file
            user_home: Containment root for global rules; project rules use their project root

        Returns:
            Dict with file info or None if extraction fails
        """
        try:
            if not rule_file.exists() or not rule_file.is_file():
                return None

            project_root = find_cline_project_root(rule_file)
            if user_home is not None:
                contained = read_rule_file_contained(rule_file, user_home, allow_symlink=True)
            else:
                # within= checks the opened handle against the walked path, so a project dir swapped for a junction is refused.
                contained = read_rule_file_contained(rule_file, project_root, allow_symlink=False, within=project_root)
            if contained is None:
                return None
            content, truncated, size, last_modified = contained

            return {
                "file_path": str(rule_file),
                "file_name": rule_file.name,
                "project_root": str(project_root) if project_root else None,
                "content": content,
                "size": size,
                "last_modified": last_modified,
                "truncated": truncated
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

    def _extract_project_level_rules(self, root_path: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """
        Extract project-level rules recursively from all projects.

        Uses the shared directory index so the drive is walked once for all tools,
        not walked again by each tool.

        Args:
            root_path: Root directory to search from (root drive for MDM)
            projects_by_root: Dictionary to populate with rules grouped by project root
        """
        walk_for_tool_directories(
            root_path, root_path, ".clinerules",
            self._extract_rules_from_clinerules_directory, projects_by_root,
        )

    def _extract_rules_from_clinerules_directory(
        self, clinerules_dir: Path, projects_by_root: Dict[str, List[Dict]]
    ) -> None:
        """
        Extract all rule files from a .clinerules directory.
        
        Args:
            clinerules_dir: Path to .clinerules directory
            projects_by_root: Dictionary to populate with rules grouped by project root
        """
        # Extract all .md files from .clinerules directory
        for rule_file in clinerules_dir.glob("*.md"):
            if rule_file.is_file():
                rule_info = self._extract_single_rule_file_with_root(rule_file)
                if rule_info:
                    project_root = rule_info.get('project_root')
                    if project_root:
                        add_rule_to_project(rule_info, project_root, projects_by_root)

