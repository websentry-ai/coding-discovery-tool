"""
Gemini CLI skills extraction for macOS systems.

Extracts Gemini CLI skills from all projects, grouping them by project root.

Global skills:  ~/.gemini/skills/<name>/SKILL.md (+ ~/.agents/skills)
Project skills: **/.gemini/skills, **/.agents/skills
"""

import logging
from pathlib import Path
from typing import List, Dict

from ...coding_tool_base import BaseGeminiCliSkillsExtractor
from ...constants import MAX_SEARCH_DEPTH, SHARED_SKILL_DIRS, traverses_other_tool_config_dir, is_symlink_or_junction, scan_dir_entries
from ...macos_extraction_helpers import (
    extract_single_rule_file,
    get_top_level_directories,
    should_process_directory,
    should_skip_path,
    should_skip_system_path,
    is_running_as_root,
    scan_user_directories,
)
from ...gemini_cli_skills_helpers import (
    GEMINI_CLI_PARENT_DIR_NAMES,
    GEMINI_CLI_ITEM_CONFIGS,
    extract_gemini_cli_items_from_directory,
    extract_gemini_cli_user_level_items,
)
from ...claude_code_skills_helpers import (
    build_skills_project_list,
    add_skill_to_project,
    is_user_level_claude_subdir,
)
from ...path_depth import relative_depth

logger = logging.getLogger(__name__)


class MacOSGeminiCliSkillsExtractor(BaseGeminiCliSkillsExtractor):
    """Extractor for Gemini CLI skills on macOS systems."""

    def extract_all_skills(self) -> Dict:
        """
        Extract all Gemini CLI skills from all projects on macOS.

        Returns:
            Dict with:
            - user_skills: List of user-level skill dicts (global, scope: "user")
            - project_skills: List of project dicts with project_root and skills
        """
        user_skills = []
        projects_by_root = {}

        self._extract_user_level_skills(user_skills)

        root_path = Path("/")
        self._extract_project_level_skills(root_path, projects_by_root)

        return {
            "user_skills": user_skills,
            "project_skills": build_skills_project_list(projects_by_root),
        }

    def _extract_user_level_skills(self, user_skills: List[Dict]) -> None:
        """Extract user-level skills from ~/.gemini/skills/ for each user."""
        def extract_for_user(user_home: Path) -> None:
            extract_gemini_cli_user_level_items(user_home, user_skills, extract_single_rule_file, GEMINI_CLI_ITEM_CONFIGS)

        if is_running_as_root():
            scan_user_directories(extract_for_user)
        else:
            extract_for_user(Path.home())

    def _extract_project_level_skills(self, root_path: Path, projects_by_root: Dict[str, List[Dict]]) -> None:
        """Extract project-level skills recursively from all projects."""
        if root_path == Path("/"):
            try:
                top_level_dirs = get_top_level_directories(root_path)
                for dir_path in top_level_dirs:
                    if should_process_directory(dir_path, root_path):
                        self._walk_for_skills(root_path, dir_path, projects_by_root, current_depth=1)
            except (PermissionError, OSError) as e:
                logger.warning(f"Error accessing root directory: {e}")
                logger.info("Falling back to home directory search for Gemini CLI skills")
                home_path = Path.home()
                self._walk_for_skills(home_path, home_path, projects_by_root, current_depth=0)
        else:
            self._walk_for_skills(root_path, root_path, projects_by_root, current_depth=0)

    def _walk_for_skills(
        self,
        root_path: Path,
        current_dir: Path,
        projects_by_root: Dict[str, List[Dict]],
        current_depth: int = 0,
    ) -> None:
        """Recursively walk the tree collecting Gemini CLI skills from .gemini/skills/."""
        if current_depth > MAX_SEARCH_DEPTH:
            return
        if is_symlink_or_junction(current_dir):
            return

        try:
            for _entry in scan_dir_entries(current_dir):
                item = Path(_entry.path)
                try:
                    if (
                        should_skip_path(item)
                        or should_skip_system_path(item)
                        or traverses_other_tool_config_dir(item, allow=SHARED_SKILL_DIRS | set(GEMINI_CLI_PARENT_DIR_NAMES))
                    ):
                        continue

                    try:
                        depth = relative_depth(item, root_path)
                        if depth > MAX_SEARCH_DEPTH:
                            continue
                    except ValueError:
                        continue

                    if is_symlink_or_junction(item):
                        continue
                    if _entry.is_dir():
                        if item.name in GEMINI_CLI_PARENT_DIR_NAMES:
                            for config in GEMINI_CLI_ITEM_CONFIGS:
                                type_dir = item / config.dir_name
                                if type_dir.exists() and type_dir.is_dir() and not is_symlink_or_junction(type_dir):
                                    if not is_user_level_claude_subdir(type_dir):
                                        extract_gemini_cli_items_from_directory(
                                            type_dir,
                                            projects_by_root,
                                            extract_single_rule_file,
                                            add_skill_to_project,
                                            config,
                                        )
                            continue

                        self._walk_for_skills(root_path, item, projects_by_root, current_depth + 1)

                except (PermissionError, OSError):
                    continue
                except Exception as e:
                    logger.debug(f"Error processing {item}: {e}")
                    continue

        except (PermissionError, OSError):
            pass
        except Exception as e:
            logger.debug(f"Error walking {current_dir}: {e}")
