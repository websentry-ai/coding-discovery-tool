#!/usr/bin/env python3
"""
AI Tools Discovery Script
Detects Cursor and Claude Code installations and extracts rules from all projects
on macOS and Windows
"""

import argparse
import copy
import functools
import json
import logging
import os
import platform
import re
import signal
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Callable, Tuple

# Self-imposed run timeout (seconds). Discovery enforces its OWN deadline rather
# than only being force-killed by the parent onboard/setup subprocess timeout, so
# on a slow/hung scan it can release its lock + report the run failed BEFORE it is
# killed — a SIGKILL leaves a fresh-mtime lock that would otherwise block the next
# run. Kept in sync with the parent timeouts in setup/mdm/onboard.py and
# unbound-cli's discover.js (which pass --timeout and use a larger kill backstop).
# 200 minutes. Pass --timeout <=0 to disable.
DEFAULT_RUN_TIMEOUT_SECONDS = 12000
# How long the abort path may take before the process is ended from outside it.
# Comfortably over the bounded failure report it has to let finish.
ABORT_BACKSTOP_SECONDS = 60

# Ceiling on the queue drain (seconds). The queue is its own retry, so a backlog
# that cannot go now waits for the next run rather than spending this one.
DRAIN_BUDGET_SECONDS = 600
# Held back for the end-of-run sends: must fit a whole retry cycle, and never
# more than a quarter of the budget or a short scan reports nothing it found.
RUN_SEND_RESERVE_SECONDS = 300
# Kept clear for the best-effort work that follows the completed event.
RUN_TAIL_GRACE_SECONDS = 30
# The backend marks a scan failed (ScanTimeout) after 10 minutes without a
# heartbeat, and detecting tools can take longer than that, so the run re-sends
# in_progress on this cadence until it reports its outcome.
SCAN_HEARTBEAT_INTERVAL_SECONDS = 120
# What one heartbeat or skipped event may spend; neither may hold up a run.
SCAN_EVENT_SEND_SECONDS = 10
# setup reads the stdout line built from this to report discovery as skipped.
SCAN_SKIPPED_REASON = "another scan is running"

SCRIPT_VERSION = "1.2.0"

try:
    from .coding_tool_base import BaseMCPConfigExtractor
    from .coding_tool_factory import (
        DeviceIdExtractorFactory,
        ToolDetectorFactory,
        CursorRulesExtractorFactory,
        ClaudeRulesExtractorFactory,
        WindsurfRulesExtractorFactory,
        ClineRulesExtractorFactory,
        RooRulesExtractorFactory,
        AntigravityRulesExtractorFactory,
        KiloCodeRulesExtractorFactory,
        GeminiCliRulesExtractorFactory,
        CodexRulesExtractorFactory,
        OpenCodeRulesExtractorFactory,
        PiRulesExtractorFactory,
        ZedRulesExtractorFactory,
        GrokBotRulesExtractorFactory,
        MuseCodeRulesExtractorFactory,
        MuseCodeMCPConfigExtractorFactory,
        MuseCodeSkillsExtractorFactory,
        CursorMCPConfigExtractorFactory,
        ClaudeMCPConfigExtractorFactory,
        ClaudeSettingsExtractorFactory,
        ClaudeSkillsExtractorFactory,
        ClaudeCoworkSkillsExtractorFactory,
        CodexSkillsExtractorFactory,
        GeminiCliSkillsExtractorFactory,
        JunieSkillsExtractorFactory,
        KiloCodeSkillsExtractorFactory,
        OpenCodeSkillsExtractorFactory,
        RooSkillsExtractorFactory,
        ReplitSkillsExtractorFactory,
        WindsurfSkillsExtractorFactory,
        CursorSettingsExtractorFactory,
        WindsurfMCPConfigExtractorFactory,
        RooMCPConfigExtractorFactory,
        ClineMCPConfigExtractorFactory,
        AntigravityMCPConfigExtractorFactory,
        ClaudeDesktopMCPConfigExtractorFactory,
        KiloCodeMCPConfigExtractorFactory,
        GeminiCliMCPConfigExtractorFactory,
        CodexMCPConfigExtractorFactory,
        OpenCodeMCPConfigExtractorFactory,
        JetBrainsMCPConfigExtractorFactory,
        GitHubCopilotMCPConfigExtractorFactory,
        GitHubCopilotRulesExtractorFactory,
        GitHubCopilotSettingsExtractorFactory,
        CopilotXcodeSettingsExtractorFactory,
        CopilotCliMCPConfigExtractorFactory,
        CopilotCliRulesExtractorFactory,
        CopilotCliSettingsExtractorFactory,
        CopilotCliSkillsExtractorFactory,
        AugmentMCPConfigExtractorFactory,
        AugmentRulesExtractorFactory,
        AugmentSettingsExtractorFactory,
        AugmentSkillsExtractorFactory,
        JunieMCPConfigExtractorFactory,
        JunieRulesExtractorFactory,
        CursorCliSettingsExtractorFactory,
        CursorCliMCPConfigExtractorFactory,
        GrokCliMCPConfigExtractorFactory,
        GrokCliRulesExtractorFactory,
        CursorCliRulesExtractorFactory,
        CursorSkillsExtractorFactory,
        ClineSkillsExtractorFactory,
        VisualStudioMCPConfigExtractorFactory,
        VisualStudioRulesExtractorFactory,
    )
    from .console_user import resolve_system_user
    from .utils import _is_scanning_users_own_home, _windows_process_is_elevated, send_report_to_backend, send_scan_event, silence_sentry_on_this_thread, sentry_silenced, send_discovery_metrics, get_user_info, get_all_users_macos, get_all_users_windows, get_all_users_linux, load_pending_reports, save_failed_reports, report_to_sentry, set_sentry_run_context, get_claude_subscription_type, plan_skip_reason, get_cursor_subscription_type, get_auggie_subscription_type, in_container, _get_queue_file_path, tool_config_dirs_present, wsl_distros_present, vscode_editors_present, rejected_binaries, npm_prefix_state, newest_tool_config_dir_age_days, home_is_readable, windows_user_homes, windows_home_for_user, machine_global_binary_owned_by_user, vscode_bundles_probed, vscode_registry_state, cowork_probes, xcode_probes, copilot_xcode_probes, copilot_app_probes, vs_probes, windows_user_path_dirs, install_surface_listing
    from .linux_extraction_helpers import linux_home_for_user
    from .logging_helpers import configure_logger, log_rules_details, log_mcp_details, log_settings_details
    from .settings_transformers import MACHINE_SCOPES, transform_settings_to_backend_format
    from .user_tool_detector import detect_tool_for_user, find_claude_binary_for_user
    from .install_path_version import (
        is_self_updating, is_unknown_version, newest_version, runtime_version, version_from_install_path)
    from .vscode_extension_helpers import VSCODE_EDITOR_DISPLAY_NAMES, VSCODE_EDITOR_ROW_LABELS
    from .skill_folder_helpers import attach_skill_folders
    from .plugin_extraction_helpers import extract_claude_code_plugins, extract_cursor_plugins, build_plugin_install_path_lookup, extract_plugin_skills
    from .agent_host_identity import GROK_CLI_TOOL_NAME
    from .cursor_rules_helpers import collect_grok_global_rules
    from .path_containment import owned_boundary
    from .s3_uploader import compute_payload_hash
    from .shared_contents import has_repeated_texts
    from .hooks_extractor import extract_hooks, hook_files_for, hooks_from_settings, root_owned
    from .hook_policy import hook_policy_for
    from . import cache as discovery_cache
    from . import mcp_tools_cache
    from .claude_memory_helpers import collect_claude_memories, memory_scan_enabled
    from . import memory_fix, nscurl_transport
    from .mcp_extraction_helpers import (
        claude_cli_and_desktop_share_account,
        extract_claudeai_mcp_servers_with_root_support,
        get_managed_mcp_path,
    )
    from .sweep_connectors import run_sweep
except ImportError:
    # Running as script directly - add parent directory to path
    sys.path.insert(0, str(Path(__file__).parent.parent.parent))
    from scripts.coding_discovery_tools.coding_tool_base import BaseMCPConfigExtractor
    from scripts.coding_discovery_tools.coding_tool_factory import (
        DeviceIdExtractorFactory,
        ToolDetectorFactory,
        CursorRulesExtractorFactory,
        ClaudeRulesExtractorFactory,
        WindsurfRulesExtractorFactory,
        ClineRulesExtractorFactory,
        RooRulesExtractorFactory,
        AntigravityRulesExtractorFactory,
        KiloCodeRulesExtractorFactory,
        GeminiCliRulesExtractorFactory,
        CodexRulesExtractorFactory,
        OpenCodeRulesExtractorFactory,
        PiRulesExtractorFactory,
        ZedRulesExtractorFactory,
        GrokBotRulesExtractorFactory,
        MuseCodeRulesExtractorFactory,
        MuseCodeMCPConfigExtractorFactory,
        MuseCodeSkillsExtractorFactory,
        CursorMCPConfigExtractorFactory,
        ClaudeMCPConfigExtractorFactory,
        ClaudeSettingsExtractorFactory,
        ClaudeSkillsExtractorFactory,
        ClaudeCoworkSkillsExtractorFactory,
        CodexSkillsExtractorFactory,
        GeminiCliSkillsExtractorFactory,
        JunieSkillsExtractorFactory,
        KiloCodeSkillsExtractorFactory,
        OpenCodeSkillsExtractorFactory,
        RooSkillsExtractorFactory,
        ReplitSkillsExtractorFactory,
        WindsurfSkillsExtractorFactory,
        CursorSettingsExtractorFactory,
        WindsurfMCPConfigExtractorFactory,
        RooMCPConfigExtractorFactory,
        ClineMCPConfigExtractorFactory,
        AntigravityMCPConfigExtractorFactory,
        ClaudeDesktopMCPConfigExtractorFactory,
        KiloCodeMCPConfigExtractorFactory,
        GeminiCliMCPConfigExtractorFactory,
        CodexMCPConfigExtractorFactory,
        OpenCodeMCPConfigExtractorFactory,
        JetBrainsMCPConfigExtractorFactory,
        GitHubCopilotMCPConfigExtractorFactory,
        GitHubCopilotRulesExtractorFactory,
        GitHubCopilotSettingsExtractorFactory,
        CopilotXcodeSettingsExtractorFactory,
        CopilotCliMCPConfigExtractorFactory,
        CopilotCliRulesExtractorFactory,
        CopilotCliSettingsExtractorFactory,
        CopilotCliSkillsExtractorFactory,
        AugmentMCPConfigExtractorFactory,
        AugmentRulesExtractorFactory,
        AugmentSettingsExtractorFactory,
        AugmentSkillsExtractorFactory,
        JunieMCPConfigExtractorFactory,
        JunieRulesExtractorFactory,
        CursorCliSettingsExtractorFactory,
        CursorCliMCPConfigExtractorFactory,
        GrokCliMCPConfigExtractorFactory,
        GrokCliRulesExtractorFactory,
        CursorCliRulesExtractorFactory,
        CursorSkillsExtractorFactory,
        ClineSkillsExtractorFactory,
        VisualStudioMCPConfigExtractorFactory,
        VisualStudioRulesExtractorFactory,
    )
    from scripts.coding_discovery_tools.console_user import resolve_system_user
    from scripts.coding_discovery_tools.utils import _is_scanning_users_own_home, _windows_process_is_elevated, send_report_to_backend, send_scan_event, silence_sentry_on_this_thread, sentry_silenced, send_discovery_metrics, get_user_info, get_all_users_macos, get_all_users_windows, get_all_users_linux, load_pending_reports, save_failed_reports, report_to_sentry, set_sentry_run_context, get_claude_subscription_type, plan_skip_reason, get_cursor_subscription_type, get_auggie_subscription_type, in_container, _get_queue_file_path, tool_config_dirs_present, wsl_distros_present, vscode_editors_present, rejected_binaries, npm_prefix_state, newest_tool_config_dir_age_days, home_is_readable, windows_user_homes, windows_home_for_user, machine_global_binary_owned_by_user, vscode_bundles_probed, vscode_registry_state, cowork_probes, xcode_probes, copilot_xcode_probes, copilot_app_probes, vs_probes, windows_user_path_dirs, install_surface_listing
    from scripts.coding_discovery_tools.linux_extraction_helpers import linux_home_for_user
    from scripts.coding_discovery_tools.logging_helpers import configure_logger, log_rules_details, log_mcp_details, log_settings_details
    from scripts.coding_discovery_tools.settings_transformers import MACHINE_SCOPES, transform_settings_to_backend_format
    from scripts.coding_discovery_tools.user_tool_detector import detect_tool_for_user, find_claude_binary_for_user
    from scripts.coding_discovery_tools.install_path_version import (
        is_self_updating, is_unknown_version, newest_version, runtime_version, version_from_install_path)
    from scripts.coding_discovery_tools.vscode_extension_helpers import VSCODE_EDITOR_DISPLAY_NAMES, VSCODE_EDITOR_ROW_LABELS
    from scripts.coding_discovery_tools.skill_folder_helpers import attach_skill_folders
    from scripts.coding_discovery_tools.plugin_extraction_helpers import extract_claude_code_plugins, extract_cursor_plugins, build_plugin_install_path_lookup, extract_plugin_skills
    from scripts.coding_discovery_tools.agent_host_identity import GROK_CLI_TOOL_NAME
    from scripts.coding_discovery_tools.cursor_rules_helpers import collect_grok_global_rules
    from scripts.coding_discovery_tools.path_containment import owned_boundary
    from scripts.coding_discovery_tools.s3_uploader import compute_payload_hash
    from scripts.coding_discovery_tools.shared_contents import has_repeated_texts
    from scripts.coding_discovery_tools.hooks_extractor import extract_hooks, hook_files_for, hooks_from_settings, root_owned
    from scripts.coding_discovery_tools.hook_policy import hook_policy_for
    from scripts.coding_discovery_tools import cache as discovery_cache
    from scripts.coding_discovery_tools import mcp_tools_cache
    from scripts.coding_discovery_tools.claude_memory_helpers import collect_claude_memories, memory_scan_enabled
    from scripts.coding_discovery_tools import memory_fix, nscurl_transport
    from scripts.coding_discovery_tools.mcp_extraction_helpers import (
        claude_cli_and_desktop_share_account,
        extract_claudeai_mcp_servers_with_root_support,
        get_managed_mcp_path,
    )
    from scripts.coding_discovery_tools.sweep_connectors import run_sweep

logger = logging.getLogger(__name__)
payload_logger = logging.getLogger(__name__ + ".payload")
detail_logger = logging.getLogger(__name__ + ".detail")
configure_logger()

# Distinct "unset" sentinel for the per-scan Augment memo caches. ``None`` is a
# LEGITIMATE cached value (e.g. no MCP configured), so it cannot double as the
# "not yet computed" marker — otherwise the expensive whole-disk walk re-runs on
# every accessor call whenever the real result is ``None``.
_AUGMENT_CACHE_UNSET = object()

# Sentry metric keys must match [a-zA-Z_][a-zA-Z0-9_.\-]* — tool names like
# "Gemini CLI" / "Roo Code" carry spaces, so they cannot be used verbatim.
_METRIC_NAME_ILLEGAL = re.compile(r"[^a-zA-Z0-9_.\-]")


# Rebrands: one product renamed, still reading the files it always did, so the
# new name is routed to the old one every artifact path keys on. The mapping is
# total -- the two names are the same product -- which is what lets every caller
# use the result without qualification. A tool that merely BORROWS another's
# files does not belong here; it gets its own branch instead.
_ROUTING_ALIASES = {
    "devin desktop": "windsurf",
    "grok build": "cursor",
}


def _assign_detector_group(detector, tool_info) -> None:
    """Apply the registered group while preserving explicit results from multi-product detectors."""
    group_id = getattr(detector, "agent_group_id", None)
    if not isinstance(group_id, str) or not tool_info:
        return
    for result in tool_info if isinstance(tool_info, list) else [tool_info]:
        result.setdefault("agent_group_id", group_id)


def _routing_name(tool) -> str:
    """The lowercased name the artifact branches switch on."""
    name = (tool.get("name") or "").lower()
    return _ROUTING_ALIASES.get(name, name)


# The timer standing in for SIGALRM where there is no alarm, kept so it can be
# cancelled again.
_exit_backstop: List = [None]


def _backstop_seconds(seconds) -> int:
    """At least one second: zero cancels an alarm and fires a timer at once."""
    try:
        return max(1, int(seconds))
    except (TypeError, ValueError):
        return ABORT_BACKSTOP_SECONDS


def _alarm_is_blocked() -> bool:
    """Whether SIGALRM is blocked, and so cannot be delivered however it is set.

    An inherited mask survives exec, so a run can start with it already blocked.
    Unknown counts as blocked: claiming a bound that does not hold is the one
    answer that leaves a stalled run with nothing to end it.
    """
    try:
        return signal.SIGALRM in signal.pthread_sigmask(signal.SIG_BLOCK, [])
    except (AttributeError, ValueError, OSError):
        return True


def _arm_exit_backstop(seconds: int) -> bool:
    """End the process within ``seconds`` whatever the interpreter is doing.

    Cleanup waits on locks, threads and the network, so if one of those never
    returns then no Python runs again and no in-process timer can fire.

    Both mechanisms are armed because each covers the other's blind spot: an
    alarm needs no interpreter, so it survives a thread that never yields the
    GIL, while the timer still fires if an inherited SIG_IGN disposition leaves
    the alarm inert -- and Windows has no alarm at all.

    Nothing here may raise into the abort: a throw would skip the lock release
    and the failed report that follow it. The timer is recorded before either
    half is live, so a half that armed is always one the disarm can find.

    Returns whether a half is really holding the exit. The caller drops repeat
    termination requests on the strength of that, so it must not be assumed.
    """
    seconds = _backstop_seconds(seconds)
    armed = False
    backstop = threading.Timer(seconds, lambda: os._exit(1))
    backstop.daemon = True
    # This slot is module-wide while the abort's flags are per-run, so a second
    # arm in one process would otherwise leave the first timer running past
    # every disarm -- to fire os._exit(1) later, out of any run's reach.
    previous, _exit_backstop[0] = _exit_backstop[0], backstop
    if previous is not None:
        previous.cancel()
    if hasattr(signal, "alarm"):
        try:
            signal.alarm(seconds)
            # Setting it is not holding it. It has to be deliverable AND end the
            # run: an inherited SIG_IGN leaves it inert, a handler someone else
            # installed need not exit, and a blocked signal never arrives at all
            # while still reading as the default action.
            if (signal.getsignal(signal.SIGALRM) is signal.SIG_DFL
                    and not _alarm_is_blocked()):
                armed = True
        except (ValueError, OSError):
            pass
    try:
        backstop.start()
        armed = True
    except RuntimeError:
        # Out of threads -- which is itself a plausible reason the run stalled.
        # A cancel on a timer that never started is harmless.
        pass
    return armed


def _disarm_exit_backstop() -> None:
    """Drop the backstop once the run no longer needs ending from outside.

    It outlives the call that armed it, so anything that carries on instead of
    exiting -- a watchdog firing into a clean finish, or a caller that stubs the
    exit -- would otherwise be killed by it later.

    Does nothing when no bound of ours is armed. A process has one alarm, and
    main() runs in-process callers that may own it, so clearing it unconditionally
    would cancel someone else's timeout on every clean run.
    """
    timer, _exit_backstop[0] = _exit_backstop[0], None
    if timer is None:
        return
    if hasattr(signal, "alarm"):
        try:
            signal.alarm(0)
        except (ValueError, OSError):
            pass
    timer.cancel()


def _is_grok_cli(tool) -> bool:
    """True for the switched terminal agent, whatever casing was reported."""
    return (tool.get("name") or "").lower() == GROK_CLI_TOOL_NAME.lower()


def _metric_safe_name(name: str) -> str:
    """Lowercase a tool name into a valid Sentry metric-key suffix.

    "Gemini CLI" -> "gemini_cli"; "Roo Code" -> "roo_code". Leading characters that
    are not a letter/underscore are prefixed with ``_`` so the key stays valid.
    """
    key = _METRIC_NAME_ILLEGAL.sub("_", (name or "").strip().lower())
    if not key:
        return "unknown"
    return key if (key[0].isalpha() or key[0] == "_") else f"_{key}"


def _normalise_path(p: str) -> str:
    """Normalise a path string for cross-platform comparison.

    Forward-slashes separators, upper-cases a Windows drive letter, and strips a
    trailing slash. Shared by ``filter_tool_projects_by_user`` and the per-user
    Copilot CLI ownership gate so both compare paths identically (DRY).
    """
    if not p:
        return p
    n = p.replace('\\', '/')
    if len(n) >= 2 and n[1] == ':':
        n = n[0].upper() + n[1:]
    n = n.rstrip('/')
    return n


def _refresh_mcp_tools_cache(tool_name: str, user_name: str, projects: List[Dict],
                             sentry_ctx: Optional[Dict] = None) -> None:
    """Refresh the local MCP tools cache (mcp-tools-cache.json) for one
    (tool, user) from the report's projects[].mcpServers[].

    Runs on EVERY discovery run — including when the payload-hash dedup skips
    the upload — because the cache is a hot-path artifact for the PreToolUse
    hook, independent of upload dedup. Never raises: a cache failure must not
    break the run (log + Sentry warning, continue).
    """
    try:
        server_entries, errored_cache_keys = mcp_tools_cache.collect_server_entries(projects)
        provider_server_observations = (
            mcp_tools_cache.collect_provider_server_observations(projects)
        )
        mcp_tools_cache.update_user_entries(
            tool_name,
            user_name,
            server_entries,
            errored_cache_keys,
            provider_server_observations or None,
        )
    except Exception as e:
        logger.warning(f"  Could not update MCP tools cache for {tool_name}/{user_name}: {e}")
        report_to_sentry(
            e,
            {**(sentry_ctx or {}), "phase": "mcp_tools_cache", "tool_name": tool_name, "user": user_name},
            level="warning",
        )


def _install_key(user, tool):
    """Manifest identity: per-user AND per-install-path. Used at every populate/gate/discard site so the key can't drift."""
    return (user, tool.get('name', 'Unknown'), tool.get('install_path'))


def _home_for_user(user: str):
    """The home directory the scan should read for ``user`` on this platform."""
    if platform.system() == "Darwin":
        return Path(f"/Users/{user}")
    if platform.system() == "Windows":
        return windows_home_for_user(user)
    if platform.system() == "Linux":
        return linux_home_for_user(user)
    return Path.home()


@functools.lru_cache(maxsize=1)
def _scan_user_homes() -> List[Path]:
    """Every enumerated user's home, as main() scans them; the current user when none are found. Once per run."""
    if platform.system() == "Darwin":
        users = get_all_users_macos()
    elif platform.system() == "Windows":
        users = get_all_users_windows()
    elif platform.system() == "Linux":
        users = get_all_users_linux()
    else:
        users = []
    return [_home_for_user(user) for user in users or [get_user_info()]]  # same fallback as main()


def _install_in_another_users_home(tool: Dict, user_home, other_homes) -> bool:
    """Whether this install sits inside a DIFFERENT enumerated user's home."""
    # install_path only: ``tool`` is globally deduped by name+install_path, so its
    # ``_config_path`` is whichever user was enumerated first and would disown the rest.
    path = _normalise_path(tool.get("install_path") or "")
    if not path:
        return False
    mine = _normalise_path(str(user_home))
    if mine and (path == mine or path.startswith(mine + "/")):
        return False
    for other in other_homes:
        theirs = _normalise_path(str(other))
        if theirs and theirs != mine and (path == theirs or path.startswith(theirs + "/")):
            return True
    return False


def _is_managed_mcp_project(project: Dict) -> bool:
    """Whether a project is Claude Code's organization MCP file, which belongs to every user."""
    managed = get_managed_mcp_path()
    if not managed or not isinstance(project, dict):
        return False
    fold_case = str.lower if os.name == "nt" else str
    return fold_case(_normalise_path(str(project.get("path") or ""))) == fold_case(_normalise_path(str(managed)))


def _under_home(path: str, home: Path) -> bool:
    """Whether ``path`` is ``home`` or inside it."""
    fold_case = str.lower if os.name == "nt" else str
    path_norm, home_norm = (fold_case(_normalise_path(str(value or ""))) for value in (path, home))
    return bool(path_norm and home_norm) and (path_norm == home_norm or path_norm.startswith(home_norm + "/"))


def _permissions_from_own_settings(tool_name: Optional[str], own_settings: List[Dict]) -> Optional[Dict]:
    """The permissions record built from one user's settings plus machine-managed ones; None when there are none."""
    if not own_settings:
        return None
    try:
        if _routing_name({"name": tool_name}) in ("cursor", "cursor cli"):
            return own_settings[0]  # already backend-ready, highest precedence first
        return transform_settings_to_backend_format(own_settings)
    except Exception as e:
        logger.warning(f"Could not build per-user permissions for {tool_name}: {e}", exc_info=True)
        return None


def _with_own_permissions(tool: Dict, user_home: Path) -> Dict:
    """``tool`` without its settings list, permissions rebuilt when some settings are neither this user's nor managed."""
    all_settings = tool.get('_all_settings')
    scoped = {key: value for key, value in tool.items() if key != '_all_settings'}
    if not isinstance(all_settings, list):
        return scoped
    own_settings = [s for s in all_settings
                    if isinstance(s, dict) and ((s.get('scope') or s.get('settings_source')) in MACHINE_SCOPES
                                                or _under_home(s.get('settings_path', ''), user_home))]
    if len(own_settings) < len(all_settings):
        own_permissions = _permissions_from_own_settings(tool.get('name'), own_settings)
        if own_permissions:
            scoped['permissions'] = own_permissions
        else:
            scoped.pop('permissions', None)
    return scoped


# Mirrors the machine-global candidate lists in user_tool_detector.
_MACHINE_GLOBAL_BIN_DIRS = frozenset({
    Path("/opt/homebrew/bin"), Path("/usr/local/bin"), Path("/usr/bin"),
})


def _machine_global_install_disowned(tool: Dict, user_home) -> bool:
    """Whether a machine-global binary belongs to someone other than ``user_home``."""
    path = tool.get("install_path") or ""
    if not path:
        return False
    try:
        candidate = Path(path)
        if candidate.parent not in _MACHINE_GLOBAL_BIN_DIRS:
            return False
        return not machine_global_binary_owned_by_user(candidate, Path(user_home))
    except (OSError, ValueError, RuntimeError) as e:
        # Fail open, but say so: a failed check must not look like confirmed ownership.
        logger.debug(f"Ownership check failed for {path} against {user_home}: {e}", exc_info=True)
        return False


# Unbound's onboarding installs its hook script here, root-owned, in every onboarded user's home.
_UNBOUND_INSTALL_PATH = re.compile(r"[\\/]\.(claude|cursor|codex|copilot|augment)[\\/]hooks[\\/]unbound\.(py|sh)(?=['\"\s]|$)")


def _is_policy_hook(hook: Dict, user_home) -> bool:
    """Org policy, not the user's own data: a managed hook, or Unbound's root-owned install script (still reported).
    A user-written file at that path is the user's own and counts as owned data."""
    if hook.get("scope") == "managed":
        return True
    command = hook.get("command") or ""
    if hook.get("scope") != "user" or user_home is None or any(op in command for op in (";", "&", "|", "`", "$(", "\n")):
        return False  # a repo hook, or anything chained after Unbound's script, is the user's own
    # Only `[interpreter] script`: no env prefix, an interpreter from PATH or a system bin dir.
    program = re.fullmatch(r"""\s*(?:(?:/usr/bin/|/bin/|/usr/local/bin/|/opt/homebrew/bin/)?(?:python3?|bash|sh|zsh)\s+)?"""
                           r"""['"]?([^\s'"]+)['"]?\s*""", command)
    if not program:
        return False
    # The file that runs (the read script, else the program word) must be the install path itself, root-owned.
    target = hook.get("script_path") or re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/)", lambda _: str(user_home), program.group(1))
    match = re.search(_UNBOUND_INSTALL_PATH.pattern + "$", target)
    if not match:
        return False
    expected = Path(str(user_home)) / f".{match.group(1)}" / "hooks" / f"unbound.{match.group(2)}"
    return Path(os.path.normpath(target)) == expected and root_owned(expected)


def _has_owned_projects(tool_filtered: Dict, user_home=None) -> bool:
    """Whether the user has projects of their own; a row holding only organization policy (managed hooks, rules or
    MCP, or Unbound's hook) is not theirs."""
    for project in tool_filtered.get("projects") or []:
        if not isinstance(project, dict):
            return True
        if _is_managed_mcp_project(project):
            continue
        hooks = project.get("hooks") or []
        rules = project.get("rules") or []
        own_rules = [rule for rule in rules if not (isinstance(rule, dict) and rule.get("scope") == "managed")]
        other = own_rules or any(value for key, value in project.items() if key not in ("path", "hooks", "rules"))
        has_policy = bool(hooks) or len(own_rules) < len(rules)
        if other or not has_policy or not all(_is_policy_hook(hook, user_home) for hook in hooks):
            return True
    return False


def _copilot_cli_owned_by_user(tool_filtered: Dict, user_home) -> bool:
    """Whether a filtered Copilot CLI tool should be emitted for ``user_home``.

    The per-user scan loop re-runs for every user, so emit only when the user owns
    the detected config dir or the per-user filter produced data for them;
    otherwise a non-owner gets a phantom install row. CLI-scoped: IDE tools
    legitimately share a machine-wide install. Keys on ``_config_path`` (the
    ``~/.copilot`` dir), not ``install_path`` — install_path is now the binary,
    which for a machine-global install lives outside any home. Older payloads
    without ``_config_path`` fall back to ``install_path``.
    """
    own_path = tool_filtered.get("_config_path") or tool_filtered.get("install_path", "")
    own_norm = _normalise_path(own_path)
    user_norm = _normalise_path(str(user_home))
    owns_install = bool(own_norm) and (
        own_norm == user_norm or own_norm.startswith(user_norm + "/")
    )
    has_data = _has_owned_projects(tool_filtered, user_home) or "permissions" in tool_filtered
    return owns_install or has_data


def _augment_owned_by_user(tool_filtered: Dict, user_home) -> bool:
    """Whether a filtered Augment surface should be emitted for ``user_home``.

    Augment surfaces share one per-user ``~/.augment`` config dir (carried as
    ``_config_path``). Under a root all-users scan the per-user loop re-runs for
    every user, so a non-owner with no per-user data would otherwise get a
    phantom surface row. Ownership is "owns the ``_config_path`` dir OR has
    user-owned data".

    Unlike the Copilot CLI gate, MANAGED-scope permissions do NOT count as
    user-owned data: managed (org-wide ``/etc/augment``) policy is attached to
    the canonical row and survives ``filter_tool_projects_by_user`` for EVERY
    user, so treating its mere presence as data would manufacture a phantom row
    for a non-owner. User-owned data is: per-user ``projects`` OR a permissions
    block whose scope is a non-managed (user/local) scope.
    """
    own_path = tool_filtered.get("_config_path") or tool_filtered.get("install_path", "")
    own_norm = _normalise_path(own_path)
    user_norm = _normalise_path(str(user_home))
    owns_install = bool(own_norm) and (
        own_norm == user_norm or own_norm.startswith(user_norm + "/")
    )

    if _has_owned_projects(tool_filtered, user_home):
        return True

    # A permissions block survives filtering for this user iff it is managed
    # (kept for everyone) or its settings_path is under this user's home (kept
    # only for the owner). Managed alone must NOT count; a surviving non-managed
    # block means this user owns user-scope permissions here.
    perms = tool_filtered.get("permissions")
    if perms is not None and perms.get("settings_source") != "managed":
        return True

    return owns_install


def _has_user_owned_data(tool_name: str, tool_filtered: Dict, user_home) -> bool:
    """Data this user owns. Per-tool: Augment excludes managed-scope permissions, Copilot CLI does not."""
    if tool_name == "GitHub Copilot CLI":
        return _copilot_cli_owned_by_user(tool_filtered, user_home)
    if tool_name == "Auggie CLI" or tool_name.lower().startswith("augment ("):
        return _augment_owned_by_user(tool_filtered, user_home)
    if _has_owned_projects(tool_filtered, user_home):
        return True
    perms = tool_filtered.get("permissions")
    if perms is None:
        return False
    # A merged record is labelled managed once company settings exist; the user's own file still counts.
    return perms.get("settings_source") != "managed" or any(
        _under_home(path, user_home) for path in perms.get("contributing_paths") or [])


def _decode_project_path(path):
    """VS Code / Copilot-family tools store a project folder with spaces as a
    percent-encoded path (e.g. "FHA%20Asset%20Optimizer"); decode the space escape
    so analytics shows the real name. Only %20 is touched, so a path that
    legitimately contains a literal "%" (or an encoded slash) is left intact."""
    if isinstance(path, str) and "%20" in path:
        return path.replace("%20", " ")
    return path


_PATH_KEYS = ("path", "project_path")


def _normalize_encoded_paths(obj):
    """Decode the %20 space-escape in every reported path anywhere in a tool's
    discovery result, in place. Project paths reach analytics from several fields
    besides the top-level project entry — the per-rule / per-skill / per-MCP
    ``project_path`` and nested ``path`` keys — so we walk the whole structure and
    normalise each, ensuring no percent-encoded folder name escapes from any source.
    Only %20 is touched (see _decode_project_path)."""
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in _PATH_KEYS and isinstance(value, str):
                obj[key] = _decode_project_path(value)
            else:
                _normalize_encoded_paths(value)
    elif isinstance(obj, list):
        for item in obj:
            _normalize_encoded_paths(item)


def _keep_user_version(kept: Dict, detected: Dict, user_home: Path) -> None:
    """One row per shared install, but a self-updating CLI runs a version per user:
    record every user's, and the install's own from whichever user could read it."""
    if is_unknown_version(kept.get("_install_version")):
        kept["_install_version"] = detected.get("_install_version")
    kept.setdefault("_version_by_home", {})[str(user_home)] = detected.get("version")


def _with_user_version(tool: Dict, report: Dict, user_home: Path) -> Dict:
    """This user's version, never below the install's (read by any user), and never
    another user's runtime."""
    by_home = tool.get("_version_by_home", {})
    if str(user_home) not in by_home:
        return report
    version, install = by_home[str(user_home)], tool.get("_install_version")
    if not is_unknown_version(install):
        version = install if is_unknown_version(version) else newest_version(version, install)
    return {**report, "version": version}


def _tool_for_user(detector: "AIToolsDetector", tool: Dict, tool_with_projects: Dict, user_name: str,
                   user_home: Path, scanned_manifest: set) -> Optional[Dict]:
    """This user's report view of a processed tool; None (and out of the manifest) when they get no row."""
    # all_tools is deduped globally; skip users who didn't detect this tool (avoids phantom installs).
    if _install_key(user_name, tool) not in scanned_manifest:
        return None

    tool_name = tool.get('name', 'Unknown')
    tool_filtered = detector.filter_tool_projects_by_user(_with_own_permissions(tool_with_projects, user_home),
                                                          user_home)
    tool_filtered = _with_user_version(tool, tool_filtered, user_home)

    # Owned by someone else, unless this user has their own data
    # for it: Copilot's install_path is the shared binary.
    if _machine_global_install_disowned(tool, user_home) \
            and not _has_user_owned_data(tool_name, tool_filtered, user_home):
        logger.info(
            f"  Skipping {tool_name} for {user_name}: "
            f"{tool.get('install_path')!r} is owned by another user "
            f"and this user has no data for it"
        )
        scanned_manifest.discard(_install_key(user_name, tool))
        return None

    # Ownership gate (Copilot CLI only): suppress a phantom install
    # row for a user who neither owns the detected ~/.copilot config
    # dir nor has per-user data. filter_tool_projects_by_user scopes
    # projects/permissions but never rewrites the paths, so the gate
    # is needed.
    if tool_name == "GitHub Copilot CLI" and not _copilot_cli_owned_by_user(tool_filtered, user_home):
        logger.info(
            f"  Skipping Copilot CLI for {user_name}: config dir "
            f"{tool_filtered.get('_config_path') or tool_filtered.get('install_path')!r} "
            f"not owned by this user and no per-user data"
        )
        # Detected globally but not owned by this user -> drop the presence entry.
        scanned_manifest.discard(_install_key(user_name, tool))
        return None

    # Ownership gate (Augment surfaces): same ~/.augment-keyed
    # logic so a non-owner under a root scan doesn't get a
    # phantom surface row.
    if (tool_name == "Auggie CLI" or tool_name.lower().startswith("augment (")) \
            and not _augment_owned_by_user(tool_filtered, user_home):
        logger.info(
            f"  Skipping {tool_name} for {user_name}: config dir "
            f"{tool_filtered.get('_config_path') or tool_filtered.get('install_path')!r} "
            f"not owned by this user and no per-user data"
        )
        # Detected globally but not owned by this user -> drop the presence entry.
        scanned_manifest.discard(_install_key(user_name, tool))
        return None

    return tool_filtered


def _fill_version_from_install_path(tool_info, user_home: Path) -> None:
    """Fill an unknown version from the install's files on disk; a self-updating CLI reports what this user runs.
    Never raises: a missing version must not cost the tool its detection."""
    for info in tool_info if isinstance(tool_info, list) else [tool_info]:
        try:
            if isinstance(info, dict) and info.get("install_path"):
                path = info["install_path"]
                install = version_from_install_path(path, user_home)
                updating = is_self_updating(path, user_home)
                if install:
                    info["_install_version"] = install
                elif not updating and not is_unknown_version(info.get("version")):
                    info["_install_version"] = info["version"]
                if updating:
                    # Only a probe the home's own user ran counts; root or another user probed someone else's binary.
                    probe = info.get("version") if _is_scanning_users_own_home(user_home) else None
                    on_disk = runtime_version(path, user_home) or install
                    info["version"] = newest_version(on_disk, probe) or "Unknown"
                elif is_unknown_version(info.get("version")) and install:
                    info["version"] = install
        except Exception as e:
            logger.debug(f"Version fallback failed for {info}: {e}")


class AIToolsDetector:
    """
    Detector for AI coding tools on macOS and Windows.
    
    Uses factory pattern to create OS-specific detectors and extractors, making it easy
    to extend support for new tools or operating systems.
    """

    def __init__(self, os_name: Optional[str] = None):
        """
        Initialize the detector.
        
        Args:
            os_name: Operating system name (defaults to current OS)
        """
        self.system = os_name or platform.system()

        # Per-flow skills counters, keyed by metric-safe tool name. Accumulated by
        # _record_skills_metric during processing and forwarded once at end of run
        # in the discovery-metrics payload (see main()).
        self.skills_metrics: Dict[str, Dict[str, object]] = {}

        try:
            # Initialize shared extractors
            self._device_id_extractor = DeviceIdExtractorFactory.create(self.system)
            self._tool_detectors = ToolDetectorFactory.create_all_tool_detectors(self.system)
            
            # Initialize Cursor extractors
            self._cursor_rules_extractor = CursorRulesExtractorFactory.create(self.system)
            self._cursor_mcp_extractor = CursorMCPConfigExtractorFactory.create(self.system)
            self._cursor_settings_extractor = CursorSettingsExtractorFactory.create(self.system)
            self._cursor_skills_extractor = CursorSkillsExtractorFactory.create(self.system)

            # Initialize Claude Code extractors
            self._claude_rules_extractor = ClaudeRulesExtractorFactory.create(self.system)
            self._claude_mcp_extractor = ClaudeMCPConfigExtractorFactory.create(self.system)
            self._claude_settings_extractor = ClaudeSettingsExtractorFactory.create(self.system)
            self._claude_skills_extractor = ClaudeSkillsExtractorFactory.create(self.system)

            # Initialize Claude Cowork extractor (skills only; its claude.ai connectors come from the account)
            self._cowork_skills_extractor = ClaudeCoworkSkillsExtractorFactory.create(self.system)
            
            # Initialize Windsurf extractors
            self._windsurf_rules_extractor = WindsurfRulesExtractorFactory.create(self.system)
            self._windsurf_mcp_extractor = WindsurfMCPConfigExtractorFactory.create(self.system)
            
            self._roo_rules_extractor = RooRulesExtractorFactory.create(self.system)
            self._roo_mcp_extractor = RooMCPConfigExtractorFactory.create(self.system)
            
            # Initialize Cline extractors (macOS and Windows)
            self._cline_rules_extractor = ClineRulesExtractorFactory.create(self.system)
            self._cline_mcp_extractor = ClineMCPConfigExtractorFactory.create(self.system)
            self._cline_skills_extractor = ClineSkillsExtractorFactory.create(self.system)
            
            # Initialize Antigravity extractors (macOS and Windows)
            self._antigravity_rules_extractor = AntigravityRulesExtractorFactory.create(self.system)
            self._antigravity_mcp_extractor = AntigravityMCPConfigExtractorFactory.create(self.system)

            # Claude Desktop: MCP config only — no rules or skills of its own
            self._claude_desktop_mcp_extractor = ClaudeDesktopMCPConfigExtractorFactory.create(self.system)
            
            # Initialize Kilo Code extractors (macOS only, returns None for unsupported OS)
            self._kilocode_rules_extractor = KiloCodeRulesExtractorFactory.create(self.system)
            self._kilocode_mcp_extractor = KiloCodeMCPConfigExtractorFactory.create(self.system)
            
            # Initialize Gemini CLI extractors (macOS only, returns None for unsupported OS)
            self._gemini_cli_rules_extractor = GeminiCliRulesExtractorFactory.create(self.system)
            self._gemini_cli_mcp_extractor = GeminiCliMCPConfigExtractorFactory.create(self.system)
            
            # Initialize Codex extractors (macOS only, returns None for unsupported OS)
            self._codex_rules_extractor = CodexRulesExtractorFactory.create(self.system)
            self._codex_mcp_extractor = CodexMCPConfigExtractorFactory.create(self.system)
            self._codex_skills_extractor = CodexSkillsExtractorFactory.create(self.system)
            # Agent Skills (SKILL.md) extractors for the remaining SKILL.md-adopting tools
            self._gemini_cli_skills_extractor = GeminiCliSkillsExtractorFactory.create(self.system)
            self._junie_skills_extractor = JunieSkillsExtractorFactory.create(self.system)
            self._kilocode_skills_extractor = KiloCodeSkillsExtractorFactory.create(self.system)
            self._opencode_skills_extractor = OpenCodeSkillsExtractorFactory.create(self.system)
            self._roo_skills_extractor = RooSkillsExtractorFactory.create(self.system)
            self._replit_skills_extractor = ReplitSkillsExtractorFactory.create(self.system)
            self._windsurf_skills_extractor = WindsurfSkillsExtractorFactory.create(self.system)
            
            # Initialize OpenCode extractors (macOS only, returns None for unsupported OS)
            self._opencode_rules_extractor = OpenCodeRulesExtractorFactory.create(self.system)
            self._opencode_mcp_extractor = OpenCodeMCPConfigExtractorFactory.create(self.system)

            # Initialize pi coding agent extractor (macOS + Linux; None elsewhere)
            self._pi_rules_extractor = PiRulesExtractorFactory.create(self.system)

            # Initialize Zed extractor (macOS + Linux; None elsewhere)
            self._zed_rules_extractor = ZedRulesExtractorFactory.create(self.system)

            # Initialize Grok Bot extractor (macOS; None elsewhere)
            self._grok_bot_rules_extractor = GrokBotRulesExtractorFactory.create(self.system)

            # Initialize Muse Code extractors (macOS; None elsewhere)
            self._muse_code_rules_extractor = MuseCodeRulesExtractorFactory.create(self.system)
            self._muse_code_mcp_extractor = MuseCodeMCPConfigExtractorFactory.create(self.system)
            self._muse_code_skills_extractor = MuseCodeSkillsExtractorFactory.create(self.system)

            # Initialize JetBrains extractors (macOS only, returns None for unsupported OS)
            self._jetbrains_mcp_extractor = JetBrainsMCPConfigExtractorFactory.create(self.system)

            self._github_copilot_mcp_extractor = GitHubCopilotMCPConfigExtractorFactory.create(self.system)
            self._github_copilot_rules_extractor = GitHubCopilotRulesExtractorFactory.create(self.system)
            self._github_copilot_settings_extractor = GitHubCopilotSettingsExtractorFactory.create(self.system)
            # Copilot for Xcode auto-approval permissions (macOS only; None elsewhere)
            self._copilot_xcode_settings_extractor = CopilotXcodeSettingsExtractorFactory.create(self.system)

            # GitHub Copilot CLI MCP + rules + settings + skills extractors (macOS/Windows; None elsewhere)
            self._copilot_cli_mcp_extractor = CopilotCliMCPConfigExtractorFactory.create(self.system)
            self._copilot_cli_rules_extractor = CopilotCliRulesExtractorFactory.create(self.system)
            self._copilot_cli_settings_extractor = CopilotCliSettingsExtractorFactory.create(self.system)
            self._copilot_cli_skills_extractor = CopilotCliSkillsExtractorFactory.create(self.system)

            # Shared Copilot skills (~/.copilot/skills etc.) are tool-identity-
            # independent: both the CLI branch and the VS Code IDE branch attach
            # them. Memoize so the (potentially whole-disk) walk runs at most once
            # per scan, no matter how many Copilot rows are processed.
            self._copilot_cli_skills_cache: Optional[Dict] = None
            # Canonical VS Code Copilot row that should carry the shared skills,
            # computed once per scan from the full detected-tools list (prefer the
            # Chat row). None until set by the detection loop.
            self._canonical_vscode_copilot: Optional[str] = None

            # Augment Code MCP + rules + settings + skills extractors (all OSes).
            self._augment_mcp_extractor = AugmentMCPConfigExtractorFactory.create(self.system)
            self._augment_rules_extractor = AugmentRulesExtractorFactory.create(self.system)
            self._augment_settings_extractor = AugmentSettingsExtractorFactory.create(self.system)
            self._augment_skills_extractor = AugmentSkillsExtractorFactory.create(self.system)

            # Augment ships three surfaces sharing one ~/.augment config. The shared
            # config (MCP/rules/skills/permissions) is the same whichever surface
            # asks for it, so memoize each whole-disk walk to run at most once per
            # scan, and attach it to a single canonical surface (the canonical
            # picker below) so it is not duplicated across surface rows.
            # Use the UNSET sentinel (not None) so a legitimate cached ``None``
            # (e.g. no MCP configured) still short-circuits the accessor instead
            # of re-running the expensive walk on every call (D4 memoization).
            self._augment_rules_cache = _AUGMENT_CACHE_UNSET
            self._augment_skills_cache = _AUGMENT_CACHE_UNSET
            self._augment_mcp_cache = _AUGMENT_CACHE_UNSET
            self._augment_settings_cache = _AUGMENT_CACHE_UNSET
            # Per-user canonical Augment surface: maps each user's ``_config_path``
            # (their ~/.augment) -> the chosen surface name (lowercased) that
            # carries the shared config for THAT user. Computed once per scan.
            # Keyed per-config so a root multi-user scan picks a canonical surface
            # for EACH user independently (user A's CLI doesn't steal canonical
            # status from user B who only has VS Code).
            self._canonical_augment_surface_by_config: Dict[str, str] = {}
            self._canonical_junie_surface_by_config: Dict[str, str] = {}

            # Visual Studio extractors (Windows only; None elsewhere)
            self._visual_studio_mcp_extractor = VisualStudioMCPConfigExtractorFactory.create(self.system)
            self._visual_studio_rules_extractor = VisualStudioRulesExtractorFactory.create(self.system)

            self._junie_mcp_extractor = JunieMCPConfigExtractorFactory.create(self.system)
            self._junie_rules_extractor = JunieRulesExtractorFactory.create(self.system)

            # Initialize Cursor CLI extractors
            self._cursor_cli_rules_extractor = CursorCliRulesExtractorFactory.create(self.system)
            self._cursor_cli_settings_extractor = CursorCliSettingsExtractorFactory.create(self.system)
            self._cursor_cli_mcp_extractor = CursorCliMCPConfigExtractorFactory.create(self.system)

            # The Grok CLI's own config, which the Cursor CLI extractors above do
            # not cover. Both run for it: it reads both roots at once.
            self._grok_cli_mcp_extractor = GrokCliMCPConfigExtractorFactory.create(self.system)
            self._grok_cli_rules_extractor = GrokCliRulesExtractorFactory.create(self.system)
        except ValueError as e:
            logger.error(f"Failed to initialize detectors: {e}")
            raise

    def get_device_id(self) -> str:
        """
        Extract unique device identifier (serial number).
        
        Returns:
            Device serial number
        """
        return self._device_id_extractor.extract_device_id()

    def detect_all_tools(self, user_home: Optional[Path] = None, failures: Optional[set] = None) -> List[Dict]:
        """
        Detect all supported AI tools.
        
        Args:
            user_home: Optional user home directory path. If provided, detects tools
                      for that specific user by checking their paths directly.
                      If None, uses current user's context.
        
        Returns:
            List of detected tools with their info
        """
        tools = []

        for detector in self._tool_detectors:
            try:
                # If user_home is provided, check user-specific paths first
                if user_home:
                    tool_info = detect_tool_for_user(detector, user_home)
                else:
                    tool_info = detector.detect()
                
                if tool_info:
                    _fill_version_from_install_path(tool_info, user_home or Path.home())
                    _assign_detector_group(detector, tool_info)
                    tools.extend(tool_info if isinstance(tool_info, list) else [tool_info])
            except Exception as e:
                # exc_info keeps the traceback on the machine even when no alert is sent.
                logger.warning(
                    f"Error detecting {detector.tool_name} for {user_home or 'current user'}: {e}",
                    exc_info=True,
                )
                # A home the scan cannot read is the norm on a multi-user box, not a
                # defect to triage. Still a failure below, so the tool is never pruned.
                if not isinstance(e, PermissionError):
                    report_to_sentry(e, {"phase": "detect", "tool_name": detector.tool_name}, level="warning")
                # Detection errored: record the tool so the caller can keep it (presence unknown != uninstalled).
                if failures is not None:
                    failures.add(detector.tool_name)

        return tools


    def detect_tool(self, tool_name: str) -> Optional[Dict]:
        """
        Detect a specific tool by name.
        
        Args:
            tool_name: Name of the tool to detect (e.g., "Cursor", "Claude Code")
            
        Returns:
            Tool info dict or None if not found
        """
        for detector in self._tool_detectors:
            if detector.tool_name.lower() == tool_name.lower():
                tool_info = detector.detect()
                _assign_detector_group(detector, tool_info)
                return tool_info
        
        logger.warning(f"No detector found for tool: {tool_name}")
        return None

    def extract_all_cursor_rules(self) -> List[Dict]:
        """
        Extract all Cursor rules from all projects.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            return self._cursor_rules_extractor.extract_all_cursor_rules()
        except Exception as e:
            logger.error(f"Error extracting Cursor rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Cursor rules"}, level="warning")
            return []

    def extract_all_claude_rules(self) -> Optional[Dict]:
        """
        Extract all Claude Code rules from all projects.

        Returns:
            Dict with:
            - user_rules: List of user-level rule dicts (global, scope: "user")
            - project_rules: List of project dicts with project_root and rules
            Returns None if extractor not available or on error.
        """
        try:
            if self._claude_rules_extractor:
                return self._claude_rules_extractor.extract_all_claude_rules()
            return None
        except Exception as e:
            logger.error(f"Error extracting Claude rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Claude rules"}, level="warning")
            return None

    def extract_all_claude_skills(self, plugin_lookup: Optional[Dict] = None) -> Optional[Dict]:
        """
        Extract all Claude Code skills from all projects.

        Args:
            plugin_lookup: Optional dict mapping plugin install paths to provenance
                metadata. When provided, skills under a plugin path are tagged with
                source="plugin" and provenance fields.

        Returns:
            Dict with:
            - user_skills: List of user-level skill dicts (global, scope: "user")
            - project_skills: List of project dicts with project_root and skills
            Returns None if extractor not available or on error.
        """
        try:
            if self._claude_skills_extractor:
                return self._claude_skills_extractor.extract_all_skills(plugin_lookup=plugin_lookup)
            return None
        except Exception as e:
            logger.error(f"Error extracting Claude skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Claude skills"}, level="warning")
            return None

    def extract_all_cowork_skills(self) -> Optional[Dict]:
        """
        Extract all Claude Cowork skills from Claude Desktop's sessions tree.

        Returns:
            Dict with:
            - user_skills: List of user-level skill dicts (scope: "user")
            - project_skills: Always empty — Cowork has no project concept.
            Returns None if extractor not available or on error.
        """
        try:
            if self._cowork_skills_extractor:
                return self._cowork_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Cowork skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Cowork skills"}, level="warning")
            return None

    def extract_all_cursor_skills(self, plugin_lookup: Optional[Dict] = None) -> Optional[Dict]:
        """
        Extract all Cursor skills from all projects.

        Args:
            plugin_lookup: Optional dict mapping plugin install paths to provenance
                metadata. When provided, skills under a plugin path are tagged with
                source="plugin" and provenance fields.

        Returns:
            Dict with:
            - user_skills: List of user-level skill dicts (global, scope: "user")
            - project_skills: List of project dicts with project_root and skills
            Returns None if extractor not available or on error.
        """
        try:
            if self._cursor_skills_extractor:
                return self._cursor_skills_extractor.extract_all_skills(plugin_lookup=plugin_lookup)
            return None
        except Exception as e:
            logger.error(f"Error extracting Cursor skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Cursor skills"}, level="warning")
            return None

    def extract_all_cline_skills(self) -> Optional[Dict]:
        """
        Extract all Cline skills from all projects.

        Returns:
            Dict with:
            - user_skills: List of user-level skill dicts (global, scope: "user")
            - project_skills: List of project dicts with project_root and skills
            Returns None if extractor not available or on error.
        """
        try:
            if self._cline_skills_extractor:
                return self._cline_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Cline skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Cline skills"}, level="warning")
            return None

    def extract_all_codex_skills(self) -> Optional[Dict]:
        """Extract all OpenAI Codex skills (~/.agents/skills, project .agents/skills)."""
        try:
            if self._codex_skills_extractor:
                return self._codex_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Codex skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Codex skills"}, level="warning")
            return None

    def extract_all_gemini_cli_skills(self) -> Optional[Dict]:
        """Extract all Gemini CLI skills (~/.gemini/skills + .agents compat)."""
        try:
            if self._gemini_cli_skills_extractor:
                return self._gemini_cli_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Gemini CLI skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Gemini CLI skills"}, level="warning")
            return None

    def extract_all_junie_skills(self) -> Optional[Dict]:
        """Extract all Junie skills (~/.junie/skills, project .junie/skills)."""
        try:
            if self._junie_skills_extractor:
                return self._junie_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Junie skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Junie skills"}, level="warning")
            return None

    def extract_all_kilocode_skills(self) -> Optional[Dict]:
        """Extract all Kilo Code skills (~/.kilo/skills + .agents/.claude compat)."""
        try:
            if self._kilocode_skills_extractor:
                return self._kilocode_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Kilo Code skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Kilo Code skills"}, level="warning")
            return None

    def extract_all_opencode_skills(self) -> Optional[Dict]:
        """Extract all OpenCode skills (~/.config/opencode/skills + .claude/.agents compat)."""
        try:
            if self._opencode_skills_extractor:
                return self._opencode_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting OpenCode skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "OpenCode skills"}, level="warning")
            return None

    def extract_all_roo_skills(self) -> Optional[Dict]:
        """Extract all Roo Code skills (~/.roo/skills + skills-{mode} + .agents compat)."""
        try:
            if self._roo_skills_extractor:
                return self._roo_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Roo Code skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Roo Code skills"}, level="warning")
            return None

    def extract_all_replit_skills(self) -> Optional[Dict]:
        """Extract all Replit skills (project-scope .agents/skills only)."""
        try:
            if self._replit_skills_extractor:
                return self._replit_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Replit skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Replit skills"}, level="warning")
            return None

    def extract_all_windsurf_skills(self) -> Optional[Dict]:
        """Extract all Windsurf skills (~/.codeium/windsurf/skills + project compat dirs)."""
        try:
            if self._windsurf_skills_extractor:
                return self._windsurf_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Windsurf skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Windsurf skills"}, level="warning")
            return None

    def extract_all_windsurf_rules(self) -> List[Dict]:
        """
        Extract all Windsurf rules from all projects.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            return self._windsurf_rules_extractor.extract_all_windsurf_rules()
        except Exception as e:
            logger.error(f"Error extracting Windsurf rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Windsurf rules"}, level="warning")
            return []

    def extract_all_roo_rules(self) -> List[Dict]:
        """
        Extract all Roo Code rules from all projects.
        """
        try:
            if self._roo_rules_extractor:
                return self._roo_rules_extractor.extract_all_roo_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Roo Code rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Roo Code rules"}, level="warning")
            return []

    def extract_all_antigravity_rules(self) -> List[Dict]:
        """
        Extract all Antigravity rules from all projects.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._antigravity_rules_extractor:
                return self._antigravity_rules_extractor.extract_all_antigravity_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Antigravity rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Antigravity rules"}, level="warning")
            return []

    def extract_all_kilocode_rules(self) -> List[Dict]:
        """
        Extract all Kilo Code rules from all projects.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._kilocode_rules_extractor:
                return self._kilocode_rules_extractor.extract_all_kilocode_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Kilo Code rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Kilo Code rules"}, level="warning")
            return []

    def extract_all_gemini_cli_rules(self) -> List[Dict]:
        """
        Extract all Gemini CLI rules from all projects.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._gemini_cli_rules_extractor:
                return self._gemini_cli_rules_extractor.extract_all_gemini_cli_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Gemini CLI rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Gemini CLI rules"}, level="warning")
            return []

    def extract_all_codex_rules(self) -> List[Dict]:
        """
        Extract all Codex rules from all projects.
        
        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._codex_rules_extractor:
                return self._codex_rules_extractor.extract_all_codex_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Codex rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Codex rules"}, level="warning")
            return []

    def extract_all_opencode_rules(self) -> List[Dict]:
        """
        Extract all OpenCode rules from all projects.

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._opencode_rules_extractor:
                return self._opencode_rules_extractor.extract_all_opencode_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting OpenCode rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "OpenCode rules"}, level="warning")
            return []

    def extract_all_pi_rules(self) -> List[Dict]:
        """
        Extract all pi coding agent config from all projects.

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._pi_rules_extractor:
                return self._pi_rules_extractor.extract_all_pi_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Pi rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Pi rules"}, level="warning")
            return []

    def extract_all_zed_rules(self) -> List[Dict]:
        """
        Extract all Zed config from all projects.

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._zed_rules_extractor:
                return self._zed_rules_extractor.extract_all_zed_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Zed rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Zed rules"}, level="warning")
            return []

    def extract_all_grok_bot_rules(self) -> List[Dict]:
        """
        Extract Grok Bot config for every user home in scope.

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the user home
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._grok_bot_rules_extractor:
                return self._grok_bot_rules_extractor.extract_all_grok_bot_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Grok Bot rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Grok Bot rules"}, level="warning")
            return []

    def extract_all_muse_code_rules(self) -> List[Dict]:
        """
        Extract Muse Code config for every user home in scope.

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the user home
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._muse_code_rules_extractor:
                return self._muse_code_rules_extractor.extract_all_muse_code_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Muse Code rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Muse Code rules"}, level="warning")
            return []

    def extract_all_muse_code_skills(self) -> Optional[Dict]:
        """Extract all Muse Code personal skills (~/.config/muse/skills)."""
        try:
            if self._muse_code_skills_extractor:
                return self._muse_code_skills_extractor.extract_all_skills()
            return None
        except Exception as e:
            logger.error(f"Error extracting Muse Code skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Muse Code skills"}, level="warning")
            return None

    def extract_all_github_copilot_rules(self, tool_name: str = None) -> List[Dict]:
        """
        Extract GitHub Copilot rules from all projects.

        Args:
            tool_name: Name of the specific tool to extract rules for (e.g., "GitHub Copilot VS Code")

        Returns:
            List of project dicts, each containing:
            - project_root: Path to the project root
            - rules: List of rule file dicts with metadata
        """
        try:
            if self._github_copilot_rules_extractor:
                return self._github_copilot_rules_extractor.extract_all_github_copilot_rules(tool_name=tool_name)
            return []
        except Exception as e:
            logger.error(f"Error extracting GitHub Copilot rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "GitHub Copilot rules"}, level="warning")
            return []

    def extract_all_junie_rules(self) -> List[Dict]:
        """
        Extract all Junie rules from all projects.
        """
        try:
            if self._junie_rules_extractor:
                return self._junie_rules_extractor.extract_all_junie_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Junie rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Junie rules"}, level="warning")
            return []

    def extract_all_cursor_cli_rules(self) -> List[Dict]:
        """
        Extract all Cursor CLI rules from all projects.
        """
        try:
            if self._cursor_cli_rules_extractor:
                return self._cursor_cli_rules_extractor.extract_all_cursor_cli_rules()
            return []
        except Exception as e:
            logger.error(f"Error extracting Cursor CLI rules: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": "Cursor CLI rules"}, level="warning")
            return []

    def _process_tool_with_rules_and_mcp(
        self,
        tool: Dict,
        rules_extractor: Optional[object],
        mcp_extractor: Optional[BaseMCPConfigExtractor],
        extract_rules_func: Callable[[], List[Dict]],
        merge_mcp_func: Optional[Callable[[List[Dict], Dict[str, Dict]], None]] = None,
        skills_extractor: Optional[object] = None,
        extract_skills_func: Optional[Callable[[], Optional[Dict]]] = None,
    ) -> Dict[str, Dict]:
        """
        Helper method to process a tool that has both rules and MCP config extraction.

        This method handles the common pattern of:
        1. Logging processing header
        2. Extracting rules (if extractor exists)
        3. Building projects_dict from rules
        4. Logging rules details
        5. Extracting MCP configs (if extractor exists)
        6. Merging MCP configs into projects (using custom merge function if provided)
        7. Logging MCP details
        8. Extracting + merging Agent Skills (if a skills extractor is provided)

        Args:
            tool: Tool info dict from detection
            rules_extractor: Rules extractor instance (can be None)
            mcp_extractor: MCP config extractor instance (can be None)
            extract_rules_func: Callable that extracts rules and returns List[Dict]
            merge_mcp_func: Optional custom merge function for MCP configs.
                          Defaults to _merge_mcp_configs_into_projects.
                          Should have signature: (mcp_projects: List[Dict], projects_dict: Dict[str, Dict]) -> None
            skills_extractor: Optional skills extractor instance (can be None). Only used
                          to gate the "extractor not available for this OS" warning; the
                          actual extraction is driven by extract_skills_func.
            extract_skills_func: Optional callable returning the standard
                          {"user_skills": [...], "project_skills": [...]} dict (or None).
                          When provided, skills are extracted and merged into
                          projects_dict via _extract_and_merge_tool_skills.

        Returns:
            Dictionary mapping project_root to project dict
        """
        tool_name = tool.get("name", "")
        projects_dict = {}
        
        logger.info("")
        logger.info("=" * 70)
        logger.info(f"Processing: {tool_name}")
        logger.info("=" * 70)
        
        # Extract rules
        logger.info(f"  Extracting {tool_name} rules...")
        if rules_extractor:
            try:
                rules_projects = extract_rules_func()
                num_projects_with_rules = len(rules_projects)
                total_rules = sum(len(project.get("rules", [])) for project in rules_projects)
                logger.info(f"  ✓ Found {num_projects_with_rules} project(s) with {total_rules} total rule file(s)")
                
                projects_dict = {
                    project["project_root"]: {
                        "path": project["project_root"],
                        "rules": project.get("rules", [])
                    }
                    for project in rules_projects
                }
                
                # Log rules details
                if total_rules > 0:
                    log_rules_details(projects_dict, tool_name)
            except Exception as e:
                logger.error(f"Error extracting {tool_name} rules: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
                projects_dict = {}
        else:
            logger.info(f"  ⚠ {tool_name} rules extractor not available for this OS")
            projects_dict = {}
        
        # Extract and merge MCP configs
        logger.info(f"  Extracting {tool_name} MCP configs...")
        if mcp_extractor:
            try:
                mcp_config = mcp_extractor.extract_mcp_config()
                if mcp_config and "projects" in mcp_config:
                    num_mcp_projects = len(mcp_config["projects"])
                    logger.info(f"  ✓ Found {num_mcp_projects} project(s) with MCP config(s)")
                    
                    # Use custom merge function if provided, otherwise use default
                    merge_func = merge_mcp_func or self._merge_mcp_configs_into_projects
                    merge_func(mcp_config["projects"], projects_dict)
                    
                    # Log MCP details
                    log_mcp_details(projects_dict, tool_name)
                else:
                    logger.info("  ℹ No MCP configs found")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} MCP configs: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
        else:
            logger.info(f"  ⚠ {tool_name} MCP extractor not available for this OS")

        # Extract and merge Agent Skills (opt-in via extract_skills_func)
        if extract_skills_func is not None:
            self._extract_and_merge_tool_skills(
                tool_name, skills_extractor, extract_skills_func, projects_dict
            )

        return projects_dict

    def _merge_grok_cli_native_mcp(self, projects_dict: Dict[str, Dict]) -> None:
        """Add the Grok CLI's own MCP servers to a report built from Cursor's files.

        The CLI reads both config roots at once, so this adds to the compat half
        rather than replacing it. A device that never changed a default has no
        native config at all, which is the common case and not a failure.

        Where one server name is in both roots the native one is reported: that
        is the precedence the vendor documents, and the compat server never runs.
        """
        if not self._grok_cli_mcp_extractor:
            logger.warning(f"  ⚠ {GROK_CLI_TOOL_NAME} MCP extractor not available for this OS")
            return

        logger.info(f"  Extracting {GROK_CLI_TOOL_NAME} MCP configs from its own config...")
        try:
            native = self._grok_cli_mcp_extractor.extract_mcp_config()
        except Exception as e:
            logger.error(f"Error extracting {GROK_CLI_TOOL_NAME} MCP configs: {e}", exc_info=True)
            report_to_sentry(
                e, {"phase": "extract", "tool_name": GROK_CLI_TOOL_NAME}, level="warning"
            )
            return

        if not native or not native.get("projects"):
            logger.info(f"  ℹ No {GROK_CLI_TOOL_NAME} MCP configs in its own config")
            return

        logger.info(f"  ✓ Found {len(native['projects'])} own-config MCP project(s)")
        # The vendor resolves a name conflict in favour of its own config root,
        # so the native server is the one the CLI runs and the one to report.
        self._merge_mcp_configs_into_projects(native["projects"], projects_dict,
                                              incoming_wins=True)
        log_mcp_details(projects_dict, GROK_CLI_TOOL_NAME)

    def _merge_grok_cli_native_rules(self, projects_dict: Dict[str, Dict]) -> None:
        """Add the Grok CLI's own global ``AGENTS.md`` to a report built from Cursor's files.

        Project-level ``AGENTS.md`` arrives with the Cursor CLI rules, which match
        it as a project-root marker; only the global one lives in a config root
        that extractor never reads.
        """
        logger.info(f"  Extracting {GROK_CLI_TOOL_NAME} rules from its own config...")
        try:
            # Another user's home only when privileged, as the native MCP
            # half of this config root requires: a home is world-readable on
            # macOS. Own home always -- the scanning account need not be an
            # enumerated user, and root is not.
            elevated = (os.getuid() == 0 if hasattr(os, "getuid")
                        else _windows_process_is_elevated())
            homes = (_scan_user_homes() if elevated else []) + [Path.home()]
            rules_projects = collect_grok_global_rules(homes)
        except Exception as e:
            logger.error(f"Error extracting {GROK_CLI_TOOL_NAME} rules: {e}", exc_info=True)
            report_to_sentry(
                e, {"phase": "extract", "tool_name": GROK_CLI_TOOL_NAME}, level="warning"
            )
            return

        if not rules_projects:
            logger.info(f"  ℹ No {GROK_CLI_TOOL_NAME} rules in its own config")
            return

        logger.info(f"  ✓ Found {len(rules_projects)} own-config rules file(s)")
        self._merge_rules_into_projects(rules_projects, projects_dict)

    def _merge_grok_cli_native_project_rules(self, projects_dict: Dict[str, Dict]) -> None:
        """Add ``<project>/.grok/rules/*.md`` to a report built from Cursor's files.

        Its own rules directory, which the Cursor extractors never look in. The
        walk is served by the index the native MCP walk already builds.
        """
        if not self._grok_cli_rules_extractor:
            logger.warning(f"  ⚠ {GROK_CLI_TOOL_NAME} rules extractor not available for this OS")
            return

        logger.info(f"  Extracting {GROK_CLI_TOOL_NAME} project rules from its own directory...")
        try:
            rules_projects = self._grok_cli_rules_extractor.extract_all_grok_cli_rules()
        except Exception as e:
            logger.error(f"Error extracting {GROK_CLI_TOOL_NAME} project rules: {e}", exc_info=True)
            report_to_sentry(
                e, {"phase": "extract", "tool_name": GROK_CLI_TOOL_NAME}, level="warning"
            )
            return

        if not rules_projects:
            logger.info(f"  ℹ No {GROK_CLI_TOOL_NAME} project rules directories")
            return

        logger.info(f"  ✓ Found {len(rules_projects)} own-directory rules project(s)")
        self._merge_rules_into_projects(rules_projects, projects_dict)

    def _merge_desktop_surface_claudeai_connectors(self, projects_dict: Dict[str, Dict]) -> None:
        """Add the claude.ai connector project to a desktop-app surface's report."""
        connector_projects: List[Dict] = []
        try:
            extract_claudeai_mcp_servers_with_root_support(
                connector_projects,
                home_filter=claude_cli_and_desktop_share_account,
                include_desktop_sessions=True,
            )
            self._merge_mcp_configs_into_projects(connector_projects, projects_dict)
        except Exception as e:
            logger.debug(f"Error extracting claude.ai connectors for desktop surface: {e}")

    @staticmethod
    def _merge_plugin_skills_by_owner(
        plugin_groups: List[Tuple[str, List[Dict]]],
        projects_dict: Dict[str, Dict],
    ) -> int:
        """File plugin-bundled skills under the home that owns each plugins dir.

        ``plugin_groups`` is a list of ``(owner_home, plugins)`` pairs, one per
        scanned ``<home>/.<tool>/plugins`` dir. Each skill gets its owner's home
        as ``project_path`` and is keyed under that home, the same as standalone
        user skills. Keying by ``Path.home()`` instead breaks root/all-users
        scans: Path.home() is the scanner's home (e.g. /var/root), so the
        per-user filter drops every skill.

        For another user's home (a root/all-users scan), a SKILL.md is read only
        if it really lives inside that home, checked as it is opened.
        ``installPath`` comes from a user-writable ``installed_plugins.json`` and
        a user can plant symlinks, so root could otherwise file another user's
        files under them. Local/directory plugins installed elsewhere in the
        owner's home still count. For the scanner's own home nothing changes:
        the scan reads only what this account can already read.
        Returns the number of skills merged.
        """
        merged = 0
        scanner_home = os.path.realpath(str(Path.home()))
        for owner_home, group in plugin_groups:
            if os.path.realpath(owner_home) == scanner_home:
                boundary_real = None
            else:
                boundary_real = owned_boundary(owner_home, owner_home)
                if boundary_real is None:
                    continue
            for skill in extract_plugin_skills(group, boundary_real=boundary_real):
                skill["project_path"] = owner_home
                project = projects_dict.setdefault(
                    owner_home,
                    {"path": owner_home, "rules": [], "skills": [], "mcpServers": []},
                )
                project.setdefault("skills", []).append(skill)
                merged += 1
        return merged

    @staticmethod
    def _owns_plugins_dir(plugins_dir: Path) -> bool:
        """False when another user's plugins dir really sits outside that user's home."""
        owner_home = str(plugins_dir.parent.parent)
        if os.path.realpath(owner_home) == os.path.realpath(str(Path.home())):
            return True
        return owned_boundary(owner_home, plugins_dir) is not None

    def _extract_and_merge_tool_skills(
        self,
        tool_name: str,
        skills_extractor: Optional[object],
        extract_skills_func: Callable[[], Optional[Dict]],
        projects_dict: Dict[str, Dict],
    ) -> None:
        """
        Extract Agent Skills for a standalone tool and merge them into projects_dict.

        Mirrors the Cline skills-merge path so every SKILL.md-based tool shares one
        code path:
        - user-level skills key under their OWNING user's home (derived from each
          skill's ``project_path``), so the per-user project filter scopes them
          correctly under a root/all-users scan;
        - project-level skills merge via ``_merge_skills_into_projects``.

        No-ops (with a warning) when the skills extractor is unavailable for this OS.
        Never raises — extraction failures are logged and swallowed so one tool's
        skills can't fail the whole tool's report.

        Args:
            tool_name: Display name of the tool (for log lines)
            skills_extractor: The OS-specific skills extractor instance (or None)
            extract_skills_func: Callable returning {"user_skills", "project_skills"} or None
            projects_dict: Project dict to merge into (mutated in place)
        """
        if not skills_extractor:
            logger.warning(f"  ⚠ {tool_name} skills extractor not available for this OS")
            self._record_skills_metric(tool_name, status="unsupported_os")
            return

        logger.info(f"  Extracting {tool_name} skills...")
        try:
            skills_result = extract_skills_func()

            # The extract_all_<tool>_skills wrappers catch their own exceptions (log +
            # Sentry) and return None on failure. We already confirmed the extractor
            # exists above, so a None result here means the extractor RAISED, not that
            # the machine genuinely has no skills. Record it as an error so the
            # fleet-wide failure alert can distinguish a broken extractor (which would
            # otherwise masquerade as status=ok with zero counts) from a clean zero.
            if skills_result is None:
                logger.warning(f"  ⚠ {tool_name} skills extraction returned no result; recording error")
                self._record_skills_metric(tool_name, status="error")
                return

            user_skills = skills_result.get("user_skills", [])
            project_skills = skills_result.get("project_skills", [])

            # A user skill's owning home is its ``project_path`` (derived from the
            # skill file at extraction time). It must ALWAYS be present; if it isn't,
            # DROP the skill rather than fall back to the scanning process's home —
            # under a root/all-user scan Path.home() is the scanner's home (e.g.
            # /root), so the fallback would mis-file another user's SKILL.md content
            # into the wrong user's report/filter context.
            attributable = [s for s in user_skills if s.get("project_path")]
            dropped = len(user_skills) - len(attributable)
            if dropped:
                logger.warning(
                    f"  ⚠ Dropping {dropped} {tool_name} user skill(s) with no owning "
                    f"home (project_path); not attributing to the scanner's home"
                )

            # Record per-flow counts (including ZERO) so a silently-broken extractor
            # — e.g. a vendor path change or a permission regression — is visible as a
            # fleet-wide drop, not just an indistinguishable "no skills found" log line.
            self._record_skills_metric(
                tool_name,
                status="ok",
                user_skills=len(attributable),
                project_skills=sum(len(p.get("skills", [])) for p in project_skills),
                projects=len(project_skills),
                dropped_no_home=dropped,
            )

            if attributable:
                logger.info(f"  ✓ Found {len(attributable)} user-level {tool_name} skill(s)")
                for skill in attributable:
                    user_home = skill["project_path"]
                    if user_home not in projects_dict:
                        projects_dict[user_home] = {
                            "path": user_home,
                            "rules": [],
                            "skills": [],
                            "mcpServers": [],
                        }
                    projects_dict[user_home].setdefault("skills", []).append(skill)

            if project_skills:
                num_skills_projects = len(project_skills)
                total_skills = sum(len(p.get("skills", [])) for p in project_skills)
                logger.info(
                    f"  ✓ Found {num_skills_projects} project(s) with {total_skills} "
                    f"project-level {tool_name} skill(s)"
                )
                self._merge_skills_into_projects(project_skills, projects_dict)

            if not attributable and not project_skills:
                logger.info(f"  ℹ No {tool_name} skills found")
        except Exception as e:
            logger.error(f"Error extracting {tool_name} skills: {e}", exc_info=True)
            report_to_sentry(e, {"phase": "extract", "tool_name": f"{tool_name} skills"}, level="warning")
            self._record_skills_metric(tool_name, status="error")

    def _record_skills_metric(
        self,
        tool_name: str,
        status: str,
        user_skills: int = 0,
        project_skills: int = 0,
        projects: int = 0,
        dropped_no_home: int = 0,
    ) -> None:
        """Record one per-flow skills counter for the metrics payload.

        Each of the SKILL.md extraction flows records its result here — including a
        zero count, which is the whole point: a silently-failing extractor produces
        no exception and no Sentry event, only a benign "No skills found" log that is
        indistinguishable from a machine that genuinely has none. Aggregated across a
        fleet, a per-tool counter makes that regression alertable.

        ``tool`` is sanitised to the backend's Sentry metric-key pattern
        ``[a-zA-Z_][a-zA-Z0-9_.\\-]*`` (tool names like "Gemini CLI" contain spaces),
        so it can be used directly as a metric name suffix. Never raises.
        """
        try:
            self.skills_metrics[_metric_safe_name(tool_name)] = {
                "status": status,
                "user_skills": user_skills,
                "project_skills": project_skills,
                "projects": projects,
                "dropped_no_home": dropped_no_home,
            }
        except Exception:  # never let telemetry bookkeeping break a scan
            pass

    def _record_skills_result_metric(self, tool_name: str, skills_result: Optional[Dict]) -> None:
        """Record per-flow skills counts for a tool that merges skills INLINE.

        The legacy Claude Code / Cursor / Cline / Augment / Copilot CLI / Copilot
        (VS Code) paths predate ``_extract_and_merge_tool_skills`` and merge
        skills with bespoke code, so they don't go through the shared recorder. This
        puts them in the same metrics payload as the 8 newer tools (same
        ``{user_skills, project_skills, projects}`` shape) so fleet-wide drop
        alerting has no blind spot.

        ``skills_result is None`` is recorded as ``status="error"``, exactly as the
        newer tools do. Every call site sits inside ``if self._<tool>_skills_extractor:``
        (so "unsupported OS" is already excluded) and the ``extract_all_<tool>_skills``
        wrappers return ``None`` only when extraction raised — a genuine "no skills"
        returns a dict with empty lists. So ``None`` here means the extractor FAILED,
        and reporting it as a legitimate zero would hide a broken extractor behind a
        plausible count. Never raises."""
        if skills_result is None:
            self._record_skills_metric(tool_name, status="error")
            return
        us = skills_result.get("user_skills", []) or []
        ps = skills_result.get("project_skills", []) or []
        self._record_skills_metric(
            tool_name,
            status="ok",
            user_skills=len(us),
            project_skills=sum(len(p.get("skills", [])) for p in ps),
            projects=len(ps),
        )

    def _process_tool_with_mcp_only(
        self,
        tool: Dict,
        mcp_extractor: Optional[BaseMCPConfigExtractor]
    ) -> Dict[str, Dict]:
        """
        Helper method to process a tool that only has MCP config extraction (no rules).
        
        Args:
            tool: Tool info dict from detection
            mcp_extractor: MCP config extractor instance (can be None)
            
        Returns:
            Dictionary mapping project_root to project dict
        """
        tool_name = tool.get("name", "")
        projects_dict = {}
        
        logger.info("")
        logger.info("=" * 70)
        logger.info(f"Processing: {tool_name}")
        logger.info("=" * 70)
        
        # Extract and merge MCP configs
        logger.info(f"  Extracting {tool_name} MCP configs...")
        if mcp_extractor:
            try:
                mcp_config = mcp_extractor.extract_mcp_config()
                if mcp_config and "projects" in mcp_config:
                    num_mcp_projects = len(mcp_config["projects"])
                    logger.info(f"  ✓ Found {num_mcp_projects} project(s) with MCP config(s)")
                    self._merge_mcp_configs_into_projects(
                        mcp_config["projects"],
                        projects_dict
                    )
                    # Log MCP details
                    log_mcp_details(projects_dict, tool_name)
                else:
                    logger.info("  ⚠ No MCP configs found")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} MCP configs: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
        else:
            logger.info(f"  ⚠ {tool_name} MCP extractor not available for this OS")
        
        return projects_dict

    @staticmethod
    def _union_mcp_servers(existing: List[Dict], incoming: List[Dict]) -> List[Dict]:
        def identity(server):
            if not isinstance(server, dict):
                return None
            provider_id = server.get("providerId")
            provider_server_id = server.get("providerServerId")
            provider_profile_id = server.get("providerProfileId")
            if not isinstance(provider_profile_id, str):
                provider_profile_id = None
            if (
                isinstance(provider_id, str)
                and isinstance(provider_server_id, str)
            ):
                return (
                    "vscode-provider",
                    provider_id,
                    provider_server_id,
                    provider_profile_id,
                )
            name = server.get("name")
            return ("name", name) if name is not None else None

        merged = list(existing or [])
        seen = set()
        for server in merged:
            server_identity = identity(server)
            if server_identity is not None:
                seen.add(server_identity)
        for server in (incoming or []):
            server_identity = identity(server)
            if server_identity is not None and server_identity in seen:
                continue
            if server_identity is not None:
                seen.add(server_identity)
            merged.append(server)
        return merged

    def _merge_mcp_configs_into_projects(
        self,
        mcp_projects: List[Dict],
        projects_dict: Dict[str, Dict],
        incoming_wins: bool = False
    ) -> None:
        """
        Merge MCP configs into projects dictionary.

        Args:
            mcp_projects: List of MCP project configs
            projects_dict: Dictionary mapping project paths to project configs
            incoming_wins: On a server-name conflict, keep the incoming server
                rather than the one already there. For a tool that reads several
                config roots at once and resolves a conflict in favour of the
                later-merged one, so the inventory reports the config the tool
                actually runs.
        """
        total_mcp_servers = 0
        merged_count = 0
        new_count = 0
        
        for mcp_project in mcp_projects:
            project_path = mcp_project["path"]
            mcp_servers = mcp_project.get("mcpServers", [])
            num_servers = len(mcp_servers)
            total_mcp_servers += num_servers
            
            if project_path in projects_dict:
                # Merge (union) MCP config into existing project so a second
                # source for the same path can't overwrite the first's servers.
                kept = projects_dict[project_path].get("mcpServers", [])
                projects_dict[project_path]["mcpServers"] = (
                    self._union_mcp_servers(mcp_servers, kept) if incoming_wins
                    else self._union_mcp_servers(kept, mcp_servers)
                )
                merged_count += 1
                logger.info(f"  Merged MCP config into existing project: {project_path} ({num_servers} MCP servers)")
                # Ensure rules field exists
                if "rules" not in projects_dict[project_path]:
                    projects_dict[project_path]["rules"] = []
            else:
                # Create new project entry with MCP config and empty rules
                projects_dict[project_path] = {
                    "path": project_path,
                    "mcpServers": mcp_servers,
                    "rules": []
                }
                new_count += 1
                detail_logger.info(f"  Added new project from MCP config: {project_path} ({num_servers} MCP servers)")
        
        if mcp_projects:
            logger.info(f"  MCP config merge complete: {len(mcp_projects)} projects processed ({merged_count} merged, {new_count} new), {total_mcp_servers} total MCP servers")

    def _merge_claude_mcp_configs_into_projects(
        self,
        mcp_projects: List[Dict],
        projects_dict: Dict[str, Dict]
    ) -> None:
        """
        Merge Claude Code MCP configs into projects dictionary.
        
        Includes additionalMcpData extraction for Claude Code specific fields.
        
        Args:
            mcp_projects: List of MCP project configs
            projects_dict: Dictionary mapping project paths to project configs
        """
        total_mcp_servers = 0
        merged_count = 0
        new_count = 0
        
        for mcp_project in mcp_projects:
            project_path = mcp_project["path"]
            mcp_servers = mcp_project.get("mcpServers", [])
            num_servers = len(mcp_servers)
            total_mcp_servers += num_servers
            additional_mcp_data = {}
            
            # Extract Claude Code specific fields into additionalMcpData
            if mcp_project.get("mcpContextUris"):
                additional_mcp_data["mcpContextUris"] = mcp_project["mcpContextUris"]
            if mcp_project.get("enabledMcpjsonServers"):
                additional_mcp_data["enabledMcpjsonServers"] = mcp_project["enabledMcpjsonServers"]
            if mcp_project.get("disabledMcpjsonServers"):
                additional_mcp_data["disabledMcpjsonServers"] = mcp_project["disabledMcpjsonServers"]
            
            if project_path in projects_dict:
                # Merge (union) MCP config into existing project so a second
                # source for the same path (e.g. a home-rooted ~/.mcp.json and
                # ~/.claude.json projects[<home>]) can't overwrite the first's
                # servers.
                projects_dict[project_path]["mcpServers"] = self._union_mcp_servers(
                    projects_dict[project_path].get("mcpServers", []), mcp_servers
                )
                if additional_mcp_data and "additionalMcpData" not in projects_dict[project_path]:
                    projects_dict[project_path]["additionalMcpData"] = additional_mcp_data
                merged_count += 1
                detail_logger.info(f"  Merged Claude MCP config into existing project: {project_path} ({num_servers} MCP servers)")
                # Ensure rules field exists
                if "rules" not in projects_dict[project_path]:
                    projects_dict[project_path]["rules"] = []
            else:
                # Create new project entry with MCP config and empty rules
                new_project = {
                    "path": project_path,
                    "mcpServers": mcp_servers,
                    "rules": []
                }
                if additional_mcp_data:
                    new_project["additionalMcpData"] = additional_mcp_data
                projects_dict[project_path] = new_project
                new_count += 1
                detail_logger.info(f"  Added new project from Claude MCP config: {project_path} ({num_servers} MCP servers)")
        
        if mcp_projects:
            logger.info(f"  Claude MCP config merge complete: {len(mcp_projects)} projects processed ({merged_count} merged, {new_count} new), {total_mcp_servers} total MCP servers")

    def _merge_skills_into_projects(
        self,
        skills_projects: List[Dict],
        projects_dict: Dict[str, Dict]
    ) -> None:
        """
        Merge Claude Code skills into projects dictionary as a separate skills array.

        Skills use the same field structure as rules with additional:
        - type: "skill" to distinguish from regular rules
        - skill_name: the skill directory name

        Args:
            skills_projects: List of skill project configs (with project_root and skills)
            projects_dict: Dictionary mapping project paths to project configs
        """
        total_skills = 0
        merged_count = 0
        new_count = 0

        for skill_project in skills_projects:
            # Skills projects use "project_root" instead of "path"
            project_path = skill_project.get("project_root")
            if not project_path:
                continue

            skills = skill_project.get("skills", [])
            num_skills = len(skills)
            total_skills += num_skills

            if project_path in projects_dict:
                # Merge skills into existing project's skills array
                if "skills" not in projects_dict[project_path]:
                    projects_dict[project_path]["skills"] = []
                projects_dict[project_path]["skills"].extend(skills)
                merged_count += 1
                detail_logger.info(f"  Merged skills into project: {project_path} ({num_skills} skills)")
            else:
                # Create new project entry with skills array
                projects_dict[project_path] = {
                    "path": project_path,
                    "rules": [],
                    "skills": skills,
                    "mcpServers": []
                }
                new_count += 1
                detail_logger.info(f"  Added new project from skills: {project_path} ({num_skills} skills)")

        if skills_projects:
            logger.info(f"  Skills merge complete: {len(skills_projects)} projects processed ({merged_count} merged, {new_count} new), {total_skills} total skills")

    def _merge_rules_into_projects(
        self,
        rules_projects: List[Dict],
        projects_dict: Dict[str, Dict]
    ) -> None:
        """
        Merge Claude Code rules into projects dictionary.

        Args:
            rules_projects: List of rule project configs (with project_root and rules)
            projects_dict: Dictionary mapping project paths to project configs
        """
        total_rules = 0
        merged_count = 0
        new_count = 0

        for rules_project in rules_projects:
            # Rules projects use "project_root" instead of "path"
            project_path = rules_project.get("project_root")
            if not project_path:
                continue

            rules = rules_project.get("rules", [])
            num_rules = len(rules)
            total_rules += num_rules

            if project_path in projects_dict:
                # Merge rules into existing project
                if "rules" not in projects_dict[project_path]:
                    projects_dict[project_path]["rules"] = []
                projects_dict[project_path]["rules"].extend(rules)
                merged_count += 1
                detail_logger.info(f"  Merged rules into existing project: {project_path} ({num_rules} rules)")
            else:
                # Create new project entry with rules
                projects_dict[project_path] = {
                    "path": project_path,
                    "rules": rules,
                    "skills": [],
                    "mcpServers": []
                }
                new_count += 1
                detail_logger.info(f"  Added new project from rules: {project_path} ({num_rules} rules)")

        if rules_projects:
            logger.info(f"  Rules merge complete: {len(rules_projects)} projects processed ({merged_count} merged, {new_count} new), {total_rules} total rules")

    def _process_claude_code_tool(self, tool: Dict) -> Dict[str, Dict]:
        """
        Process Claude Code tool: extract rules, MCP configs, settings, and skills.

        This method handles Claude Code's unique structure where rules and skills
        are separated into user-level and project-level. User-level and managed
        rules/skills are placed in a home directory project entry.

        Args:
            tool: Tool info dict from detection

        Returns:
            Dictionary mapping project_root to project dict
        """
        tool_name = tool.get("name", "Claude Code")
        projects_dict = {}
        managed_rules = []

        logger.info("")
        logger.info("=" * 70)
        logger.info(f"Processing: {tool_name}")
        logger.info("=" * 70)

        # Extract rules (now returns managed_rules, user_rules and project_rules separately)
        logger.info(f"  Extracting {tool_name} rules...")
        if self._claude_rules_extractor:
            try:
                rules_result = self.extract_all_claude_rules()
                managed_rules = rules_result.get("managed_rules", []) if rules_result else []
                user_rules = rules_result.get("user_rules", []) if rules_result else []
                project_rules = rules_result.get("project_rules", []) if rules_result else []

                # Add user-level rules grouped by their project_path (user's home)
                if user_rules:
                    logger.info(f"  ✓ Found {len(user_rules)} user-level rule(s)")
                    for rule in user_rules:
                        user_home = rule.get("project_path") or str(Path.home())
                        if user_home not in projects_dict:
                            projects_dict[user_home] = {
                                "path": user_home,
                                "rules": [],
                                "skills": [],
                                "mcpServers": []
                            }
                        projects_dict[user_home]["rules"].append(rule)

                # Add managed rules to every discovered user home
                if managed_rules:
                    logger.info(f"  ✓ Found {len(managed_rules)} managed rule(s)")
                    user_homes: Dict[str, str] = {}  # normalised home -> first spelling seen

                    def add_home(home: str) -> None:
                        key = _normalise_path(home)
                        user_homes.setdefault(key.lower() if self.system == "Windows" else key, home)

                    for rule in user_rules:
                        if rule.get("project_path"):
                            add_home(rule["project_path"])
                    # Every account, not only those with rules of their own: the policy applies to all.
                    if self.system == "Darwin":
                        for username in get_all_users_macos():
                            add_home(str(Path("/Users") / username))
                    elif self.system == "Windows":
                        for home in windows_user_homes().values():
                            add_home(str(home))
                    elif self.system == "Linux":
                        for username in get_all_users_linux():
                            # `root` user's home is /root, not /home/root.
                            add_home(str(linux_home_for_user(username)))
                    if not user_homes:
                        add_home(str(Path.home()))
                    for user_home in user_homes.values():
                        if user_home not in projects_dict:
                            projects_dict[user_home] = {
                                "path": user_home,
                                "rules": [],
                                "skills": [],
                                "mcpServers": []
                            }
                        projects_dict[user_home]["rules"].extend(managed_rules)

                # Merge project-level rules into projects_dict
                if project_rules:
                    num_rules_projects = len(project_rules)
                    total_rules = sum(len(project.get("rules", [])) for project in project_rules)
                    logger.info(f"  ✓ Found {num_rules_projects} project(s) with {total_rules} project-level rule(s)")
                    self._merge_rules_into_projects(project_rules, projects_dict)

                    # Log rules details
                    if total_rules > 0:
                        log_rules_details(projects_dict, tool_name)

                if not managed_rules and not user_rules and not project_rules:
                    logger.info("  ℹ No rules found")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} rules: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
        else:
            logger.info(f"  ⚠ {tool_name} rules extractor not available for this OS")

        # Extract plugins (Claude Code specific) — must come before MCP and skills
        # so plugin_lookup is available for provenance tagging.
        # When running as root (MDM agents), scan all users' plugin dirs.
        logger.info(f"  Extracting {tool_name} plugins...")
        try:
            plugins = []
            plugins_dirs_to_scan = [Path.home() / ".claude" / "plugins"]

            # When running as root, also scan all real users' plugin dirs
            if self.system == "Darwin":
                try:
                    for username in get_all_users_macos():
                        user_plugins = Path(f"/Users/{username}") / ".claude" / "plugins"
                        if user_plugins.exists() and user_plugins not in plugins_dirs_to_scan:
                            plugins_dirs_to_scan.append(user_plugins)
                except Exception:
                    pass
            elif self.system == "Windows":
                try:
                    for home in windows_user_homes().values():
                        user_plugins = home / ".claude" / "plugins"
                        if user_plugins.exists() and user_plugins not in plugins_dirs_to_scan:
                            plugins_dirs_to_scan.append(user_plugins)
                except Exception:
                    pass
            elif self.system == "Linux":
                try:
                    for username in get_all_users_linux():
                        # `root` user's home is /root, not /home/root — same
                        # special-case used elsewhere for Linux multi-user scans.
                        user_home = linux_home_for_user(username)
                        user_plugins = user_home / ".claude" / "plugins"
                        if user_plugins.exists() and user_plugins not in plugins_dirs_to_scan:
                            plugins_dirs_to_scan.append(user_plugins)
                except Exception:
                    pass

            # Remember which home each plugins dir belongs to (<home>/.claude/plugins),
            # so plugin-bundled skills are filed under their owner, not Path.home().
            plugin_groups = []
            for plugins_dir in plugins_dirs_to_scan:
                user_plugins = extract_claude_code_plugins(plugins_dir)
                plugins.extend(user_plugins)
                if user_plugins and self._owns_plugins_dir(plugins_dir):
                    plugin_groups.append((str(plugins_dir.parent.parent), user_plugins))

            plugin_lookup = build_plugin_install_path_lookup(plugins) if plugins else {}
            if plugins:
                tool["plugins"] = plugins
                tool["_plugins_by_owner"] = plugin_groups
                logger.info(f"  ✓ Found {len(plugins)} plugin(s)")
            else:
                logger.info("  ℹ No plugins found")
        except Exception as e:
            logger.debug(f"Error extracting {tool_name} plugins: {e}")
            report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
            plugins = []
            plugin_groups = []
            plugin_lookup = {}

        # Extract and merge MCP configs
        logger.info(f"  Extracting {tool_name} MCP configs...")
        if self._claude_mcp_extractor:
            try:
                mcp_config = self._claude_mcp_extractor.extract_mcp_config(plugin_lookup=plugin_lookup)
                if mcp_config and "projects" in mcp_config:
                    num_mcp_projects = len(mcp_config["projects"])
                    logger.info(f"  ✓ Found {num_mcp_projects} project(s) with MCP config(s)")
                    self._merge_claude_mcp_configs_into_projects(mcp_config["projects"], projects_dict)
                    # Log MCP details
                    log_mcp_details(projects_dict, tool_name)
                else:
                    logger.info("  ℹ No MCP configs found")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} MCP configs: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
        else:
            logger.info(f"  ⚠ {tool_name} MCP extractor not available for this OS")

        # Extract settings
        logger.info(f"  Extracting {tool_name} settings...")
        if self._claude_settings_extractor:
            try:
                settings = self._claude_settings_extractor.extract_settings()
                detail_logger.info(f"  Settings extraction returned: {settings is not None}, count: {len(settings) if settings else 0}")
                if settings:
                    num_settings = len(settings)
                    logger.info(f"  ✓ Found {num_settings} settings file(s)")
                    tool["_settings"] = settings
                    detail_logger.info(f"  ✓ Stored _settings in tool dict (keys: {list(tool.keys())})")
                    log_settings_details(settings, tool_name)
                else:
                    logger.warning("  ⚠ No settings found - extract_settings() returned None or empty list")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} settings: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
        else:
            logger.warning(f"  ⚠ {tool_name} settings extractor not available for this OS")

        # Extract skills (Claude Code specific)
        logger.info(f"  Extracting {tool_name} skills...")
        if self._claude_skills_extractor:
            try:
                skills_result = self.extract_all_claude_skills(plugin_lookup=plugin_lookup)
                self._record_skills_result_metric("Claude Code", skills_result)
                user_skills = skills_result.get("user_skills", []) if skills_result else []
                project_skills = skills_result.get("project_skills", []) if skills_result else []

                # Add user-level skills grouped by their project_path (user's home)
                if user_skills:
                    logger.info(f"  ✓ Found {len(user_skills)} user-level skill(s)")
                    for skill in user_skills:
                        user_home = skill.get("project_path") or str(Path.home())
                        if user_home not in projects_dict:
                            projects_dict[user_home] = {
                                "path": user_home,
                                "rules": [],
                                "skills": [],
                                "mcpServers": []
                            }
                        if "skills" not in projects_dict[user_home]:
                            projects_dict[user_home]["skills"] = []
                        projects_dict[user_home]["skills"].append(skill)

                    # Also distribute managed rules to any newly discovered user homes from skills
                    if managed_rules:
                        for skill in user_skills:
                            uh = skill.get("project_path")
                            if uh and uh in projects_dict:
                                existing_managed = any(
                                    r.get("scope") == "managed" for r in projects_dict[uh].get("rules", [])
                                )
                                if not existing_managed:
                                    projects_dict[uh]["rules"].extend(managed_rules)

                # Merge project-level skills into projects_dict
                if project_skills:
                    num_skills_projects = len(project_skills)
                    total_skills = sum(len(project.get("skills", [])) for project in project_skills)
                    logger.info(f"  ✓ Found {num_skills_projects} project(s) with {total_skills} project-level skill(s)")
                    self._merge_skills_into_projects(project_skills, projects_dict)

                if not user_skills and not project_skills:
                    logger.info("  ℹ No skills found")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} skills: {e}", exc_info=True)
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")
        else:
            logger.warning(f"  ⚠ {tool_name} skills extractor not available for this OS")

        # Extract skills bundled inside plugins (separate from standalone skills walker)
        if plugin_groups:
            try:
                count = self._merge_plugin_skills_by_owner(plugin_groups, projects_dict)
                if count:
                    logger.info(f"  ✓ Found {count} plugin-bundled skill(s)")
            except Exception as e:
                logger.debug(f"Error extracting plugin-bundled skills: {e}")
                report_to_sentry(e, {"phase": "extract", "tool_name": tool_name}, level="warning")

        return projects_dict

    def _is_project_empty(self, project: Dict) -> bool:
        """Check if a project has no meaningful data (empty mcpServers, rules, and skills)."""
        if _is_managed_mcp_project(project):
            return False  # an empty organization MCP file means MCP is turned off
        mcp_servers = project.get("mcpServers", [])
        rules = project.get("rules", [])
        skills = project.get("skills", [])
        return len(mcp_servers) == 0 and len(rules) == 0 and len(skills) == 0

    def _merge_hooks_into_projects(self, tool: Dict, tool_dict: Dict) -> None:
        """Attach the hooks this tool runs: user and managed hooks under each home, project hooks under the project."""
        routing = _routing_name(tool)
        if (routing == "auggie cli" or routing.startswith("augment (")) \
                and routing != self._canonical_augment_surface_by_config.get(tool.get("_config_path") or ""):
            return  # non-canonical Augment surfaces share the canonical row's ~/.augment config
        if routing.startswith("github copilot") and not routing.endswith(" cli") \
                and (tool.get("name") or "").lower() != self._canonical_vscode_copilot:
            return  # only the canonical VS Code Copilot row carries the shared ~/.copilot hooks
        projects_dict = {p.get("path"): p for p in tool_dict.get("projects") or [] if isinstance(p, dict)}
        project_paths = set(projects_dict)
        for record in tool.get("_settings") or []:
            path = Path(record.get("settings_path", "")) if isinstance(record, dict) else Path()
            if path.parent.name == ".claude" and path.name in ("settings.json", "settings.local.json"):
                project_paths.add(str(path.parent.parent))
        # Routed: the hook spec is keyed on the product, and a rebranded row would
        # otherwise match no spec and report no hooks at all.
        if hook_files_for(routing) is None:
            return  # this product reads no hook files; skip the home scan
        homes = _scan_user_homes()
        hooks_by_project = extract_hooks(routing, homes, project_paths)
        plist_hooks = [hook for record in tool.get("_settings") or []
                       if isinstance(record, dict) and record.get("scope") == "managed_plist"
                       for hook in hooks_from_settings((record.get("raw_settings") or {}).get("hooks"),
                                                       record.get("settings_path", "plist"))]
        for home in homes if plist_hooks else []:
            hooks_by_project.setdefault(str(home), []).extend(plist_hooks)
        existing = {_normalise_path(p): p for p in projects_dict if isinstance(p, str)}
        for project_path, hooks in list(hooks_by_project.items()):
            key = _normalise_path(project_path)
            if key not in existing:
                # A managed-only row is kept: the ownership gates ignore it (_has_owned_projects), so no phantom install.
                projects_dict[project_path] = {"path": project_path, "rules": [], "skills": [], "mcpServers": []}
                tool_dict.setdefault("projects", []).append(projects_dict[project_path])
                existing[key] = project_path
            projects_dict[existing[key]]["hooks"] = hooks
        if hooks_by_project:
            count = sum(len(hooks) for hooks in hooks_by_project.values())
            logger.info(f"  ✓ Found {count} hook(s) in {len(hooks_by_project)} project(s)")

    @staticmethod
    def _deduplicate_project_items(items: List[Dict]) -> List[Dict]:
        """Remove duplicate items by file_path, keeping the first occurrence."""
        seen: set = set()
        result: List[Dict] = []
        for item in items:
            fp = item.get("file_path")
            if fp is None or fp not in seen:
                if fp is not None:
                    seen.add(fp)
                result.append(item)
        return result

    def _is_jetbrains_tool(self, tool: Dict) -> bool:
        """Check if a tool is a JetBrains IDE based on its properties."""
        return "_ide_folder" in tool or "_config_path" in tool

    def _process_jetbrains_tool(self, tool: Dict) -> Dict[str, Dict]:
        """
        Process a JetBrains IDE tool: extract MCP configs for this specific IDE.

        Args:
            tool: Tool info dict from detection (contains _config_path)

        Returns:
            Dictionary mapping project_root to project dict
        """
        tool_name = tool.get("name", "")
        config_path = tool.get("_config_path", "")
        projects_dict = {}

        logger.info("")
        logger.info("=" * 70)
        logger.info(f"Processing: {tool_name}")
        logger.info("=" * 70)

        # Extract MCP configs for this specific IDE
        logger.info(f"  Extracting {tool_name} MCP configs...")
        if self._jetbrains_mcp_extractor and config_path:
            try:

                config_path_obj = Path(config_path)
                user_home = config_path_obj.parent.parent.parent.parent

                # Call the extractor's method for a single IDE
                ide_projects = self._jetbrains_mcp_extractor._extract_ide_projects(
                    config_path_obj,
                    tool.get("_ide_folder", tool_name),
                    user_home
                )

                if ide_projects:
                    logger.info(f"  ✓ Found {len(ide_projects)} project(s) with MCP/rules")

                    # Convert to projects_dict format
                    for project in ide_projects:
                        project_path = project["path"]

                        projects_dict[project_path] = {
                            "path": project_path,
                            "mcpServers": project.get("mcpServers", []),
                            "rules": project.get("rules", [])
                        }

                    log_mcp_details(projects_dict, tool_name)
                else:
                    logger.info("  ℹ No MCP configs found")
            except Exception as e:
                logger.error(f"Error extracting {tool_name} MCP configs: {e}", exc_info=True)
        else:
            logger.info(f"  ⚠ {tool_name} MCP extractor not available or config path missing")

        return projects_dict

    def filter_tool_projects_by_user(self, tool: Dict, user_home: Path) -> Dict:
        """
        Filter tool projects and permissions to only include those belonging to a specific user.
        
        Args:
            tool: Tool dict with projects populated
            user_home: Path to the user's home directory (e.g., Path("/Users/gowshik"))
            
        Returns:
            Tool dict with filtered projects and permissions
        """
        user_home_norm = _normalise_path(str(user_home))
        filtered_projects = []

        for project in tool.get('projects', []):
            project_path_norm = _normalise_path(project.get('path', ''))
            # The user's own projects, plus the organization MCP file every user runs under.
            if project_path_norm == user_home_norm or project_path_norm.startswith(user_home_norm + '/') \
                    or _is_managed_mcp_project(project):
                filtered_projects.append(project)

        filtered_tool = tool.copy()
        filtered_tool['projects'] = filtered_projects

        # A tool carrying one record per user reports THIS user's posture; without
        # it every other user's report loses its permissions to whoever ranked first.
        by_user = filtered_tool.pop('_permissions_by_user', None)
        if by_user:
            own = []
            for rec in by_user:
                rec_path = _normalise_path(rec.get('settings_path', ''))
                if rec_path == user_home_norm or rec_path.startswith(user_home_norm + '/'):
                    own.append(rec)
            if own:
                filtered_tool['permissions'] = own[0]  # already riskiest-first
            else:
                filtered_tool.pop('permissions', None)

        plugins_by_owner = filtered_tool.pop('_plugins_by_owner', None)
        if plugins_by_owner is not None:
            fold_case = str.lower if self.system == "Windows" else str
            try:
                own_plugins = [plugin for owner_home, group in plugins_by_owner
                               if fold_case(_normalise_path(owner_home)) == fold_case(user_home_norm)
                               for plugin in group]
            except (TypeError, ValueError, AttributeError) as e:
                logger.debug(f"Unreadable plugin owner data, dropping plugins: {e}")
                own_plugins = []
            if own_plugins:
                filtered_tool['plugins'] = own_plugins
            else:
                filtered_tool.pop('plugins', None)

        if 'permissions' in filtered_tool:
            perms = filtered_tool['permissions']
            settings_source = perms.get('settings_source', '')
            fold_case = str.lower if self.system == "Windows" else str
            settings_path_norm = fold_case(_normalise_path(str(perms.get('settings_path') or '')))
            home_norm = fold_case(user_home_norm)
            if (settings_source != 'managed'
                    and settings_path_norm
                    and not (settings_path_norm == home_norm
                             or settings_path_norm.startswith(home_norm + '/'))):
                del filtered_tool['permissions']
        
        return filtered_tool

    def _get_copilot_cli_skills(self) -> Dict:
        """Return the shared Copilot skills, memoized per scan.

        The result (``{"user_skills": [...], "project_skills": [...]}``) is
        tool-identity-independent, so the CLI branch and the VS Code IDE branch
        both reuse it. The underlying ``extract_all_skills()`` walk runs at most
        once per scan. On Linux / unsupported OS the extractor is ``None`` and
        this returns ``{}``. Never raises — extraction failures degrade to ``{}``.
        """
        if self._copilot_cli_skills_cache is not None:
            return self._copilot_cli_skills_cache
        if self._copilot_cli_skills_extractor:
            try:
                self._copilot_cli_skills_cache = self._copilot_cli_skills_extractor.extract_all_skills() or {}
            except Exception as e:
                # Memoized accessor swallows the failure (callers can't see it),
                # so surface it at WARNING — matching the sibling skills-extraction
                # error log — rather than DEBUG, which is silent at the prod floor.
                logger.warning(f"  Copilot skills extraction failed: {e}")
                self._copilot_cli_skills_cache = {}
        else:
            self._copilot_cli_skills_cache = {}
        return self._copilot_cli_skills_cache

    @staticmethod
    def _copilot_skill_owner_home(skill: Dict) -> str:
        """Derive the owning user's home dir from a user-scope skill's file_path.

        User skills live at ``<home>/.copilot/skills/...`` or
        ``<home>/.agents/skills/...``; the home is the parent of that marker dir.
        Keying user skills under the owner's home (not this row's install_path)
        lets the per-user project filter scope them correctly under root scans.
        Falls back to the file's parent dir if no marker is found. Never raises.

        Operates on the raw path string (not ``pathlib``) to preserve the
        original separator style — ``pathlib`` rewrites separators per running
        OS (``str(WindowsPath('/Users/a'))`` -> ``'\\Users\\a'``), which would
        break key matching when a POSIX-style path is processed on Windows.
        """
        file_path = skill.get("file_path", "")
        try:
            for marker in ("/.copilot/", "\\.copilot\\", "/.agents/", "\\.agents\\"):
                idx = file_path.find(marker)
                if idx != -1:
                    return file_path[:idx]
            sep_idx = max(file_path.rfind("/"), file_path.rfind("\\"))
            return file_path[:sep_idx] if sep_idx != -1 else file_path
        except Exception:
            return file_path

    @staticmethod
    def _augment_skill_project_root(skill: Dict) -> Optional[str]:
        """Derive the project_root for a user-scope Augment skill/command.

        Augment reads user skills/commands from ``<home>/.augment``,
        ``<home>/.claude`` and ``<home>/.agents`` (each with ``skills/`` and
        ``commands/``). The project_root is the CONFIG DIR the item lives in — the
        path prefix up to and including that marker (e.g. ``<home>/.augment``),
        NOT the bare home. This (a) coalesces ``~/.augment`` skills with the same
        row's ``~/.augment`` rules/MCP into ONE project (the backend keys an
        AIToolProject per path, so a bare-home root would surface a spurious
        project), while ``~/.claude`` / ``~/.agents`` skills group honestly under
        their own dir; and (b) keeps each item owner-scoped (the home is in the
        path) so the per-user project filter attributes it correctly under root
        scans — preventing cross-user skill-content leakage.

        Operates on the raw path string (not ``pathlib``) to preserve the
        original separator; handles the Windows ``\\`` variant. Returns None when
        the file_path is missing/unparseable so the caller falls back to install_key.
        """
        file_path = skill.get("file_path", "")
        if not file_path:
            return None
        try:
            for marker in (".augment", ".claude", ".agents"):
                for sep in ("/", "\\"):
                    idx = file_path.find(f"{sep}{marker}{sep}")
                    if idx != -1:
                        # up to and including the marker dir (drop the trailing sep)
                        return file_path[: idx + 1 + len(marker)]
            return None
        except Exception:
            return None

    def _process_visual_studio_copilot_tool(self, tool: Dict) -> Dict:
        """Attach Visual Studio's own Copilot config to its row.

        Only the surfaces Visual Studio does not share with an editor this tool
        already inventories: solution ``.vs\\mcp.json`` and the user-profile
        instruction / custom-agent files. The four MCP locations Visual Studio
        borrows from VS Code, Cursor and Claude Code stay on those rows, so this
        row under-reports what the IDE loads rather than duplicating it.
        """
        projects_dict: Dict[str, Dict] = {}

        def project_entry(path: str) -> Dict:
            if path not in projects_dict:
                projects_dict[path] = {"mcpServers": [], "rules": [], "skills": []}
            return projects_dict[path]

        tool_name = tool.get("name", "")

        if self._visual_studio_rules_extractor:
            logger.info(f"  Extracting {tool_name} rules...")
            try:
                for rules_project in self._visual_studio_rules_extractor.extract_all_visual_studio_rules():
                    project_root = rules_project.get("project_root", "")
                    if project_root:
                        project_entry(project_root)["rules"] = rules_project.get("rules", [])
                if projects_dict:
                    logger.info(f"  ✓ Found {len(projects_dict)} project(s) with {tool_name} rules")
                else:
                    logger.info(f"  No {tool_name} rules found")
            except Exception as e:
                logger.warning(f"  Error extracting {tool_name} rules: {e}")

        if self._visual_studio_mcp_extractor:
            logger.info(f"  Extracting {tool_name} MCP configs...")
            try:
                mcp_config = self._visual_studio_mcp_extractor.extract_mcp_config()
                if mcp_config and "projects" in mcp_config:
                    for project in mcp_config["projects"]:
                        project_path = project.get("path", "")
                        if project_path:
                            project_entry(project_path)["mcpServers"] = project.get("mcpServers", [])
                    log_mcp_details(projects_dict, tool_name)
                else:
                    logger.info(f"  No {tool_name} MCP configs found")
            except Exception as e:
                logger.warning(f"  Error extracting {tool_name} MCP config: {e}")

        return {
            "name": tool.get("name"),
            "version": tool.get("version"),
            "install_path": tool.get("install_path"),
            "projects": [
                {
                    "path": path,
                    "mcpServers": data.get("mcpServers", []),
                    "rules": data.get("rules", []),
                    "skills": data.get("skills", []),
                }
                for path, data in projects_dict.items()
            ],
        }

    def _process_copilot_cli_tool(self, tool: Dict) -> Dict:
        """
        Process the GitHub Copilot CLI: extract its MCP config + rules and return
        the standard tool dict.

        The CLI is its own product (distinct from the IDE Copilot extension), so
        it gets a dedicated branch. Because this branch returns early — before
        the shared empty-project filter in ``process_single_tool`` — it filters
        empty projects itself: a project with neither servers nor rules (e.g. a
        parseable-but-serverless ``mcp-config.json``) must not emit a phantom
        row (review P1-2).

        Args:
            tool: Tool info dict from detection.

        Returns:
            Tool dict with ``name``, ``version``, ``install_path`` and ``projects``.
        """
        tool_name = tool.get("name", "")
        projects_dict: Dict[str, Dict] = {}

        logger.info(f"  Extracting {tool_name} MCP configs...")
        if self._copilot_cli_mcp_extractor:
            try:
                mcp_config = self._copilot_cli_mcp_extractor.extract_mcp_config()
                if mcp_config and "projects" in mcp_config:
                    for project in mcp_config["projects"]:
                        project_path = project.get("path", "")
                        if project_path:
                            if project_path not in projects_dict:
                                projects_dict[project_path] = {
                                    "mcpServers": [],
                                    "rules": [],
                                    "skills": [],
                                }
                            # Union so User-scope and Workspace .mcp.json sources
                            # sharing a path don't overwrite each other.
                            projects_dict[project_path]["mcpServers"] = self._union_mcp_servers(
                                projects_dict[project_path].get("mcpServers", []),
                                project.get("mcpServers", []),
                            )
                    log_mcp_details(projects_dict, tool_name)
                else:
                    logger.info("  No GitHub Copilot CLI MCP configs found")
            except Exception as e:
                logger.warning(f"  Error extracting {tool_name} MCP config: {e}")
        else:
            logger.info(f"  ⚠ {tool_name} MCP extractor not available for this OS")

        logger.info(f"  Extracting {tool_name} rules...")
        if self._copilot_cli_rules_extractor:
            try:
                rules_projects = self._copilot_cli_rules_extractor.extract_all_copilot_cli_rules()
                for rules_project in rules_projects:
                    project_root = rules_project.get("project_root", "")
                    rules = rules_project.get("rules", [])
                    if project_root:
                        if project_root not in projects_dict:
                            projects_dict[project_root] = {
                                "mcpServers": [],
                                "rules": [],
                                "skills": [],
                            }
                        projects_dict[project_root]["rules"] = self._deduplicate_project_items(rules)
                if rules_projects:
                    logger.info(f"  ✓ Found {len(rules_projects)} project(s) with {tool_name} rules")
                    log_rules_details(projects_dict, tool_name)
                else:
                    logger.info(f"  No {tool_name} rules found")
            except Exception as e:
                logger.warning(f"  Error extracting {tool_name} rules: {e}")
        else:
            logger.info(f"  ⚠ {tool_name} rules extractor not available for this OS")

        # Skills ride projects[].skills[] (per-project), like rules. This branch
        # returns early and bypasses the generic skills merge, so handle it here.
        logger.info(f"  Extracting {tool_name} skills...")
        if self._copilot_cli_skills_extractor:
            try:
                skills_result = self._get_copilot_cli_skills()
                self._record_skills_result_metric("GitHub Copilot CLI", skills_result)
                user_skills = skills_result.get("user_skills", [])
                project_skills = skills_result.get("project_skills", [])

                # Coalesce user-scope skills under the config dir (~/.copilot) so they
                # share one row with the global rules + MCP servers. Keys on
                # _config_path since install_path is now the binary, not the config dir.
                install_key = tool.get("_config_path") or tool.get("install_path") or str(Path.home())
                for skill in user_skills:
                    if install_key not in projects_dict:
                        projects_dict[install_key] = {"mcpServers": [], "rules": [], "skills": []}
                    projects_dict[install_key].setdefault("skills", []).append(skill)

                # Project-scope skills: merge into projects_dict[root]["skills"], deduped.
                for skills_project in project_skills:
                    project_root = skills_project.get("project_root", "")
                    skills = skills_project.get("skills", [])
                    if not project_root:
                        continue
                    if project_root not in projects_dict:
                        projects_dict[project_root] = {"mcpServers": [], "rules": [], "skills": []}
                    existing = projects_dict[project_root].setdefault("skills", [])
                    existing.extend(skills)
                    projects_dict[project_root]["skills"] = self._deduplicate_project_items(existing)

                total_skills = len(user_skills) + sum(len(p.get("skills", [])) for p in project_skills)
                if total_skills:
                    logger.info(f"  ✓ Found {total_skills} {tool_name} skill(s)")
                else:
                    logger.info(f"  No {tool_name} skills found")
            except Exception as e:
                logger.warning(f"  Error extracting {tool_name} skills: {e}")
        else:
            logger.info(f"  ⚠ {tool_name} skills extractor not available for this OS")

        # Tool-level permissions: durable Copilot CLI settings (trusted folders,
        # URL allow/deny) -> backend `permissions` dict via the shared transformer.
        logger.info(f"  Extracting {tool_name} permissions...")
        permissions_payload = None
        if self._copilot_cli_settings_extractor:
            try:
                all_settings = self._copilot_cli_settings_extractor.extract_settings() or []
                # extract_settings() returns every user's record under a root scan;
                # keep only this install's by matching the parent dir against the
                # config dir (boundary-safe — a bare prefix would also match a sibling
                # like ".copilot-old"), so an all-users scan can't leak another user's
                # permissions onto this row. Config dir, not install_path (the binary).
                config_dir = tool.get("_config_path") or tool.get("install_path", "")
                own = [
                    s for s in all_settings
                    if config_dir and s.get("settings_path")
                    and Path(str(s["settings_path"])).parent == Path(config_dir)
                ]
                permissions_payload = transform_settings_to_backend_format(own) if own else None
                if permissions_payload:
                    logger.info(f"  ✓ Found {tool_name} permissions")
                else:
                    logger.info(f"  No {tool_name} permissions found")
            except Exception as e:
                logger.warning(f"  Error extracting {tool_name} permissions: {e}")
        else:
            logger.info(f"  ⚠ {tool_name} permissions extractor not available for this OS")

        # Drop empty projects so a serverless config doesn't surface a phantom row.
        projects_list = [
            {
                "path": path,
                "mcpServers": data.get("mcpServers", []),
                "rules": data.get("rules", []),
                "skills": data.get("skills", []),
            }
            for path, data in projects_dict.items()
            if not self._is_project_empty(data)
        ]

        logger.info(f"  ✓ Final project count: {len(projects_list)} project(s)")
        logger.info("=" * 70)

        result = {
            "name": tool.get("name"),
            "version": tool.get("version"),
            "install_path": tool.get("install_path"),
            # Config dir (~/.copilot); the downstream ownership gate keys on this to
            # attribute the row, since install_path is now the binary (outside any
            # home for a machine-global install).
            "_config_path": tool.get("_config_path"),
            "projects": projects_list,
        }
        if permissions_payload:
            result["permissions"] = permissions_payload
        return result

    def _set_canonical_vscode_copilot(self, tools: List[Dict]) -> None:
        """Pick the single VS Code Copilot row that should carry the shared
        skills. Prefer the Chat surface; fall back to the plain extension.
        Computed once from the full detected list so exactly ONE row is
        enriched (the IDE branch in process_single_tool reads this). None when
        neither is present."""
        detected_lower = {t.get("name", "").lower() for t in tools}
        for editor in (name.lower() for name in VSCODE_EDITOR_ROW_LABELS):
            for label in (f"github copilot chat ({editor})", f"github copilot ({editor})"):
                if label in detected_lower:
                    self._canonical_vscode_copilot = label
                    return
        self._canonical_vscode_copilot = None

    # -- Augment Code: memoized shared-config accessors -----------------------

    def _get_augment_rules(self) -> List[Dict]:
        """Return the shared Augment rules, memoized per scan ([] on failure)."""
        if self._augment_rules_cache is not _AUGMENT_CACHE_UNSET:
            return self._augment_rules_cache
        if self._augment_rules_extractor:
            try:
                self._augment_rules_cache = self._augment_rules_extractor.extract_all_augment_rules() or []
            except Exception as e:
                logger.warning(f"  Augment rules extraction failed: {e}")
                self._augment_rules_cache = []
        else:
            self._augment_rules_cache = []
        return self._augment_rules_cache

    def _get_augment_skills(self) -> Dict:
        """Return the shared Augment skills, memoized per scan ({} on failure)."""
        if self._augment_skills_cache is not _AUGMENT_CACHE_UNSET:
            return self._augment_skills_cache
        if self._augment_skills_extractor:
            try:
                self._augment_skills_cache = self._augment_skills_extractor.extract_all_skills() or {}
            except Exception as e:
                logger.warning(f"  Augment skills extraction failed: {e}")
                self._augment_skills_cache = {}
        else:
            self._augment_skills_cache = {}
        return self._augment_skills_cache

    def _get_augment_mcp(self) -> Optional[Dict]:
        """Return the shared Augment MCP config, memoized per scan (None on failure).

        ``None`` is a legitimate result (no MCP configured), so the guard checks
        the distinct UNSET sentinel — otherwise a cached ``None`` would re-trigger
        the full MCP walk on every call, defeating the once-per-scan memoization.
        """
        if self._augment_mcp_cache is not _AUGMENT_CACHE_UNSET:
            return self._augment_mcp_cache
        if self._augment_mcp_extractor:
            try:
                self._augment_mcp_cache = self._augment_mcp_extractor.extract_mcp_config()
            except Exception as e:
                logger.warning(f"  Augment MCP extraction failed: {e}")
                self._augment_mcp_cache = None
        else:
            self._augment_mcp_cache = None
        return self._augment_mcp_cache

    def _get_augment_settings(self) -> List[Dict]:
        """Return the shared Augment settings, memoized per scan ([] on failure)."""
        if self._augment_settings_cache is not _AUGMENT_CACHE_UNSET:
            return self._augment_settings_cache
        if self._augment_settings_extractor:
            try:
                self._augment_settings_cache = self._augment_settings_extractor.extract_settings() or []
            except Exception as e:
                logger.warning(f"  Augment settings extraction failed: {e}")
                self._augment_settings_cache = []
        else:
            self._augment_settings_cache = []
        return self._augment_settings_cache

    @staticmethod
    def _is_augment_surface(name_lower: str) -> bool:
        """True for an Augment surface name (Auggie CLI or an ``Augment (...)`` row)."""
        return name_lower == "auggie cli" or name_lower.startswith("augment (")

    @staticmethod
    def _pick_canonical_augment_name(names_lower: List[str]) -> Optional[str]:
        """Pick the canonical surface among ``names_lower`` (all sharing one config).

        Preference: Auggie CLI > Augment (VS Code) > first JetBrains row. None when
        the group is empty.
        """
        if "auggie cli" in names_lower:
            return "auggie cli"
        if "augment (vs code)" in names_lower:
            return "augment (vs code)"
        return next((n for n in names_lower if n.startswith("augment (")), None)

    def _set_canonical_augment_surface(self, tools: List[Dict]) -> None:
        """Pick the canonical Augment surface PER USER (keyed by ``_config_path``).

        Augment surfaces share one ``~/.augment`` config dir PER USER. Under a root
        multi-user scan, each user's surfaces carry that user's ``_config_path``, so
        the canonical pick must be computed per-config — otherwise a single global
        winner (e.g. user A's CLI) would leave a different user (B, VS Code only)
        with a bare row that drops B's config.

        Groups the Augment surfaces by ``_config_path`` and stores, per group, the
        best surface name (Auggie CLI > Augment (VS Code) > first JetBrains) in
        ``_canonical_augment_surface_by_config``. Missing/empty ``_config_path``
        groups under ``""``. Computed once per scan from the full detected list.
        """
        names_by_config: Dict[str, List[str]] = {}
        for tool in tools:
            name_lower = tool.get("name", "").lower()
            if not self._is_augment_surface(name_lower):
                continue
            cfg = tool.get("_config_path") or ""
            names_by_config.setdefault(cfg, []).append(name_lower)

        self._canonical_augment_surface_by_config = {
            cfg: chosen
            for cfg, names_lower in names_by_config.items()
            if (chosen := self._pick_canonical_augment_name(names_lower)) is not None
        }

    def _set_canonical_junie_surface(self, tools: List[Dict]) -> None:
        """Pick, per user's ``~/.junie``, the one Junie surface that carries the shared
        config. The CLI wins, else the first JetBrains surface. Keyed by
        ``_config_path`` so a root multi-user scan picks a winner for EACH user.
        """
        names_by_config: Dict[str, List[str]] = {}
        for tool in tools:
            name_lower = tool.get("name", "").lower()
            if not name_lower.startswith("junie"):
                continue
            names_by_config.setdefault(tool.get("_config_path") or "", []).append(name_lower)

        self._canonical_junie_surface_by_config = {
            cfg: next((n for n in names if n == "junie"), names[0])
            for cfg, names in names_by_config.items()
            if names
        }

    def _process_augment_tool(self, tool: Dict) -> Dict:
        """
        Process an Augment Code surface row.

        Augment ships three surfaces sharing one ``~/.augment`` config PER USER.
        Only the canonical surface for that user's ``_config_path``
        (``_canonical_augment_surface_by_config``) carries the shared
        MCP/rules/skills/permissions; the non-canonical surfaces emit a bare
        detection row (``projects=[]``, no permissions) so the surface still shows
        in inventory without duplicating config. Keying canonical status per
        ``_config_path`` means a root multi-user scan picks a winner for EACH user
        independently (so a VS Code-only user still carries their config).

        Returns a tool dict with ``name``, ``version``, ``install_path``,
        ``_config_path`` and ``projects``.
        """
        tool_name = _routing_name(tool)
        cfg = tool.get("_config_path") or ""

        result = {
            "name": tool.get("name"),
            "version": tool.get("version"),
            "install_path": tool.get("install_path"),
            "_config_path": tool.get("_config_path"),
        }
        if "ide" in tool:
            result["ide"] = tool["ide"]

        if tool_name != self._canonical_augment_surface_by_config.get(cfg):
            logger.info(f"  {tool.get('name')} is a non-canonical Augment surface; emitting bare row")
            result["projects"] = []
            return result

        projects_dict: Dict[str, Dict] = {}

        logger.info(f"  Extracting {tool.get('name')} MCP configs...")
        mcp_config = self._get_augment_mcp()
        if mcp_config and "projects" in mcp_config:
            for project in mcp_config["projects"]:
                project_path = project.get("path", "")
                if project_path:
                    bucket = projects_dict.setdefault(
                        project_path, {"mcpServers": [], "rules": [], "skills": []}
                    )
                    bucket["mcpServers"] = self._union_mcp_servers(
                        bucket.get("mcpServers", []), project.get("mcpServers", [])
                    )
            log_mcp_details(projects_dict, tool_name)

        logger.info(f"  Extracting {tool.get('name')} rules...")
        for rules_project in self._get_augment_rules():
            project_root = rules_project.get("project_root", "")
            rules = rules_project.get("rules", [])
            if project_root:
                bucket = projects_dict.setdefault(
                    project_root, {"mcpServers": [], "rules": [], "skills": []}
                )
                bucket["rules"] = self._deduplicate_project_items(rules)

        logger.info(f"  Extracting {tool.get('name')} skills...")
        skills_result = self._get_augment_skills()
        self._record_skills_result_metric(tool.get("name") or "Augment", skills_result)
        user_skills = skills_result.get("user_skills", [])
        project_skills = skills_result.get("project_skills", [])

        install_key = tool.get("_config_path") or tool.get("install_path") or str(Path.home())
        # User-scope skills key under the OWNING user's home (derived from each
        # skill's file_path), NOT this row's single install_key — so under a
        # root/all-users scan filter_tool_projects_by_user scopes each user's
        # skills to their own home (no cross-user leak). Falls back to
        # install_key when file_path is missing/unparseable (matches copilot).
        for skill in user_skills:
            skill_key = self._augment_skill_project_root(skill) or install_key
            bucket = projects_dict.setdefault(
                skill_key, {"mcpServers": [], "rules": [], "skills": []}
            )
            bucket.setdefault("skills", []).append(skill)

        for skills_project in project_skills:
            project_root = skills_project.get("project_root", "")
            skills = skills_project.get("skills", [])
            if not project_root:
                continue
            bucket = projects_dict.setdefault(
                project_root, {"mcpServers": [], "rules": [], "skills": []}
            )
            existing = bucket.setdefault("skills", [])
            existing.extend(skills)
            bucket["skills"] = self._deduplicate_project_items(existing)

        logger.info(f"  Extracting {tool.get('name')} permissions...")
        all_settings = self._get_augment_settings()
        config_dir = tool.get("_config_path") or tool.get("install_path", "")
        # Keep this row's USER-scope record (settings file directly under the
        # canonical ~/.augment) AND the MANAGED-scope record (fixed machine path
        # /etc/augment, attached to the canonical row — filter_tool_projects_by_user
        # preserves managed). The transform then selects highest precedence
        # (managed > user) for the effective policy. The extractor no longer emits
        # project/local scopes (they can't be surfaced in the tool-level blob).
        own = [
            s for s in all_settings
            if s.get("scope") == "managed"
            or (
                config_dir and s.get("settings_path")
                and Path(str(s["settings_path"])).parent == Path(config_dir)
            )
        ]
        permissions_payload = transform_settings_to_backend_format(own) if own else None

        projects_list = [
            {
                "path": path,
                "mcpServers": data.get("mcpServers", []),
                "rules": data.get("rules", []),
                "skills": data.get("skills", []),
            }
            for path, data in projects_dict.items()
            if not self._is_project_empty(data)
        ]

        logger.info(f"  ✓ Final project count: {len(projects_list)} project(s)")
        logger.info("=" * 70)

        result["projects"] = projects_list
        if permissions_payload:
            result["permissions"] = permissions_payload
        return result

    def process_single_tool(self, tool: Dict) -> Dict:
        """Discover a single tool, then normalise reported project paths at this
        one chokepoint that every tool routes through."""
        result = self._process_single_tool_raw(tool)
        if isinstance(result, dict):
            if "agent_group_id" in tool:
                result["agent_group_id"] = tool["agent_group_id"]
            # Decode first so hooks, found by on-disk path, join the existing project rows.
            _normalize_encoded_paths(result)
            self._merge_hooks_into_projects(tool, result)
            # Every skill extractor routes through here, so each SKILL.md skill gets its folder's other files.
            try:
                attach_skill_folders(result)
            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.warning(f"Could not collect skill folders for {tool.get('name')}: {e}")
        return result

    def _copilot_xcode_workspace_surfaces(self) -> Dict[str, Dict[str, List]]:
        """Workspace ``.github`` config Copilot for Xcode reads, per project root:
        ``copilot-instructions.md`` + ``instructions/*.instructions.md`` as ``rules``
        and ``prompts/*.prompt.md`` as ``skills`` (so the UI Skills section fills).

        Reuses the VS Code Copilot rules extractor's ``.github`` walk, then keeps only
        ``.github`` surfaces — dropping the ``.claude/rules`` and ``AGENTS.md`` that
        walk also collects but Xcode does not read.
        """
        result: Dict[str, Dict[str, List]] = {}
        extractor = self._github_copilot_rules_extractor
        if not extractor or not hasattr(extractor, "_extract_workspace_rules"):
            return result

        projects_by_root: Dict[str, List[Dict]] = {}
        extractor._extract_workspace_rules(Path("/"), projects_by_root)
        for project_root, entries in projects_by_root.items():
            for entry in entries:
                # Xcode reads only the per-project .github/** surfaces.
                if "/.github/" not in entry.get("file_path", ""):
                    continue
                bucket = "skills" if entry.get("file_name", "").endswith(".prompt.md") else "rules"
                result.setdefault(project_root, {"rules": [], "skills": []})[bucket].append(entry)
        return result

    def _process_copilot_xcode_tool(self, tool: Dict) -> Dict:
        """Copilot for Xcode: a detection row plus its surfaces — permissions, MCP
        servers, the global instruction, and per-project workspace rules + prompt
        skills — in the shapes the other Copilot rows use. Each surface is
        best-effort, so one failing never drops the others or the row."""
        tool_dict = {
            "name": tool.get("name"),
            "version": tool.get("version"),
            "install_path": tool.get("install_path"),
            "projects": [],
        }
        for key in ("platform", "is_installed", "detection_method", "is_running", "is_service"):
            if key in tool:
                tool_dict[key] = tool[key]

        extractor = self._copilot_xcode_settings_extractor
        if not extractor:
            return tool_dict

        logger.info("  Extracting Copilot for Xcode permissions...")
        try:
            by_user = extractor.extract_settings_by_user()
            if by_user:
                # Riskiest first. The per-user filter narrows this to each user's
                # own record; the head is what an unscoped report shows.
                tool_dict["_permissions_by_user"] = by_user
                tool_dict["permissions"] = by_user[0]
                logger.info("  ✓ Added permissions to Copilot for Xcode report")
            else:
                logger.info("  ℹ No Copilot for Xcode permissions found")
        except Exception as e:
            logger.error(f"Error extracting Copilot for Xcode permissions: {e}", exc_info=True)

        # MCP servers + global instructions ride projects[] keyed by owning user's
        # home, so filter_tool_projects_by_user attributes each user's own surface.
        projects_dict: Dict[str, Dict] = {}

        def _slot(path: str) -> Dict:
            return projects_dict.setdefault(path, {"mcpServers": [], "rules": [], "skills": []})

        logger.info("  Extracting Copilot for Xcode MCP servers...")
        try:
            for proj in extractor.extract_mcp_projects():
                _slot(proj["path"])["mcpServers"] = proj.get("mcpServers", [])
        except Exception as e:
            logger.error(f"Error extracting Copilot for Xcode MCP servers: {e}", exc_info=True)

        logger.info("  Extracting Copilot for Xcode instructions...")
        try:
            for proj in extractor.extract_rule_projects():
                _slot(proj["path"])["rules"].extend(proj.get("rules", []))
        except Exception as e:
            logger.error(f"Error extracting Copilot for Xcode instructions: {e}", exc_info=True)

        logger.info("  Extracting Copilot for Xcode workspace rules and skills...")
        try:
            for project_root, surfaces in self._copilot_xcode_workspace_surfaces().items():
                slot = _slot(project_root)
                slot["rules"].extend(surfaces["rules"])
                slot["skills"].extend(surfaces["skills"])
        except Exception as e:
            logger.error(f"Error extracting Copilot for Xcode workspace rules/skills: {e}", exc_info=True)

        if projects_dict:
            tool_dict["projects"] = [
                {"path": path, "mcpServers": data["mcpServers"],
                 "rules": data["rules"], "skills": data["skills"]}
                for path, data in projects_dict.items()
            ]

        return tool_dict

    def _process_single_tool_raw(self, tool: Dict) -> Dict:
        """
        Process a single tool: extract rules and MCP configs, then return tool data with projects.

        Args:
            tool: Tool info dict from detection

        Returns:
            Tool dict with projects populated
        """
        tool_name = _routing_name(tool)
        projects_dict = {}

        if tool_name == "openclaw":

            tool_dict = {
                "name": tool.get("name"),
                "version": tool.get("version"),
                "install_path": tool.get("install_path"),
                "projects": [],
            }

            for key in ("platform", "is_installed", "detection_method", "is_running", "is_service"):
                if key in tool:
                    tool_dict[key] = tool[key]

            return tool_dict

        # Exact-match BEFORE the "github copilot" substring branch below —
        # otherwise the substring check would swallow the CLI and route it
        # through the IDE Copilot path (rules + VS Code/JetBrains MCP).
        if tool_name == "github copilot cli":
            return self._process_copilot_cli_tool(tool)

        if tool_name == "github copilot app":
            return {
                "name": tool.get("name"),
                "version": tool.get("version"),
                "install_path": tool.get("install_path"),
                "projects": [],
            }

        # Exact-match: an unrecognised "(...)" suffix resolves to want_jetbrains below.
        if tool_name == "github copilot (visual studio)":
            return self._process_visual_studio_copilot_tool(tool)

        # Exact-match BEFORE the "github copilot" substring branch: Copilot for
        # Xcode has no VS Code settings.json — its permissions come from the
        # sandboxed app's auto-approval UserDefaults suites, read on its own path.
        if tool_name == "github copilot (xcode)":
            return self._process_copilot_xcode_tool(tool)

        # Augment Code surfaces (Auggie CLI / Augment (VS Code) / Augment (<IDE>)).
        # MUST come before the generic JetBrains ``_config_path`` fallback below —
        # Augment JetBrains rows carry ``_config_path`` and would otherwise route
        # to the JetBrains handler.
        if tool_name == "auggie cli" or tool_name.startswith("augment ("):
            return self._process_augment_tool(tool)

        if "github copilot" in tool_name:
            logger.info(f"  Extracting {tool_name} rules...")
            projects_dict = {}

            original_tool_name = tool.get("name", "")

            if self._github_copilot_rules_extractor:
                try:
                    rules_projects = self._github_copilot_rules_extractor.extract_all_github_copilot_rules(
                        tool_name=original_tool_name
                    )

                    for rules_project in rules_projects:
                        project_root = rules_project.get("project_root", "")
                        rules = rules_project.get("rules", [])

                        if project_root:
                            if project_root not in projects_dict:
                                projects_dict[project_root] = {
                                    "mcpServers": [],
                                    "rules": [],
                                    "skills": []
                                }
                            projects_dict[project_root]["rules"] = rules

                    if rules_projects:
                        logger.info(f"  ✓ Found {len(rules_projects)} project(s) with GitHub Copilot rules")
                        log_rules_details(projects_dict, tool_name)
                    else:
                        logger.info(f"  No GitHub Copilot rules found")
                except Exception as e:
                    logger.warning(f"  Error extracting {tool_name} rules: {e}")

            # Extract MCP configs for GitHub Copilot
            logger.info(f"  Extracting {tool_name} MCP configs...")
            if self._github_copilot_mcp_extractor:
                try:
                    mcp_config = self._github_copilot_mcp_extractor.extract_mcp_config(
                        tool_name=original_tool_name
                    )
                    if mcp_config and "projects" in mcp_config:
                        # Merge MCP configs into projects_dict
                        for project in mcp_config["projects"]:
                            project_path = project.get("path", "")
                            if project_path:
                                if project_path not in projects_dict:
                                    projects_dict[project_path] = {
                                        "mcpServers": [],
                                        "rules": [],
                                        "skills": []
                                    }
                                projects_dict[project_path]["mcpServers"] = project.get("mcpServers", [])

                        # Log MCP details
                        log_mcp_details(projects_dict, tool_name)
                    else:
                        logger.info(f"  No GitHub Copilot MCP configs found")
                except Exception as e:
                    logger.warning(f"  Error extracting {tool_name} MCP config: {e}")

            # SKILLS-ONLY enrichment for the canonical VS Code Copilot surface.
            # VS Code GitHub Copilot reads the SHARED ~/.copilot (+ project
            # .github/.claude/.agents) skills — the same set the CLI reports.
            # Attach them to exactly ONE VS Code row (the Chat row when present)
            # so a single surface carries skills with full sibling visibility.
            # Exclude JetBrains (carries an "ide" key) and the non-canonical VS
            # Code row. This is extraction-only: it cannot re-introduce the #164
            # CLI false positive (detection is untouched; skills only ride here
            # when a VS Code Copilot surface was ALREADY detected).
            is_canonical_vscode = (
                "ide" not in tool
                and tool_name == self._canonical_vscode_copilot
            )
            if is_canonical_vscode:
                logger.info(f"  Attaching shared Copilot skills to {tool_name}...")
                skills_result = self._get_copilot_cli_skills()
                self._record_skills_result_metric(tool_name, skills_result)

                # Project-scope skills land under their absolute repo root, so
                # the per-user project filter scopes them correctly.
                for skills_project in skills_result.get("project_skills", []):
                    project_root = skills_project.get("project_root", "")
                    skills = skills_project.get("skills", [])
                    if not project_root:
                        continue
                    if project_root not in projects_dict:
                        projects_dict[project_root] = {"mcpServers": [], "rules": [], "skills": []}
                    existing = projects_dict[project_root].setdefault("skills", [])
                    existing.extend(skills)
                    projects_dict[project_root]["skills"] = self._deduplicate_project_items(existing)

                # User-scope skills key under the OWNING user's home (derived from
                # each skill's file_path), NOT this row's install_path — so under
                # a root/all-users scan filter_tool_projects_by_user scopes each
                # user's skills to their own home (no cross-user leak).
                for skill in skills_result.get("user_skills", []):
                    owner_home = self._copilot_skill_owner_home(skill)
                    if owner_home not in projects_dict:
                        projects_dict[owner_home] = {"mcpServers": [], "rules": [], "skills": []}
                    existing = projects_dict[owner_home].setdefault("skills", [])
                    existing.append(skill)
                    projects_dict[owner_home]["skills"] = self._deduplicate_project_items(existing)

            # Convert projects_dict back to list format for tool_dict
            projects_list = [
                {
                    "path": path,
                    "mcpServers": data.get("mcpServers", []),
                    "rules": data.get("rules", []),
                    "skills": data.get("skills", [])
                }
                for path, data in projects_dict.items()
            ]

            tool_dict = {
                "name": tool.get("name"),  # Keep original name (e.g., "GitHub Copilot VS Code")
                "version": tool.get("version"),
                "install_path": tool.get("install_path"),
                "projects": projects_list,
            }

            # Canonical row only, mirroring the skills attachment above, so a
            # multi-row install reports one permission record.
            # Permissions come from the editor's own settings.json, so only a
            # stock VS Code row may carry them; shared ~/.copilot skills above
            # are editor-independent and stay on whichever row is canonical.
            if (is_canonical_vscode and tool_name.endswith("(vs code)")
                    and self._github_copilot_settings_extractor):
                logger.info(f"  Extracting {tool_name} permissions...")
                try:
                    by_user = self._github_copilot_settings_extractor.extract_settings_by_user()
                    if by_user:
                        # Riskiest first. The per-user filter narrows this to each
                        # user's own record; the head is what an unscoped report shows.
                        tool_dict["_permissions_by_user"] = by_user
                        tool_dict["permissions"] = by_user[0]
                        logger.info(f"  ✓ Added permissions to {tool_name} report")
                    else:
                        logger.info("  ℹ No Copilot permissions found")
                except Exception as e:
                    logger.error(f"Error extracting {tool_name} permissions: {e}", exc_info=True)

            return tool_dict

        # Process tools using helper methods to reduce duplication
        if tool_name == "cursor":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._cursor_rules_extractor,
                self._cursor_mcp_extractor,
                self.extract_all_cursor_rules
            )

            # Extract Cursor plugins — after rules/MCP but before skills,
            # so cursor_plugin_lookup is available for skill provenance tagging.
            # When running as root (MDM agents), scan all users' plugin dirs.
            logger.info(f"  Extracting {tool_name} plugins...")
            try:
                cursor_plugins = []
                cursor_plugins_dirs = [Path.home() / ".cursor" / "plugins"]

                if self.system == "Darwin":
                    try:
                        for username in get_all_users_macos():
                            user_plugins = Path(f"/Users/{username}") / ".cursor" / "plugins"
                            if user_plugins.exists() and user_plugins not in cursor_plugins_dirs:
                                cursor_plugins_dirs.append(user_plugins)
                    except Exception:
                        pass
                elif self.system == "Linux":
                    try:
                        for username in get_all_users_linux():
                            # `root` user's home is /root, not /home/root.
                            user_home = linux_home_for_user(username)
                            user_plugins = user_home / ".cursor" / "plugins"
                            if user_plugins.exists() and user_plugins not in cursor_plugins_dirs:
                                cursor_plugins_dirs.append(user_plugins)
                    except Exception:
                        pass
                elif self.system == "Windows":
                    try:
                        for home in windows_user_homes().values():
                            user_plugins = home / ".cursor" / "plugins"
                            if user_plugins.exists() and user_plugins not in cursor_plugins_dirs:
                                cursor_plugins_dirs.append(user_plugins)
                    except Exception:
                        pass

                # (owner home, plugins) per <home>/.cursor/plugins dir, so plugin
                # skills are filed under their owner, not Path.home().
                cursor_plugin_groups = []
                for cursor_plugins_dir in cursor_plugins_dirs:
                    user_plugins = extract_cursor_plugins(cursor_plugins_dir)
                    cursor_plugins.extend(user_plugins)
                    if user_plugins and self._owns_plugins_dir(cursor_plugins_dir):
                        cursor_plugin_groups.append((str(cursor_plugins_dir.parent.parent), user_plugins))

                cursor_plugin_lookup = build_plugin_install_path_lookup(cursor_plugins) if cursor_plugins else {}
                if cursor_plugins:
                    tool["plugins"] = cursor_plugins
                    tool["_plugins_by_owner"] = cursor_plugin_groups
                    logger.info(f"  ✓ Found {len(cursor_plugins)} Cursor plugin(s)")
                else:
                    logger.info("  ℹ No Cursor plugins found")
            except Exception as e:
                logger.debug(f"Error extracting {tool_name} plugins: {e}")
                cursor_plugins = []
                cursor_plugin_groups = []
                cursor_plugin_lookup = {}

            logger.info(f"  Extracting {tool_name} settings...")
            if self._cursor_settings_extractor:
                try:
                    settings_by_user = self._cursor_settings_extractor.extract_settings_by_user()
                    if settings_by_user:
                        logger.info(f"  ✓ Found Cursor settings")
                        tool["_settings"] = settings_by_user[0]
                        tool["_all_settings"] = settings_by_user
                    else:
                        logger.info("  ℹ No Cursor settings found")
                except Exception as e:
                    logger.error(f"Error extracting {tool_name} settings: {e}", exc_info=True)
            else:
                logger.warning(f"  ⚠ {tool_name} settings extractor not available for this OS")

            # Extract Cursor skills
            logger.info(f"  Extracting {tool_name} skills...")
            if self._cursor_skills_extractor:
                try:
                    skills_result = self.extract_all_cursor_skills(plugin_lookup=cursor_plugin_lookup)
                    self._record_skills_result_metric("Cursor", skills_result)
                    user_skills = skills_result.get("user_skills", []) if skills_result else []
                    project_skills = skills_result.get("project_skills", []) if skills_result else []

                    # Add user-level skills grouped by their project_path (user's home)
                    if user_skills:
                        logger.info(f"  ✓ Found {len(user_skills)} user-level Cursor skill(s)")
                        for skill in user_skills:
                            user_home = skill.get("project_path") or str(Path.home())
                            if user_home not in projects_dict:
                                projects_dict[user_home] = {
                                    "path": user_home,
                                    "rules": [],
                                    "skills": [],
                                    "mcpServers": []
                                }
                            if "skills" not in projects_dict[user_home]:
                                projects_dict[user_home]["skills"] = []
                            projects_dict[user_home]["skills"].append(skill)

                    # Merge project-level skills into projects_dict
                    if project_skills:
                        num_skills_projects = len(project_skills)
                        total_skills = sum(len(project.get("skills", [])) for project in project_skills)
                        logger.info(f"  ✓ Found {num_skills_projects} project(s) with {total_skills} project-level Cursor skill(s)")
                        self._merge_skills_into_projects(project_skills, projects_dict)

                    if not user_skills and not project_skills:
                        logger.info("  ℹ No Cursor skills found")
                except Exception as e:
                    logger.error(f"Error extracting {tool_name} skills: {e}", exc_info=True)
            else:
                logger.warning(f"  ⚠ {tool_name} skills extractor not available for this OS")

            # Extract skills bundled inside Cursor plugins
            if cursor_plugin_groups:
                try:
                    count = self._merge_plugin_skills_by_owner(cursor_plugin_groups, projects_dict)
                    if count:
                        logger.info(f"  ✓ Found {count} Cursor plugin-bundled skill(s)")
                except Exception as e:
                    logger.debug(f"Error extracting Cursor plugin-bundled skills: {e}")

        elif tool_name == "claude code":
            projects_dict = self._process_claude_code_tool(tool)

        elif tool_name == "claude cowork":
            logger.info("")
            logger.info("=" * 70)
            logger.info(f"Processing: {tool.get('name', 'Claude Cowork')}")
            logger.info("=" * 70)
            # Shared path: each skill is keyed under its owner's home (its
            # project_path), so a root/all-users scan keeps every user's skills.
            self._extract_and_merge_tool_skills(
                "Claude Cowork", self._cowork_skills_extractor, self.extract_all_cowork_skills, projects_dict
            )
            self._merge_desktop_surface_claudeai_connectors(projects_dict)

        elif tool_name == "windsurf":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._windsurf_rules_extractor,
                self._windsurf_mcp_extractor,
                self.extract_all_windsurf_rules,
                skills_extractor=self._windsurf_skills_extractor,
                extract_skills_func=self.extract_all_windsurf_skills,
            )

        elif tool_name == "replit":
            # Replit exposes only Agent Skills (project-scope .agents/skills); no rules/MCP.
            self._extract_and_merge_tool_skills(
                "Replit", self._replit_skills_extractor, self.extract_all_replit_skills, projects_dict
            )

        elif tool_name.startswith("roo code"):
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._roo_rules_extractor,
                self._roo_mcp_extractor,
                self.extract_all_roo_rules,
                skills_extractor=self._roo_skills_extractor,
                extract_skills_func=self.extract_all_roo_skills,
            )
        
        elif tool_name.startswith("cline"):
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._cline_rules_extractor,
                self._cline_mcp_extractor,
                lambda: self._cline_rules_extractor.extract_all_cline_rules() if self._cline_rules_extractor else []
            )

            # Extract Cline skills
            logger.info(f"  Extracting {tool_name} skills...")
            if self._cline_skills_extractor:
                try:
                    skills_result = self.extract_all_cline_skills()
                    self._record_skills_result_metric("Cline", skills_result)
                    user_skills = skills_result.get("user_skills", []) if skills_result else []
                    project_skills = skills_result.get("project_skills", []) if skills_result else []

                    if user_skills:
                        logger.info(f"  ✓ Found {len(user_skills)} user-level Cline skill(s)")
                        for skill in user_skills:
                            user_home = skill.get("project_path") or str(Path.home())
                            if user_home not in projects_dict:
                                projects_dict[user_home] = {
                                    "path": user_home,
                                    "rules": [],
                                    "skills": [],
                                    "mcpServers": []
                                }
                            if "skills" not in projects_dict[user_home]:
                                projects_dict[user_home]["skills"] = []
                            projects_dict[user_home]["skills"].append(skill)

                    if project_skills:
                        num_skills_projects = len(project_skills)
                        total_skills = sum(len(project.get("skills", [])) for project in project_skills)
                        logger.info(f"  ✓ Found {num_skills_projects} project(s) with {total_skills} project-level Cline skill(s)")
                        self._merge_skills_into_projects(project_skills, projects_dict)

                    if not user_skills and not project_skills:
                        logger.info("  ℹ No Cline skills found")
                except Exception as e:
                    logger.error(f"Error extracting {tool_name} skills: {e}", exc_info=True)
            else:
                logger.warning(f"  ⚠ {tool_name} skills extractor not available for this OS")

        elif tool_name == "claude desktop":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                None,
                self._claude_desktop_mcp_extractor,
                list
            )
            self._merge_desktop_surface_claudeai_connectors(projects_dict)

        elif tool_name == "antigravity":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._antigravity_rules_extractor,
                self._antigravity_mcp_extractor,
                self.extract_all_antigravity_rules
            )
        
        elif tool_name.replace(" ", "").lower() == "kilocode":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._kilocode_rules_extractor,
                self._kilocode_mcp_extractor,
                self.extract_all_kilocode_rules,
                skills_extractor=self._kilocode_skills_extractor,
                extract_skills_func=self.extract_all_kilocode_skills,
            )
        
        elif tool_name.replace(" ", "").lower() == "geminicli":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._gemini_cli_rules_extractor,
                self._gemini_cli_mcp_extractor,
                self.extract_all_gemini_cli_rules,
                skills_extractor=self._gemini_cli_skills_extractor,
                extract_skills_func=self.extract_all_gemini_cli_skills,
            )
        
        elif tool_name.replace(" ", "").lower() == "codex":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._codex_rules_extractor,
                self._codex_mcp_extractor,
                self.extract_all_codex_rules,
                skills_extractor=self._codex_skills_extractor,
                extract_skills_func=self.extract_all_codex_skills,
            )
        
        elif tool_name.replace(" ", "").lower() == "opencode":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._opencode_rules_extractor,
                self._opencode_mcp_extractor,
                self.extract_all_opencode_rules,
                skills_extractor=self._opencode_skills_extractor,
                extract_skills_func=self.extract_all_opencode_skills,
            )

        elif tool_name.replace(" ", "").lower() == "picodingagent":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._pi_rules_extractor,
                None,
                self.extract_all_pi_rules,
            )

        elif tool_name == "zed":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._zed_rules_extractor,
                None,
                self.extract_all_zed_rules,
            )

        elif tool_name == "grok bot":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._grok_bot_rules_extractor,
                None,
                self.extract_all_grok_bot_rules,
            )

        elif tool_name == "muse code":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._muse_code_rules_extractor,
                self._muse_code_mcp_extractor,
                self.extract_all_muse_code_rules,
                skills_extractor=self._muse_code_skills_extractor,
                extract_skills_func=self.extract_all_muse_code_skills,
            )

        elif tool_name.lower().startswith("junie"):
            if tool_name.lower() != self._canonical_junie_surface_by_config.get(
                tool.get("_config_path") or ""
            ):
                logger.info(f"  {tool.get('name')} is a non-canonical Junie surface; emitting bare row")
                projects_dict = {}
            else:
                projects_dict = self._process_tool_with_rules_and_mcp(
                    tool,
                    self._junie_rules_extractor,
                    self._junie_mcp_extractor,
                    self.extract_all_junie_rules,
                    skills_extractor=self._junie_skills_extractor,
                    extract_skills_func=self.extract_all_junie_skills,
                )

        elif _is_grok_cli(tool):
            # Two config roots, so both sets of extractors run: the Cursor CLI's
            # for the files this one reads through ``[compat.cursor]``, its own
            # for ``<grok home>/config.toml`` on top. It is not a rebrand of the
            # Cursor CLI, so Cursor's own posture is left out -- the plan belongs
            # to an account a fresh install does not have.
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._cursor_cli_rules_extractor,
                self._cursor_cli_mcp_extractor,
                self.extract_all_cursor_cli_rules,
            )
            self._merge_grok_cli_native_mcp(projects_dict)
            self._merge_grok_cli_native_rules(projects_dict)
            self._merge_grok_cli_native_project_rules(projects_dict)

        elif tool_name.lower() == "cursor cli":
            projects_dict = self._process_tool_with_rules_and_mcp(
                tool,
                self._cursor_cli_rules_extractor,
                self._cursor_cli_mcp_extractor,
                self.extract_all_cursor_cli_rules
            )

            logger.info(f"  Extracting {tool_name} settings...")
            if self._cursor_cli_settings_extractor:
                try:
                    settings = self._cursor_cli_settings_extractor.extract_settings()
                    if settings:
                        logger.info(f"  ✓ Found {len(settings)} Cursor CLI settings file(s)")
                        tool["_settings"] = settings
                        log_settings_details(settings, tool_name)
                    else:
                        logger.info("  ℹ No Cursor CLI settings found")
                except Exception as e:
                    logger.error(f"Error extracting {tool_name} settings: {e}", exc_info=True)
            else:
                logger.warning(f"  ⚠ {tool_name} settings extractor not available for this OS")

        # Check if this is a JetBrains IDE (has _ide_folder or _config_path)
        elif "_ide_folder" in tool or "_config_path" in tool:
            projects_dict = self._process_jetbrains_tool(tool)

        # Deduplicate rules and skills within each project by file_path
        for project in projects_dict.values():
            if "rules" in project:
                project["rules"] = self._deduplicate_project_items(project["rules"])
            if "skills" in project:
                project["skills"] = self._deduplicate_project_items(project["skills"])

        # Filter out empty projects (no mcpServers and no rules)
        total_projects_before_filter = len(projects_dict)
        filtered_projects = [
            project for project in projects_dict.values() 
            if not self._is_project_empty(project)
        ]
        filtered_count = total_projects_before_filter - len(filtered_projects)
        if filtered_count > 0:
            logger.info(f"  ⚠ Filtered out {filtered_count} empty project(s) (no rules and no MCP servers)")
        logger.info(f"  ✓ Final project count: {len(filtered_projects)} project(s)")
        logger.info("=" * 70)
        
        tool_dict = {
            "name": tool.get("name"),
            "version": tool.get("version"),
            "install_path": tool.get("install_path"),
            "projects": filtered_projects
        }

        if "plan" in tool:
            tool_dict["plan"] = tool["plan"]

        if "plugins" in tool:
            tool_dict["plugins"] = tool["plugins"]
            logger.info(f"  ✓ Added {len(tool['plugins'])} plugin(s) to {tool_name} report")

        if "_plugins_by_owner" in tool:
            tool_dict["_plugins_by_owner"] = tool["_plugins_by_owner"]

        if "_ide_folder" in tool:
            tool_dict["_ide_folder"] = tool["_ide_folder"]
        if "_config_path" in tool:
            tool_dict["_config_path"] = tool["_config_path"]

        detail_logger.info(f"  Checking for settings in tool dict for {tool_name}...")
        detail_logger.info(f"  Tool dict keys: {list(tool.keys())}")

        if "_settings" in tool:
            try:
                if tool_name == "cursor":
                    permissions = tool["_settings"]
                    logger.info(f"  ✓ Found Cursor settings (backend-ready format)")
                elif tool_name == "cursor cli":
                    # Cursor CLI settings are already in backend format (allow_rules, deny_rules at top level)
                    settings_list = tool["_settings"]
                    if settings_list:
                        # Use the first (highest precedence) settings file
                        permissions = settings_list[0] if isinstance(settings_list, list) else settings_list
                        logger.info(f"  ✓ Found Cursor CLI settings (backend-ready format)")
                    else:
                        permissions = None
                else:
                    settings_list = tool["_settings"]
                    detail_logger.info(f"  ✓ Found _settings in tool dict, count: {len(settings_list) if settings_list else 0}")
                    permissions = transform_settings_to_backend_format(settings_list)

                if permissions:
                    tool_dict["permissions"] = permissions
                    tool_dict["_all_settings"] = tool.get("_all_settings", tool["_settings"])
                    logger.info(f"  ✓ Added permissions to {tool_name} report")
                    detail_logger.info(f"  Permissions keys: {list(permissions.keys())}")
                else:
                    logger.warning(f"  ⚠ Permissions transformation returned None for {tool_name}")
                    logger.warning(f"  Settings that were passed: {tool['_settings']}")
            except Exception as e:
                logger.error(f"Error transforming permissions for {tool_name}: {e}", exc_info=True)
        else:
            logger.debug(f"  ℹ No _settings found in tool dict for {tool_name}")
        
        return tool_dict

    def generate_single_tool_report(self, tool: Dict, device_id: str, home_user: str, system_user: Optional[str] = None, run_id: Optional[str] = None) -> Dict:
        """
        Generate a report for a single tool with user and device info.

        Args:
            tool: Tool dict with projects populated
            device_id: Device identifier
            home_user: Home directory username (the user whose data is being processed)
            system_user: Optional system user. If None, the key is omitted.
            run_id: Optional UUID for this scan run (for scan status tracking)

        Returns:
            Report dictionary with single tool
        """
        # Filter out internal keys (starting with _) before sending to backend
        tool_for_report = {k: v for k, v in tool.items() if not k.startswith('_')}

        report = {
            "home_user": home_user,
            "device_discovery_id": device_id,
            "is_container": in_container(),
            "tools": [tool_for_report]
        }

        if system_user:
            report["system_user"] = system_user

        if run_id:
            report["run_id"] = run_id

        return report

    def generate_report(self) -> Dict:
        """
        Generate complete discovery report with tool detection and rules extraction.
        NOTE: This method is kept for backward compatibility but processes tools individually.
        
        Returns:
            Dictionary with user info, device data, and tools (with nested projects)
        """
        device_id = self.get_device_id()
        user_info = get_user_info()
        tools = self.detect_all_tools()
        self._set_canonical_vscode_copilot(tools)
        self._set_canonical_augment_surface(tools)
        self._set_canonical_junie_surface(tools)

        tools_with_projects = []
        for tool in tools:
            tool_with_projects = self.process_single_tool(tool)
            tools_with_projects.append(tool_with_projects)

        return {
            "system_user": user_info,
            "device_discovery_id": device_id,
            "tools": tools_with_projects
        }


def _report_identity(report) -> Optional[tuple]:
    """The (home_user, tool) a single-tool report describes, or None if it is not one."""
    tools = report.get("tools") if isinstance(report, dict) else None
    if not isinstance(tools, list) or len(tools) != 1 or not isinstance(tools[0], dict):
        return None
    return (report.get("home_user"), tools[0].get("name"))


def _drop_superseded(queued: List[Dict], reported_pairs: set) -> List[Dict]:
    """Queued reports for pairs no fresher report has gone out for. Sending one
    behind a fresher report would overwrite it."""
    return [r for r in queued if _report_identity(r) not in reported_pairs]


def _drain_budget_seconds(run_timeout: Optional[int], elapsed: float) -> float:
    """Seconds the queue drain may spend: its own ceiling, and never more than half
    of what the run has left, since detecting tools is what the run is for."""
    if not run_timeout or run_timeout <= 0:
        return float(DRAIN_BUDGET_SECONDS)
    return max(0.0, min(float(DRAIN_BUDGET_SECONDS), (run_timeout - elapsed) / 2))


def _report_scan_skipped(args, sentry_ctx: Dict) -> None:
    """Record a run the lock turned away under its own run_id, so the backend
    sees a skipped scan rather than none. Best-effort and bounded: it never
    changes the exit code."""
    try:
        system = platform.system()
        extractor = DeviceIdExtractorFactory.create(system)
        # Linux may have to make the id; only the lock holder does, so a first run is never split in two.
        device_id = extractor.extract_device_id(create=False) if system == "Linux" else extractor.extract_device_id()
        if not device_id:
            logger.debug("Skipped scan not reported: this device has no id yet")
            return
        # This run is redundant (another holds the lock), so a failed send must not page Sentry every run.
        with sentry_silenced():
            send_scan_event(
                args.domain, args.api_key, device_id, str(uuid.uuid4()), "skipped",
                args.app_name, sentry_context=sentry_ctx, reason=SCAN_SKIPPED_REASON,
                deadline=time.monotonic() + SCAN_EVENT_SEND_SECONDS,
            )
    except Exception as e:
        logger.debug(f"Could not report the skipped scan: {e}")


def _start_scan_heartbeat(send_in_progress: Callable[[float], object]) -> Tuple[threading.Event, threading.Thread]:
    """Call send_in_progress(deadline) every SCAN_HEARTBEAT_INTERVAL_SECONDS on a
    daemon thread until the returned Event is set. A failed send is ignored."""
    stop = threading.Event()

    def _beat() -> None:
        # A failed beat is only logged: report_to_sentry is not thread-safe.
        silence_sentry_on_this_thread()
        while not stop.wait(SCAN_HEARTBEAT_INTERVAL_SECONDS):
            if stop.is_set():  # the scan ended as this wait timed out: its outcome must be the last event
                break
            try:
                send_in_progress(time.monotonic() + SCAN_EVENT_SEND_SECONDS)
            except Exception as e:
                logger.debug(f"Scan heartbeat failed: {e}")

    thread = threading.Thread(target=_beat, daemon=True, name="scan-heartbeat")
    thread.start()
    return stop, thread


def _stop_scan_heartbeat(heartbeat: Optional[Tuple[threading.Event, threading.Thread]],
                         wait: bool = True) -> None:
    """Stop the heartbeat. With ``wait``, also give a send already on the wire up
    to SCAN_EVENT_SEND_SECONDS to finish first. Best-effort ordering only: an
    in_progress that lands after the outcome just refreshes last_heartbeat on
    the backend and never changes the scan's status."""
    if heartbeat is None:
        return
    stop, thread = heartbeat
    stop.set()
    if wait and thread is not threading.current_thread():
        thread.join(timeout=SCAN_EVENT_SEND_SECONDS)


def _windows_peak_rss_mb() -> Optional[float]:
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.K32GetProcessMemoryInfo.argtypes = (
        wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD)
    kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
    counters = PROCESS_MEMORY_COUNTERS()
    counters.cb = ctypes.sizeof(PROCESS_MEMORY_COUNTERS)
    if not kernel32.K32GetProcessMemoryInfo(
            kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return round(counters.PeakWorkingSetSize / (1024 * 1024), 1)


def _process_usage() -> Dict[str, Optional[float]]:
    usage: Dict[str, Optional[float]] = {
        "total_cpu_ms": None, "children_cpu_ms": None, "peak_rss_mb": None,
    }
    try:
        usage["total_cpu_ms"] = round(time.process_time() * 1000)
        if platform.system() == "Windows":
            usage["peak_rss_mb"] = _windows_peak_rss_mb()
        else:
            import resource
            children = resource.getrusage(resource.RUSAGE_CHILDREN)
            usage["children_cpu_ms"] = round((children.ru_utime + children.ru_stime) * 1000)
            # ru_maxrss is bytes on macOS but KiB on Linux.
            rss_unit = 1024 * 1024 if sys.platform == "darwin" else 1024
            usage["peak_rss_mb"] = round(
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / rss_unit, 1)
    except Exception as e:
        logger.debug(f"Collecting process usage failed: {e}")
    return usage


def main():
    """Main entry point for the script."""
    parser = argparse.ArgumentParser(description='AI Tools Discovery Script')
    parser.add_argument('--api-key', type=str, help='API key for authentication and report submission (or set UNBOUND_API_KEY env)')
    parser.add_argument('--domain', type=str, help='Domain of the backend to send the report to')
    parser.add_argument('--app_name', type=str, help='Application name (e.g., JumpCloud)')
    # Deprecated and ignored: the scan authenticates with --api-key. Kept so a
    # stale MDM policy or cron that still passes it is not rejected outright.
    parser.add_argument('--discovery-key', type=str, help=argparse.SUPPRESS)
    parser.add_argument(
        '--timeout', type=int, default=DEFAULT_RUN_TIMEOUT_SECONDS,
        help='Self-imposed run timeout in seconds (default: %(default)s). On '
             'expiry the run is reported as failed, the lock is released, and the '
             'process exits non-zero so a parent never has to force-kill it. '
             'Pass <=0 to disable.',
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        '--dump',
        action='store_true',
        help='Show ALL detail logs: per-file rule/MCP/settings boxes, '
             'per-project merge/add lines, internal diagnostics, the per-tool '
             'Report Summary box, and transport lines (Sending / ✓ sent). '
             'Default output is concise (headlines, per-tool totals, warnings, '
             'errors). For the JSON sent to the backend, use --payload.',
    )
    verbosity.add_argument(
        '--payload',
        action='store_true',
        help='Print only the per-tool JSON payload(s) as raw output; mute every '
             'other INFO log (errors/warnings still pass through).',
    )
    args = parser.parse_args()

    if args.payload:
        logging.getLogger().setLevel(logging.WARNING)
        payload_logger.setLevel(logging.INFO)
    elif not args.dump:
        # Concise is the DEFAULT; --dump restores full detail. Quiet the
        # per-file rule/MCP/settings sub-boxes (logging_helpers)...
        try:
            from scripts.coding_discovery_tools import logging_helpers as _lh
        except ImportError:
            from . import logging_helpers as _lh
        logging.getLogger(_lh.__name__).setLevel(logging.WARNING)
        # ...plus the per-item merge/add lines and internal dict diagnostics.
        # Roll-up totals and headlines stay on `logger`.
        detail_logger.setLevel(logging.WARNING)
    # Hook-triggered invocations pass the api_key via env so it never appears
    # in argv / /proc/<pid>/cmdline. CLI --api-key remains supported for MDM
    # and direct-script usage.
    if not args.api_key:
        args.api_key = os.environ.get("UNBOUND_API_KEY") or ""

    if not args.api_key or not args.domain:
        print("Error: --api-key (or UNBOUND_API_KEY env) and --domain are required")
        print("Please provide an API key and domain: python ai_tools_discovery.py --api-key YOUR_API_KEY --domain YOUR_DOMAIN")
        sys.exit(1)

    # Discovery supports macOS, Windows, and Linux. Exit cleanly on any other
    # platform (e.g. *BSD, AIX) before detector init, which would otherwise
    # raise and page Sentry on every run.
    current_platform = platform.system()
    if current_platform not in ("Darwin", "Windows", "Linux"):
        print(
            f"AI tool discovery is not supported on {current_platform}. "
            "The Unbound CLI works normally; skipping the discovery scan.",
            file=sys.stderr,
        )
        sys.exit(3)

    # Build Sentry context that persists for the whole run
    sentry_ctx = {
        "domain": args.domain,
        "app_name": args.app_name or "",
    }
    # Reaches call sites that can't pass it, e.g. the detect loop inside the detector.
    set_sentry_run_context(sentry_ctx)

    # Initialize variables before try block to avoid NameError in exception handler
    device_id = None
    run_id = None

    # Client-side timing metrics, forwarded to backend once at end of run.
    # Backend (webapp.services.discovery_metrics_service) emits each step as a
    # `discovery.step.<name>` distribution; names outside its ALLOWED_STEP_NAMES
    # allowlist are emitted as `unknown_step`, so a new step needs a backend change.
    # Each step is tagged with a phase (detect|process|send|queue) so Sentry can
    # group leaves into broader buckets via the `phase` attribute.
    t_start = time.monotonic()
    step_durations_ms: Dict[str, float] = {}
    step_cpu_ms: Dict[str, float] = {}
    step_phases: Dict[str, str] = {}

    @contextmanager
    def time_step(name: str, phase: str) -> Iterator[None]:
        _t = time.monotonic()
        _cpu = time.process_time()
        try:
            yield
        finally:
            step_durations_ms[name] = (
                step_durations_ms.get(name, 0.0) + (time.monotonic() - _t) * 1000.0
            )
            step_cpu_ms[name] = (
                step_cpu_ms.get(name, 0.0) + (time.process_time() - _cpu) * 1000.0
            )
            step_phases[name] = phase

    # Acquire single-flight lock. Another discovery process running means we exit
    # 0 — hook fire was redundant — after recording the skip, so the backend and
    # setup (which reads the stdout line) can tell it from a run that never came.
    # Heartbeat thread keeps the lock mtime fresh so other hooks can detect a
    # zombie (>STALE_LOCK_SECONDS without a tick).
    _lock_status = discovery_cache.acquire_lock()
    nscurl_transport.start_with(discovery_cache.nscurl_enabled())
    if _lock_status == "contended":
        logger.info("Another discovery process is running (lock held); exiting.")
        print(f"Scan skipped: {SCAN_SKIPPED_REASON}", flush=True)
        _report_scan_skipped(args, sentry_ctx)
        sys.exit(0)
    _have_lock = (_lock_status == "acquired")
    # Lock is best-effort: if the state dir is unwritable, run lock-less rather than skip the scan.
    if _lock_status == "setup_failed":
        logger.error(
            "Discovery preflight failed: cannot create lock/cache dir "
            f"({discovery_cache.UNBOUND_DIR}); continuing without lock."
        )
        try:
            _ctx = dict(sentry_ctx)
            _ctx.update({
                "phase": "acquire_lock",
                "home": os.environ.get("HOME") or os.path.expanduser("~"),
                "unbound_dir": str(discovery_cache.UNBOUND_DIR),
                "lock_error": discovery_cache.last_lock_error or "",
            })
            if hasattr(os, "getuid"):
                _ctx["uid"] = os.getuid()
            report_to_sentry(
                OSError("discovery lock setup failed (continuing lock-less)"),
                context=_ctx,
                level="warning",
            )
        except Exception:
            pass
    _heartbeat_stop = None
    # The in_progress re-sender (stop Event, thread), once the scan has started.
    _scan_heartbeat: List = [None]

    # --- Self-timeout + termination cleanup (WEB-4755) ---
    # Discovery owns its deadline so it can release its lock and report the run
    # as failed BEFORE the parent onboard/setup force-kills it. Without this, a
    # SIGKILL on the parent's timeout left a fresh-mtime lock that blocked the
    # next run for the full stale-lock window and never reported the failure.
    # These run from a watchdog THREAD (timeout) AND the main thread (signal /
    # normal except), so they use plain list flags rather than a Lock: a Lock
    # acquired on the main thread would deadlock if a signal re-entered it on the
    # same thread, and the only downside of a flag race is a harmless double-send
    # of one idempotent "failed" event.
    _cleanup_done = [False]
    _finished = [False]
    # Set while the abort path is running, so a second termination request can
    # tell cleanup-in-progress from cleanup-stalled. Guarded because the watchdog
    # thread and a main-thread signal handler can reach it at once, and two
    # aborts arming would leave the first bound with nobody holding it.
    _aborting = [False]
    _abort_entry = threading.Lock()
    # Whether the bound really armed. Dropping a repeat request is only safe
    # while something else is guaranteeing the exit.
    _bound_holds = [False]
    # The thread already telling the backend this run failed, if any.
    _failure_report: List = [None]
    # Set just before the completed event goes out: from then on the backend
    # may already hold this run's outcome.
    _completed_attempted = [False]
    _metrics_sent = [False]
    completed_outcome: Dict = {}
    # The real-human-or-None audit identity, captured once below via
    # resolve_system_user(). Initialized here so the failure closures can pass it
    # safely even if they fire before capture (in which case it is still None).
    system_user = None
    system_user_kind = None

    def _mark_run_failed(error_type: str, message: str,
                         deadline: Optional[float] = None,
                         usage: Optional[Dict] = None) -> None:
        """Best-effort: tell the backend this run failed. Idempotent (a flag race
        at worst double-sends one idempotent event). No-ops until run_id exists
        (nothing to correlate)."""
        if _cleanup_done[0]:
            return
        _cleanup_done[0] = True
        # No wait: this report runs on a bounded budget before the process exits.
        _stop_scan_heartbeat(_scan_heartbeat[0], wait=False)
        if not (device_id and run_id):
            return
        nscurl_transport.leave_the_rest_to_curl_if_busy()
        try:
            send_scan_event(
                args.domain, args.api_key, device_id, run_id, "failed",
                args.app_name,
                scan_error={
                    "error_type": error_type,
                    "message": message,
                    "timestamp": datetime.utcnow().isoformat() + "Z",
                    **({"usage": usage} if usage else {}),
                },
                sentry_context=sentry_ctx,
                system_user=system_user, system_user_kind=system_user_kind,
                deadline=deadline,
            )
        except Exception:
            pass

    def _release_lock_and_heartbeat() -> None:
        try:
            if _heartbeat_stop is not None:
                _heartbeat_stop.set()
        except Exception:
            pass
        if _have_lock:
            try:
                discovery_cache.release_lock()
            except Exception:
                pass

    def _report_failed_bounded(error_type: str, message: str, join_timeout: float = 15,
                               usage: Optional[Dict] = None) -> None:
        """Run the best-effort failure report on a daemon thread bounded by
        join_timeout, so a slow/retrying backend can't block exit. Used by both
        the abort path and the normal except path (which were asymmetric).

        The send carries that bound as its deadline, or it keeps the whole retry
        curve and the process exits during the first backoff sleep."""
        running = _failure_report[0]
        if running is not None and running.is_alive():
            # Another path is already reporting. _mark_run_failed claims the
            # run before it delivers, so a second worker would return at once
            # and let the process exit with the real report still on the wire.
            running.join(timeout=join_timeout)
            return
        t = threading.Thread(
            target=_mark_run_failed,
            args=(error_type, message),
            kwargs={"deadline": time.monotonic() + join_timeout, "usage": usage},
            daemon=True,
        )
        _failure_report[0] = t
        t.start()
        t.join(timeout=join_timeout)

    def _backend_lacks_the_outcome() -> bool:
        """Whether the completed event definitely never reached the backend. One
        still on the wire may be being accepted, so only a resolved attempt counts;
        nothing resolved and nothing on the wire means nothing has gone out yet,
        which includes the stretch between the flag above and the first request."""
        if completed_outcome.get("sending"):
            return False
        kind = completed_outcome.get("kind")
        return kind is None or kind in ("unreachable", "rejected")

    def _abort(error_type: str, message: str) -> None:
        # No-op if the run already finished cleanly — guards the sliver between
        # the try-body completing and finally cancelling the watchdog, where a
        # late Timer fire would otherwise os._exit(1) over a successful exit 0.
        if _finished[0]:
            return
        # Never waits: a signal is delivered to the main thread, so blocking here
        # would deadlock an abort that is already in this section on that thread.
        # Not getting in means another abort holds it and owns the exit.
        if not _abort_entry.acquire(blocking=False):
            return
        try:
            # Cleanup is already running, under the bound armed below. A repeat
            # request must not restart it or cut short the failed report the
            # backend is waiting on, so leave it to that bound.
            if _aborting[0]:
                # Safe to leave to the bound -- unless nothing armed, in which
                # case this request is the only thing left that can end the run.
                if not _bound_holds[0]:
                    # Leaves the lock alone: the release is an unconditional
                    # unlink, a stall this long may have let the stale path hand
                    # the lock to another run, and the next run steals a dead
                    # owner's lock at once anyway.
                    os._exit(1)
                return
            _aborting[0] = True
            # Re-read now the flag is set: the run may have finished in between,
            # and the teardown leaves the bound alone once it sees an abort in
            # progress.
            if _finished[0]:
                return
            _bound_holds[0] = _arm_exit_backstop(ABORT_BACKSTOP_SECONDS)
        finally:
            _abort_entry.release()
        try:
            logger.error(message)
            # Release the lock FIRST so a follow-up run is never blocked even if
            # the reports below stall. Surface the abort to Sentry (the
            # observability path an endpoint scanner actually has — no Prometheus
            # here), on top of the "failed" scan event whose error_type already
            # lets the backend graph timeout vs signal vs crash.
            _release_lock_and_heartbeat()
            try:
                report_to_sentry(
                    RuntimeError(message),
                    {**sentry_ctx, "phase": "abort", "abort_reason": error_type,
                     "why_curl": nscurl_transport.failure_reason},
                    level="warning",
                )
            except Exception:
                pass
            if not _completed_attempted[0] or _backend_lacks_the_outcome():
                usage = None if _metrics_sent[0] else {
                    **_process_usage(),
                    "metadata": {"os": platform.system(), "script_version": SCRIPT_VERSION},
                }
                _report_failed_bounded(error_type, message, usage=usage)
        finally:
            # Cleanup is over, and the teardown will not drop a running abort's
            # bound, so this is the only point that knows the stall has ended.
            # All of cleanup sits in the try because a raise anywhere in it (the
            # failed report needs a thread) would leave the bound with no owner.
            _disarm_exit_backstop()
            os._exit(1)

    def _on_watchdog_timeout() -> None:
        # Runs in the watchdog thread — can't safely raise into main, so it
        # cleans up and exits the process itself.
        _abort("Timeout", f"Discovery exceeded its {args.timeout}s timeout; aborting and cleaning up.")

    def _on_term_signal(signum, _frame) -> None:
        # Delivered to the main thread (e.g. the parent's graceful SIGTERM, or
        # Ctrl-C). Clean up then exit non-zero.
        _abort("Terminated", f"Discovery received signal {signum}; cleaning up and exiting.")

    _watchdog = None
    if args.timeout and args.timeout > 0:
        _watchdog = threading.Timer(args.timeout, _on_watchdog_timeout)
        _watchdog.daemon = True
        _watchdog.start()
    # Save + restore prior handlers so importing/calling main() (tests) doesn't
    # leave process-wide handlers installed. signal.signal only works on the main
    # thread, so guard against ValueError/OSError elsewhere.
    #
    # Trap every CATCHABLE signal whose default action would terminate us on an
    # external/environmental request, so the abort path (release lock + report
    # failed) runs instead of dying dirty and leaving a leaked lock:
    #   SIGTERM / SIGINT  - polite kill / Ctrl-C
    #   SIGHUP            - controlling terminal or login session closed
    #   SIGQUIT           - Ctrl-\
    #   SIGBREAK          - Windows Ctrl-Break (Windows-only name)
    #   SIGXCPU / SIGXFSZ - CPU / file-size rlimit exceeded (constrained MDM / containers)
    #   SIGPWR            - system power-down / UPS low battery (Linux-only name)
    # Deliberately NOT trapped: SIGKILL / SIGSTOP (uncatchable by design);
    # SIGPIPE (Python raises BrokenPipeError, it is not a termination request);
    # SIGTSTP / SIGTTIN / SIGTTOU (suspend, not terminate); and the
    # program-error / core signals SIGSEGV / SIGBUS / SIGABRT / SIGFPE / SIGILL /
    # SIGSYS / SIGTRAP (running cleanup from an already-corrupted process is
    # unsafe — genuine crashes are still reported via the except-Exception path).
    # Names absent or unsupported on a given platform are skipped by getattr + try.
    _prev_signal_handlers = {}
    for _signame in ("SIGTERM", "SIGINT", "SIGHUP", "SIGQUIT", "SIGBREAK",
                     "SIGXCPU", "SIGXFSZ", "SIGPWR"):
        _sig = getattr(signal, _signame, None)
        if _sig is not None:
            try:
                _prev_signal_handlers[_sig] = signal.signal(_sig, _on_term_signal)
            except (ValueError, OSError):
                pass

    try:
        if _have_lock:
            _heartbeat_stop = discovery_cache.heartbeat_start()
        detector = AIToolsDetector()

        # Get device ID once (shared across all user reports)
        with time_step("get_device_id", "detect"):
            device_id = detector.get_device_id()
        sentry_ctx["device_id"] = device_id

        # Generate run_id for this scan (client-side UUID generation)
        run_id = str(uuid.uuid4())
        sentry_ctx["run_id"] = run_id
        logger.info(f"Scan run_id: {run_id}")

        # Auto-resume (perf only): if a recent run was interrupted (checkpoint
        # still "in_progress" within RESUME_WINDOW_SECONDS), carry its done-set
        # forward and skip re-PROCESSING those already-reported tools. Data-safe
        # with a fresh run_id — the backend replaces installations per (device,
        # tool, home_user), never per scan, so skipped tools keep their prior
        # upload. Detection still runs below, so tools/skills installed since the
        # interruption are still found and reported.
        resume_done = discovery_cache.resumable_done()
        if resume_done:
            # Log the interrupted run's id (the join key between the two runs' logs)
            # alongside this resumed run's id, so "why did resume skip tool X?" can
            # be traced back to the original run's upload logs.
            _prev_run_id = discovery_cache.read_run().get("run_id")
            logger.info(
                f"Resuming interrupted run {_prev_run_id} as {run_id}: "
                f"{len(resume_done)} tool/user already reported; skipping their re-processing."
            )
        discovery_cache.start_run(run_id, done=resume_done)

        run_deadline = (
            t_start + args.timeout if args.timeout and args.timeout > 0 else None
        )
        send_deadline = (
            run_deadline - min(RUN_SEND_RESERVE_SECONDS, args.timeout / 4)
            if run_deadline is not None else None
        )
        tail_grace = (
            min(RUN_TAIL_GRACE_SECONDS, args.timeout / 8)
            if run_deadline is not None else 0
        )

        # Track failed reports for persistence
        failed_reports = []
        # Separate from this run's own failures so they requeue ahead of them,
        # and so the cap drops the oldest first.
        owed_from_queue = []
        # (home_user, tool) this run has sent a fresher report for. Not seeded from
        # the resume checkpoint: that records installs, while the backend keys rows
        # by name, so a resumed install cannot say whether a queued report for the
        # same name is older than the row or newer than it. Delivering one that is
        # older costs a single run -- its hash is cleared before it goes, so the
        # next run re-uploads -- where dropping one that is newer loses it for good.
        reported_pairs = set()
        # (home_user, tool) whose row may now hold a queued older payload: the
        # drain delivered one, or discarded one an earlier attempt may have put in
        # S3. Their cached hash cannot stand in for an upload. A report that is
        # still owed has replaced nothing, and its hash is cleared before it goes.
        queued_pairs = set()

        # (home_user, tool_name) detected present this run; backend set-diffs it in "completed" to prune the rest.
        scanned_manifest = set()
        # Detector errors this run; reported as scan_incomplete.
        incomplete_reasons = []
        incomplete_users = []  # a detector errored here, so presence is unknown
        unreadable_users = []  # enumerated but unreadable: covered would be a claim we cannot make

        # --- Drain pending reports from earlier runs ---
        # Ahead of this run's own sends: the backend replaces rows per tool name.
        with time_step("drain_pending_queue", "queue"):
            pending = load_pending_reports()
            if pending:
                logger.info(f"Draining {len(pending)} queued report(s) from previous run...")
                drain_budget = _drain_budget_seconds(
                    args.timeout, time.monotonic() - t_start
                )
                drain_deadline = time.monotonic() + drain_budget
                for index, queued_report in enumerate(pending):
                    if _report_identity(queued_report) in reported_pairs:
                        logger.info("  · Queued report superseded; dropped unsent")
                        continue
                    if time.monotonic() >= drain_deadline:
                        owed_from_queue.extend(pending[index:])
                        logger.info(
                            f"  Drain budget of {drain_budget:.0f}s spent;"
                            f" {len(owed_from_queue)} report(s) stay queued."
                        )
                        break
                    # Even a discarded report may have landed via S3, so the hash
                    # goes first -- and if it will not go, neither does the report.
                    pair = _report_identity(queued_report)
                    if pair and not discovery_cache.forget_tool_hash(pair[1], pair[0]):
                        owed_from_queue.append(queued_report)
                        logger.info(
                            "  · Cached hash for this pair could not be cleared;"
                            " report stays queued rather than going out behind it"
                        )
                        continue
                    failure = {}
                    success, retryable = send_report_to_backend(
                        args.domain, args.api_key, queued_report, args.app_name,
                        sentry_context=sentry_ctx, deadline=drain_deadline,
                        failure=failure, stop_if_unreachable=True,
                    )
                    if success:
                        if pair:
                            queued_pairs.add(pair)
                        logger.info("  ✓ Queued report sent successfully")
                    elif retryable:
                        owed_from_queue.append(queued_report)
                        if failure.get("kind") == "unreachable":
                            # Nothing reached the backend, so nothing behind this will.
                            owed_from_queue.extend(pending[index + 1:])
                            logger.info(
                                "  Backend unreachable;"
                                f" {len(owed_from_queue)} report(s) stay queued."
                            )
                            break
                    else:
                        # Discarded, but an earlier attempt may have reached S3 and
                        # been ingested, so the row may hold this payload after all.
                        if pair:
                            queued_pairs.add(pair)
                        logger.warning("  ✗ Queued report discarded (non-retryable error)")
                # Now, not at the end: an abort during detection skips the persist
                # step, and the next run would replay these over this run's uploads.
                save_failed_reports(owed_from_queue, replace=True)
                logger.info("")

        with time_step("enumerate_users", "detect"):
            if platform.system() == "Darwin":
                all_users = get_all_users_macos()
            elif platform.system() == "Windows":
                all_users = get_all_users_windows()
            elif platform.system() == "Linux":
                all_users = get_all_users_linux()
            else:
                all_users = []

            # Pre-fallback count is the key no-tools discriminator: 0 here means the
            # macOS/AD enumeration missed every account (the fallback below masks 0->1).
            homes_enumerated = len(all_users)

            # If no users found, fall back to current user
            if not all_users:
                all_users = [get_user_info()]

        logger.info("=" * 60)
        logger.info("AI Tools Discovery Report")
        logger.info("=" * 60)
        logger.info(f"Device ID: {device_id}")
        logger.info("")

        # Initial detection message
        logger.info("Detecting AI tools in this device.")
        logger.info("")

        # Log users to explore
        logger.info(f"Users to process: {len(all_users)}")
        logger.info("Exploring tool detection for each user:")
        for user in all_users:
            logger.info(f"  - {user}")
        logger.info("")

        # Get the real human running the script (or None) once, for audit
        # attribution. This must be a real human OR None — never root /
        # _service / SYSTEM / a Windows machine account / "unknown" — so the
        # backend never attributes an empty machine to a service identity.
        with time_step("get_system_user", "detect"):
            system_user, system_user_kind = resolve_system_user(deadline=send_deadline)
        if system_user is None:
            logger.debug(
                "Audit system_user resolved to None (non-human or undetectable "
                "context); tool reports and lifecycle events omit system_user"
            )
        sentry_ctx["system_user"] = system_user

        # Send scan in_progress event BEFORE scanning
        logger.info("Sending scan in_progress event...")
        scan_start_response: Dict = {}
        can_fix_memory = memory_fix.supports_fixes(all_users)
        if can_fix_memory:
            sentry_ctx["memory_fix_mode"] = memory_fix.run_mode()
        with time_step("send_in_progress", "send"):
            success, _ = send_scan_event(
                args.domain, args.api_key, device_id, run_id, "in_progress",
                args.app_name, sentry_context=sentry_ctx, system_user=system_user, system_user_kind=system_user_kind,
                deadline=send_deadline, response=scan_start_response,
                capabilities=[memory_fix.CAPABILITY] if can_fix_memory else None,
            )
        nscurl_transport.follow_switch(scan_start_response)
        if success:
            discovery_cache.remember_nscurl_enabled(nscurl_transport.is_enabled())
        scan_memory = memory_scan_enabled(scan_start_response)
        memory_fixes_pending = can_fix_memory and memory_fix.fixes_pending(scan_start_response)
        memory_fix_files: List[Dict] = []
        if success:
            logger.info("✓ Scan in_progress event sent successfully")
        else:
            logger.warning("✗ Failed to send scan in_progress event (continuing scan anyway)")
        logger.info("")
        _scan_heartbeat[0] = _start_scan_heartbeat(
            lambda deadline: send_scan_event(
                args.domain, args.api_key, device_id, run_id, "in_progress",
                args.app_name, sentry_context=sentry_ctx, system_user=system_user, system_user_kind=system_user_kind,
                deadline=min(deadline, send_deadline) if send_deadline is not None else deadline,
            )
        )

        # Detect all unique tools across all users first (to know which tools to process)
        logger.info("Detecting AI tools...")
        all_tools = []  # Store all unique tools across all users
        tools_by_user = {}  # Track which tools belong to which user
        config_dirs_seen = set()  # no_tools_found discriminator; never a detection gate
        scanned_homes = []  # same, for the config-dir age discriminator
        wsl_seen = set()  # same, for the WSL-resident-install discriminator
        editors_seen = set()  # same, for the editor-present-but-extension-missed discriminator
        # The report loop disowns an install by testing it against the other homes.
        all_user_homes = [_home_for_user(u) for u in all_users]

        for user in all_users:
            user_home = _home_for_user(user)
            logger.info(f"  Detecting tools for user: {user} (home: {user_home})")
            scanned_homes.append(user_home)
            if not home_is_readable(user_home):
                unreadable_users.append(user)
            config_dirs_seen.update(tool_config_dirs_present(user_home))
            wsl_seen.update(wsl_distros_present(user_home))
            editors_seen.update(vscode_editors_present(user_home))
            with time_step("detect_tools", "detect"):
                user_detect_failures = set()
                user_tools = detector.detect_all_tools(
                    user_home=user_home, failures=user_detect_failures
                )
            # Detected tools stay in the manifest even if a later read errors (a read failure isn't an uninstall).
            for detected in user_tools:
                scanned_manifest.add(_install_key(user, detected))
            # Detector error = presence unknown -> incomplete, no prune (tool_name is an umbrella label, not a row key).
            if user_detect_failures:
                incomplete_reasons.append(f"detector error for user {user}")
                incomplete_users.append(user)

            if user_tools:
                logger.info(f"    Found {len(user_tools)} tool(s) for {user}:")
                for tool in user_tools:
                    tool_name = tool.get('name', 'Unknown')
                    tool_version = tool.get('version', 'Unknown version')
                    tool_path = tool.get('install_path', 'Unknown path')
                    logger.info(f"      - {tool_name}: {tool_version} at {tool_path}")

                    # Track which user this tool belongs to
                    tool_key = f"{tool_name}:{tool_path}"
                    if tool_key not in tools_by_user:
                        tools_by_user[tool_key] = tool
                        all_tools.append(tool)
                    _keep_user_version(tools_by_user[tool_key], tool, user_home)
            else:
                logger.info(f"    No tools found for {user}")
            logger.info("")

        tools = all_tools
        logger.info(f"Detection complete: {len(tools)} unique tool(s) found across all users")
        logger.info("")

        # Pick the single VS Code Copilot row that should carry the shared skills.
        detector._set_canonical_vscode_copilot(tools)
        # Pick the single Augment surface that should carry the shared config.
        detector._set_canonical_augment_surface(tools)
        # Pick the single Junie surface that should carry the shared config.
        detector._set_canonical_junie_surface(tools)

        # Resume observability: how many tools had their processing fully skipped.
        resume_tools_skipped = 0
        # Process each tool, then explore all users for that tool and send reports
        for tool in tools:
            tool_name = tool.get('name', 'Unknown')
            sentry_ctx["tool_name"] = tool_name
            # Resume identity matches the upload granularity (name + install
            # path) so two same-named tools at different paths never alias.
            tool_key = f"{tool_name}:{tool.get('install_path', '')}"

            # Skip a tool entirely when every user was already reported by the
            # resumed run — this is where re-processing (filesystem walk + CLI
            # subprocesses) is actually saved.
            if resume_done and all((tool_key, u) in resume_done for u in all_users):
                # Checkpointed entries still have to pass the path gate: detection
                # repopulated the manifest, and the manifest drives pruning.
                for u in all_users:
                    if _install_in_another_users_home(tool, _home_for_user(u), all_user_homes):
                        scanned_manifest.discard(_install_key(u, tool))
                logger.info(f"  · {tool_name} already reported by the resumed run; skipping re-processing")
                resume_tools_skipped += 1
                continue

            logger.info("")
            logger.info("=" * 60)
            logger.info(f"Processing tool: {tool_name}")
            logger.info("=" * 60)
            logger.info("")

            try:
                # Process this tool once (extract all rules and MCP configs for all users)
                logger.info(f"  Extracting rules and MCP configs for {tool_name}...")
                with time_step("process_single_tool", "process"):
                    tool_with_projects = detector.process_single_tool(tool)
                logger.info(f"  ✓ Processing complete for {tool_name}")
                logger.info("")

                # Now explore all users for this tool and send reports
                tool_total_projects = 0
                tool_total_rules = 0
                tool_users_summary = []

                for user_name in all_users:
                    user_home = _home_for_user(user_name)

                    # Before the resume skip: the manifest drives pruning, so a row
                    # we would not emit must not survive as a resumed entry.
                    if _install_in_another_users_home(tool, user_home, all_user_homes):
                        logger.info(
                            f"  Skipping {tool_name} for {user_name}: "
                            f"{tool.get('install_path')!r} is in another user's home"
                        )
                        scanned_manifest.discard(_install_key(user_name, tool))
                        continue

                    # Already reported by the resumed run -> skip its re-upload.
                    # Log the per-user skip AND record it in the summary so a
                    # partially-resumed tool's summary reflects every user (resumed
                    # + freshly processed), not a silently reduced count.
                    if (tool_key, user_name) in resume_done:
                        logger.info(f"  · {tool_name} for user {user_name} already reported by the resumed run; skipping re-processing")
                        tool_users_summary.append({'user': user_name, 'resumed': True})
                        continue

                    try:
                        with time_step("filter_projects", "process"):
                            tool_filtered = _tool_for_user(detector, tool, tool_with_projects, user_name,
                                                           user_home, scanned_manifest)
                        if tool_filtered is None:
                            continue

                        # Detect subscription plan for Claude Code
                        if tool_name.lower() == "claude code":
                            try:
                                with time_step("find_subscription_binary", "detect"):
                                    claude_bin = find_claude_binary_for_user(user_home)
                                if claude_bin is None:
                                    logger.debug(f"    Claude binary not found for {user_name}, using shell resolution")
                                plan_diagnostics = []
                                with time_step("detect_subscriptions", "process"):
                                    subscription = get_claude_subscription_type(user_name, claude_bin, diagnostics=plan_diagnostics, user_home=user_home)
                                if subscription:
                                    tool_filtered["plan"] = subscription
                                    logger.info(f"    Plan: {subscription}")
                                else:
                                    skip_reason = plan_skip_reason(plan_diagnostics)
                                    if skip_reason:
                                        logger.info(f"    No plan for {user_name}: {skip_reason}")
                                    else:
                                        logger.debug(f"    Could not detect plan for {user_name}")
                                    # Signed out, or an API-key or token sign-in: no plan to find, so only real failures alert.
                                    if tool_filtered.get("projects") and skip_reason is None:
                                        report_to_sentry(
                                            RuntimeError("Claude Code plan detection failed"),
                                            context={
                                                **sentry_ctx,
                                                "phase": "plan_detection",
                                                "user": user_name,
                                                "claude_binary": str(claude_bin) if claude_bin else "None",
                                                "diagnostics": plan_diagnostics,
                                            },
                                            level="warning",
                                        )
                            except (PermissionError, OSError) as e:
                                logger.warning(f"    Could not detect plan for {user_name}: {e}")

                        # The plan is read from the editor's own state database,
                        # so it covers the editor under either brand -- routed, so
                        # a rebranded install keeps it -- and the CLI that signs in
                        # to the same account. Nothing else.
                        if _routing_name(tool) in ("cursor", "cursor cli"):
                            try:
                                with time_step("detect_subscriptions", "process"):
                                    subscription = get_cursor_subscription_type(user_home)
                                if subscription:
                                    tool_filtered["plan"] = subscription
                                    logger.info(f"    Plan: {subscription}")
                                else:
                                    logger.debug(f"    Could not detect Cursor plan for {user_name}")
                            except Exception as e:
                                logger.warning(f"    Could not detect Cursor plan for {user_name}: {e}")

                        # Auggie stores no plan on disk; read the session token and
                        # query Augment's billing API (works for every user, no exec).
                        if tool_name.lower() == "auggie cli":
                            try:
                                with time_step("detect_subscriptions", "process"):
                                    subscription = get_auggie_subscription_type(user_home)
                                if subscription:
                                    tool_filtered["plan"] = subscription
                                    logger.info(f"    Plan: {subscription}")
                                else:
                                    logger.debug(f"    Could not detect Auggie plan for {user_name}")
                            except Exception as e:
                                logger.warning(f"    Could not detect Auggie plan for {user_name}: {e}")

                        if scan_memory and tool_name.lower() == "claude code":
                            with time_step("scan_memory_files", "process"):
                                memories = collect_claude_memories(user_home, user_name)
                            if memories:
                                tool_filtered["memories"] = memories
                            if memory_fixes_pending:
                                try:
                                    memory_fix_files.extend(memory_fix.held_files(user_name, user_home, memories))
                                except Exception as held_err:
                                    logger.debug(f"    Memory fix file list failed for {user_name}: {held_err}")

                        # Whether an admin policy above ours can stop Unbound's hook (None: can't tell).
                        hook_policy = hook_policy_for(tool_name, user_home)
                        if hook_policy is not None:
                            tool_filtered["hook_policy"] = hook_policy

                        # Generate report for this single tool with this user's data
                        # user_name is the home_user (from /Users directory)
                        with time_step("prepare_payload", "process"):
                            single_tool_report = detector.generate_single_tool_report(
                                tool_filtered, device_id, user_name, system_user, run_id
                            )

                        # Log tool summary for this user
                        projects = tool_filtered.get('projects', [])
                        num_projects = len(projects)
                        num_rules = sum(len(p.get('rules', [])) for p in projects)
                        num_mcp_servers = sum(len(p.get('mcpServers', [])) for p in projects)
                        tool_total_projects += num_projects
                        tool_total_rules += num_rules

                        logger.info(f"  User: {user_name}")
                        logger.info(f"    Projects: {num_projects}, Rules: {num_rules}, MCP Servers: {num_mcp_servers}")

                        tool_users_summary.append({
                            'user': user_name,
                            'projects': num_projects,
                            'rules': num_rules
                        })

                        if args.dump:
                            logger.info("")
                            logger.info("  ┌─ Report Summary ────────────────────────────────────────────────")
                            logger.info(f"  │ User: {user_name}")
                            logger.info(f"  │ Tool: {tool_name}")
                            logger.info(f"  │ Version: {tool_filtered.get('version', 'Unknown')}")
                            logger.info(f"  │ Install Path: {tool_filtered.get('install_path', 'Unknown')}")
                            logger.info(f"  │ Projects: {len(projects)}")
                            logger.info(f"  │ Total Rules: {num_rules}")
                            logger.info(f"  │ Total MCP Servers: {num_mcp_servers}")

                            if "permissions" in tool_filtered:
                                perms = tool_filtered.get("permissions", {})
                                logger.info(f"  │ Permissions: ✓ Present")
                                logger.info(f"  │   Scope: {perms.get('scope', 'unknown')}")
                                logger.info(f"  │   Path: {perms.get('settings_path', 'unknown')}")
                                logger.info(f"  │   Permission Mode: {perms.get('permission_mode', 'not set')}")
                                logger.info(f"  │   Allow Rules: {len(perms.get('allow_rules', []))}")
                                logger.info(f"  │   Deny Rules: {len(perms.get('deny_rules', []))}")
                                logger.info(f"  │   Ask Rules: {len(perms.get('ask_rules', []))}")
                                if perms.get('mcp_servers'):
                                    logger.info(f"  │   MCP Servers: {len(perms.get('mcp_servers', []))}")
                                if perms.get('mcp_policies'):
                                    policies = perms.get('mcp_policies', {})
                                    if policies.get('allowedMcpServers') or policies.get('deniedMcpServers'):
                                        logger.info(f"  │   MCP Policies: allowed={len(policies.get('allowedMcpServers', []))}, denied={len(policies.get('deniedMcpServers', []))}")
                                logger.info(f"  │   Sandbox Enabled: {perms.get('sandbox_enabled', 'not set')}")
                            else:
                                logger.info(f"  │ Permissions: ✗ Not present")

                            logger.info("  └──────────────────────────────────────────────────────────────────")
                            logger.info("")

                        if args.payload:
                            payload_logger.info("  Complete JSON payload being sent to backend:")
                            payload_logger.info("  " + "=" * 70)
                            try:
                                log_report = copy.deepcopy(single_tool_report)
                                for t in log_report.get("tools") or []:
                                    for folder in (t.get("memories") or {}).get("folders") or []:
                                        for memory_file in [folder.get("index")] + (folder.get("flagged") or []):
                                            if memory_file and "content" in memory_file:
                                                memory_file["content"] = f"<{len(memory_file['content'])} chars>"
                                    for p in t.get("projects") or []:
                                        for r in p.get("rules") or []:
                                            if "content" in r:
                                                r["content"] = f"<{len(r['content'])} chars>"
                                        for s in p.get("skills") or []:
                                            if "content" in s:
                                                s["content"] = f"<{len(s['content'])} chars>"
                                            # The skill's folder files too: the log shows their size, never their text.
                                            for f in s.get("files") or []:
                                                if "content" in f:
                                                    f["content"] = f"<{len(f['content'])} chars>"
                                                if "head" in f:
                                                    f["head"] = f"<{len(f['head'])} base64 chars>"
                                        for mcp in p.get("mcpServers") or []:
                                            for tool in (mcp.get("scan") or {}).get("tools") or []:
                                                tool.pop("inputSchema", None)
                                                tool.pop("outputSchema", None)
                                                desc = tool.get("description") or ""
                                                if len(desc) > 80:
                                                    tool["description"] = desc[:80] + "..."
                                report_json = json.dumps(log_report, indent=2)
                                for line in report_json.split('\n'):
                                    payload_logger.info(f"  {line}")
                            except Exception as e:
                                logger.warning(f"  Could not serialize report to JSON for logging: {e}")
                                payload_logger.info(
                                    f"  Report keys: {sorted(single_tool_report) if isinstance(single_tool_report, dict) else []}")
                            payload_logger.info("  " + "=" * 70)
                            payload_logger.info("")

                        # Refresh ~/.unbound/mcp-tools-cache.json BEFORE the upload-dedup
                        # branch below: the PreToolUse hook reads it on the hot path, so
                        # it must be rewritten every run even when the upload is skipped.
                        with time_step("update_mcp_tools_cache", "process"):
                            _refresh_mcp_tools_cache(tool_name, user_name, projects, sentry_ctx)

                        # Per-(tool, home_user) hash dedup against ~/.unbound/discovery-cache.json.
                        # Backend already dedups on payload_hash; this short-circuits the upload
                        # itself when local cache shows no change since last successful upload.
                        try:
                            local_payload_hash = compute_payload_hash(single_tool_report["tools"][0])
                            # The tool hash leaves memories out, so a memory-only change must still upload.
                            memories_hash = (single_tool_report["tools"][0].get("memories") or {}).get("hash")
                            if memories_hash:
                                local_payload_hash = f"{local_payload_hash}:{memories_hash}"
                            # Reports with shared texts re-upload once: an oversize one was accepted here but refused by the backend.
                            if has_repeated_texts(single_tool_report["tools"]):
                                local_payload_hash = f"{local_payload_hash}:shared"
                        except Exception as hash_err:
                            local_payload_hash = None
                            logger.warning(f"  Could not compute payload hash, dedup disabled this run: {hash_err}")

                        # The queue named this pair, so the backend's row is not
                        # what the hash describes. Upload rather than trust it.
                        cached_hash = (
                            None if (user_name, tool_name) in queued_pairs
                            else discovery_cache.get_cached_hash(tool_name, user_name)
                        )
                        reported_ok = False
                        hash_to_store = None
                        if local_payload_hash and cached_hash == local_payload_hash:
                            reported_ok = True  # unchanged -> already current on the backend
                            # Current on the backend supersedes a queued older
                            # report for the row just as an upload does, or the
                            # next drain posts that payload over what is there.
                            reported_pairs.add((user_name, tool_name))
                            if args.dump:
                                logger.info(f"  · {tool_name} unchanged for user {user_name} (hash match), skipping upload")
                        else:
                            if args.dump:
                                logger.info(f"  Sending {tool_name} report for user {user_name} to backend...")

                            with time_step("send_report_per_tool_user", "send"):
                                success, retryable = send_report_to_backend(
                                    args.domain, args.api_key, single_tool_report,
                                    args.app_name, sentry_context=sentry_ctx,
                                    deadline=send_deadline,
                                )
                            if success:
                                reported_ok = True
                                reported_pairs.add((user_name, tool_name))
                                # Another install of this tool name is a separate
                                # iteration but the same row, so a failure recorded
                                # for it earlier in this run is superseded. Done
                                # here rather than at the end, because one recorded
                                # after this send is not.
                                failed_reports[:] = _drop_superseded(
                                    failed_reports, {(user_name, tool_name)}
                                )
                                hash_to_store = local_payload_hash  # persist the new hash (None if hashing failed)
                                if args.dump:
                                    logger.info(f"  ✓ {tool_name} report for user {user_name} sent successfully")
                            else:
                                logger.error(f"  ✗ Failed to send {tool_name} report for user {user_name} to backend")
                                if retryable:
                                    failed_reports.append(single_tool_report)

                        # One atomic cache write: persist the payload hash (only when
                        # we uploaded a changed report) AND checkpoint this (tool,
                        # user) so a kill afterward lets the next quick re-run skip
                        # re-processing it.
                        if reported_ok:
                            # A report still queued for this pair would replay over
                            # what was just sent. Only written when one was.
                            owed = len(owed_from_queue)
                            owed_from_queue[:] = _drop_superseded(
                                owed_from_queue, reported_pairs
                            )
                            if len(owed_from_queue) != owed:
                                save_failed_reports(
                                    owed_from_queue + failed_reports, replace=True
                                )
                            discovery_cache.record_report(tool_name, user_name, tool_key, payload_hash=hash_to_store)

                        if args.dump:
                            logger.info("")

                    except PermissionError as e:
                        # User-specific permission error - send scan_event=failed with home_user
                        logger.error(f"Permission error processing {tool_name} for user {user_name}: {e}", exc_info=True)

                        scan_error = {
                            "error_type": "PermissionError",
                            "message": str(e),
                            "tool_name": tool_name,
                            "timestamp": datetime.utcnow().isoformat() + "Z"
                        }

                        logger.warning(f"Sending scan failed event for user {user_name}...")
                        success, _ = send_scan_event(
                            args.domain, args.api_key, device_id, run_id, "failed",
                            args.app_name, home_user=user_name, scan_error=scan_error,
                            sentry_context=sentry_ctx, system_user=system_user, system_user_kind=system_user_kind,
                            deadline=send_deadline,
                        )
                        if not success:
                            logger.warning("✗ Failed to send scan failed event")

                        report_to_sentry(e, {**sentry_ctx, "phase": "process_tool_user", "tool_name": tool_name, "user": user_name}, level="warning")
                        logger.info("")

                    except Exception as e:
                        logger.error(f"Error processing {tool_name} for user {user_name}: {e}", exc_info=True)
                        report_to_sentry(e, {**sentry_ctx, "phase": "process_tool_user", "tool_name": tool_name}, level="warning")
                        logger.info("")

                # Print summary for this tool
                logger.info("")
                logger.info("=" * 60)
                logger.info(f"Summary for tool: {tool_name}")
                logger.info("=" * 60)
                for user_summary in tool_users_summary:
                    if user_summary.get('resumed'):
                        logger.info(f"  - User {user_summary['user']}: (already reported by the resumed run; re-processing skipped)")
                    else:
                        logger.info(f"  - User {user_summary['user']}: {user_summary['projects']} projects, {user_summary['rules']} rule files")
                logger.info(f"Total: {tool_total_projects} projects, {tool_total_rules} rule files across {len(tool_users_summary)} user(s)")
                logger.info("=" * 60)
                logger.info("")

            except Exception as e:
                logger.error(f"Error processing tool {tool_name}: {e}", exc_info=True)
                # Manifest entries come from the detection phase, so this extraction failure can't drop a live tool.
                report_to_sentry(e, {**sentry_ctx, "phase": "process_tool", "tool_name": tool_name}, level="warning")
                logger.info("")

        # Per-tool key, stale from here on; later events inherit this dict.
        sentry_ctx.pop("tool_name", None)

        # --- Persist what is still owed for the next run ---
        with time_step("persist_failed_reports", "queue"):
            # Backlog first: the queue keeps its newest entries when it hits the cap.
            still_owed = _drop_superseded(owed_from_queue, reported_pairs) + failed_reports
            superseded = len(owed_from_queue) + len(failed_reports) - len(still_owed)
            if superseded:
                logger.info(f"Dropped {superseded} queued report(s) superseded by this run.")
            if still_owed:
                save_failed_reports(still_owed, replace=True)
            else:
                queue_file = _get_queue_file_path()
                if queue_file.exists():
                    # All queued reports succeeded and no new failures — clean up
                    try:
                        queue_file.unlink(missing_ok=True)
                    except PermissionError:
                        logger.warning(
                            f"Could not remove queue file {queue_file}"
                            f" (owned by another user)"
                        )

        # Forward client-side timing metrics to backend (best-effort, success path only).
        # Backend emits these as Sentry distributions via emit_discovery_metrics.
        try:
            elevated = os.getuid() == 0 if hasattr(os, "getuid") else _windows_process_is_elevated()
            sentry_metrics_payload = {
                "total_duration_ms": round((time.monotonic() - t_start) * 1000),
                **_process_usage(),
                "steps": [
                    {
                        "name": name,
                        "duration_ms": round(duration),
                        "cpu_ms": round(step_cpu_ms.get(name, 0.0)),
                        "phase": step_phases.get(name),
                    }
                    for name, duration in step_durations_ms.items()
                ],
                "metadata": {
                    "os": platform.system(),
                    "os_version": platform.mac_ver()[0],
                    "tool_count": len(tools),
                    "user_count": len(all_users),
                    "manifest_size": len({(hu, tn) for hu, tn, _ in scanned_manifest}),
                    "scan_incomplete": bool(incomplete_reasons),
                    "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
                    "script_version": SCRIPT_VERSION,
                    **({} if elevated is None else {"elevated": elevated}),
                    # Observability for the kill/rerun behavior so it's visible in
                    # dashboards and alertable if the checkpoint logic misbehaves
                    # (e.g. a spike in resumed runs or in skipped pairs/tools):
                    "resumed": bool(resume_done),                 # did this run resume an interrupted one
                    "resume_pairs_skipped": len(resume_done),     # (tool,user) pairs skipped
                    "resume_tools_skipped": resume_tools_skipped,  # tools whose processing was fully skipped
                    "lock_outcome": discovery_cache.last_lock_outcome,  # acquired | stolen_dead_pid | stolen_stale
                },
            }
            # Per-flow skills counters (one entry per SKILL.md extraction flow that
            # ran, zero counts included). Lets the backend emit a per-tool
            # `discovery.skills.<tool>` counter so a silently-failing extractor shows
            # up as a fleet-wide drop instead of an unalertable "no skills found" log.
            # Ignored by a backend that doesn't consume it yet; this POST carries
            # `tools=[]` and is fire-and-forget, so it can never affect tool reports.
            if isinstance(detector.skills_metrics, dict) and detector.skills_metrics:
                sentry_metrics_payload["skills"] = [
                    {"tool": tool_key, **counts}
                    for tool_key, counts in sorted(detector.skills_metrics.items())
                ]
            metrics_deadline = None
            if run_deadline is not None:
                now = time.monotonic()
                metrics_deadline = now + max(
                    0.0, (run_deadline - tail_grace - now) / 2
                )
            # Set before the send: an abort mid-send may drop one sample but never double-counts.
            _metrics_sent[0] = True
            _metrics_sent[0] = send_discovery_metrics(
                args.domain, args.api_key, device_id,
                sentry_metrics_payload, run_id=run_id, app_name=args.app_name,
                deadline=metrics_deadline,
            )
        except Exception as metrics_err:
            logger.debug(f"Building/sending discovery metrics failed: {metrics_err}")

        # No-tools telemetry: a zero-tool scan is otherwise silent — we cannot tell
        # an enumeration miss from a timing race from a genuinely empty device.
        # Emit ONE enriched warning with the discriminators. Fire-and-forget:
        # telemetry must never raise into / slow the scan.
        if not tools:
            try:
                no_tools_ctx = {
                    **sentry_ctx,
                    "phase": "no_tools_found",
                    "homes_enumerated": homes_enumerated,
                    "users_scanned": len(all_users),
                    "used_fallback_user": homes_enumerated == 0,
                    # >0 means a tool ran on this box and we missed its binary.
                    "config_dirs_present": len(config_dirs_seen),
                    "config_dirs": ",".join(sorted(config_dirs_seen)),
                    # A tool inside a distro is on a filesystem no detector walks.
                    "wsl_distros": ",".join(sorted(wsl_seen)),
                    # Non-empty means an editor is in use and we missed its extension.
                    "vscode_editors": ",".join(sorted(editors_seen)),
                    # Empty with an editor in use means the app bundle is somewhere we
                    # never probe; non-empty means we found it and the Copilot folder
                    # was not inside.
                    "vscode_bundles": ",".join(vscode_bundles_probed()),
                    # missing | unreadable | present | listed, per editor: the three
                    # ways the marketplace registry lookup returns nothing.
                    "vscode_registry": ",".join(vscode_registry_state()),
                    # Which half of the Cowork AND-gate came back empty, and whether it was denied.
                    "cowork_probe": ",".join(cowork_probes()),
                    # Same for Xcode, plus the agent subfolders a CodingAssistant tree holds.
                    "xcode_probe": ",".join(xcode_probes()),
                    "copilot_xcode_probe": ",".join(copilot_xcode_probes()),
                    "copilot_app_probe": ",".join(copilot_app_probes()),
                    # Which half of the Visual Studio gate came back empty.
                    "vs_probe": ",".join(vs_probes()),
                    "os": platform.system(),
                    "duration_ms": round((time.monotonic() - t_start) * 1000),
                    "in_container": in_container(),
                    # Old = uninstall residue; recent = in use and we missed it.
                    "config_dirs_age_days": newest_tool_config_dir_age_days(scanned_homes),
                    # resolved | unresolved (npm not on PATH) | not_probed (root scan)
                    "npm_prefix": npm_prefix_state(),
                }
                # A name visible here that we did not report is a path bug, not an empty box.
                surfaces, surfaces_total, surfaces_truncated = install_surface_listing(scanned_homes)
                no_tools_ctx["install_surfaces"] = surfaces
                no_tools_ctx["install_surfaces_total"] = surfaces_total
                no_tools_ctx["install_surfaces_truncated"] = surfaces_truncated
                rejected = rejected_binaries()
                if rejected:
                    # Found on disk, then not attributed to the scanned user.
                    no_tools_ctx["rejected_count"] = len(rejected)
                    no_tools_ctx["rejected_reasons"] = ",".join(sorted({r for _, r in rejected}))
                    # Basenames only: a full path can carry a username.
                    no_tools_ctx["rejected_tools"] = ",".join(
                        sorted({os.path.basename(p) for p, _ in rejected})
                    )
                if hasattr(os, "getuid"):
                    no_tools_ctx["is_root"] = os.getuid() == 0
                elif platform.system() == "Windows":
                    # Every Windows detector gates its all-users walk on this same probe.
                    admin_state = _windows_process_is_elevated()
                    no_tools_ctx["is_elevated"] = admin_state
                    no_tools_ctx["detect_scope"] = "all_users" if admin_state else "single_home"
                    no_tools_ctx["scan_home"] = os.path.basename(os.path.expanduser("~"))
                    no_tools_ctx["user_path_dirs"] = windows_user_path_dirs()
                report_to_sentry(
                    RuntimeError("Discovery found no tools"),
                    context=no_tools_ctx,
                    level="warning",
                    priority=True,
                )
            except Exception:
                pass

        # Send scan completed event AFTER all scanning
        logger.info("Sending scan completed event...")
        # A user whose presence is unknown is dropped from covered, which is what
        # stops the backend pruning them; the rest of the machine still reconciles.
        manifest = [{"home_user": hu, "tool_name": tn}
                    for hu, tn in sorted({(hu, tn) for hu, tn, _ in scanned_manifest})]
        covered = [u for u in all_users
                   if u not in unreadable_users and u not in incomplete_users]
        # The one send a run must not skip -- its manifest is what the backend
        # prunes against -- so it gets the whole budget, tail included.
        _stop_scan_heartbeat(_scan_heartbeat[0])
        _completed_attempted[0] = True
        success, _ = send_scan_event(
            args.domain, args.api_key, device_id, run_id, "completed",
            args.app_name, sentry_context=sentry_ctx, system_user=system_user, system_user_kind=system_user_kind,
            manifest=manifest, covered_home_users=covered,
            deadline=run_deadline, failure=completed_outcome,
        )
        completed_sent = success
        if success:
            logger.info("✓ Scan completed event sent successfully")
        elif completed_outcome.get("kind") == "uncertain":
            # It may have landed, and contradicting that is worse than silence.
            logger.warning("✗ Scan completed event went unanswered; leaving the run as it is")
        else:
            # The backend does not have it and nothing else will say so: the
            # checkpoint below stops a resume and the watchdog is cancelled.
            logger.warning(
                "✗ Failed to send scan completed event; closing the run so it does"
                " not sit in progress for ever"
            )
            _report_failed_bounded(
                "CompletedEventUndelivered",
                "the scan finished, but its completed event could not be delivered",
            )
        logger.info("")

        # Local scan finished cleanly -> flip the checkpoint to "completed" so the
        # next run starts fresh (won't resume), independent of the completed-event
        # send result above.
        discovery_cache.mark_run_completed()

        # Resolve any bare Claude connector UUIDs the backend still needs: read
        # this device's local session files and report real names + tools. Runs
        # as part of every discovery so it self-heals over time. Best-effort —
        # never let it affect the discovery run's outcome.
        try:
            # Best-effort, so it gets the deadline less the tail and stops short
            # of the watchdog rather than being killed at it.
            sent, failed, matched = run_sweep(
                args.domain, args.api_key,
                deadline=(run_deadline - tail_grace
                          if run_deadline is not None else None),
                send_hiding_key=nscurl_transport.send_hiding_key,
            )
            logger.info(f"Connector UUID sweep: resolved {sent}, failed {failed}, matched {matched}")
        except Exception as sweep_err:
            logger.debug(f"Connector UUID sweep failed: {sweep_err}")

        # Only after the completed event landed, so the backend compares against the scan just saved.
        if completed_sent and memory_fixes_pending:
            try:
                memory_fix.apply_pending_fixes(
                    args.domain, args.api_key, device_id, memory_fix_files,
                    deadline=(run_deadline - tail_grace if run_deadline is not None else None),
                )
            except Exception as fix_err:
                logger.warning(f"Memory file fixes failed: {fix_err}")

        if nscurl_transport.is_enabled() and nscurl_transport.failure_reason:
            report_to_sentry(
                RuntimeError(f"The scan used curl instead of nscurl: {nscurl_transport.failure_reason}"),
                {**sentry_ctx, "phase": "nscurl"}, level="warning",
                max_seconds=None if run_deadline is None else run_deadline - time.monotonic(),
            )

    except Exception as e:
        # Report the crash as a failed run (idempotent — the watchdog/signal
        # paths may have already reported, in which case this is a no-op).
        if _completed_attempted[0] and not _backend_lacks_the_outcome():
            logger.error("Not sending scan failed event - the outcome is already reported")
        elif device_id and run_id:
            logger.error("Sending scan failed event due to error...")
            _report_failed_bounded(type(e).__name__, str(e))
        else:
            logger.warning("Skipping scan failed event - device_id or run_id not initialized")

        report_to_sentry(e, {**sentry_ctx, "phase": "main", "why_curl": nscurl_transport.failure_reason})
        logger.error(f"Error: {e}", exc_info=True)
        sys.exit(1)
    finally:
        # Set FIRST so a watchdog Timer that fires in this teardown window
        # (cancel() doesn't stop an already-dispatched callback) no-ops in _abort
        # instead of os._exit(1)-ing over a clean finish.
        _finished[0] = True
        if not _aborting[0]:
            _disarm_exit_backstop()
        if _watchdog is not None:
            _watchdog.cancel()
        for _sig, _prev in _prev_signal_handlers.items():
            try:
                signal.signal(_sig, _prev)
            except (ValueError, OSError):
                pass
        try:
            _heartbeat_stop.set()
        except Exception:
            pass
        _stop_scan_heartbeat(_scan_heartbeat[0])
        if _have_lock:
            discovery_cache.release_lock()
        # Scoped to this run: a programmatic caller must not inherit the previous
        # run's device_id, nor have its events suppressed by a stale loopback domain.
        set_sentry_run_context({})


if __name__ == "__main__":
    main()
