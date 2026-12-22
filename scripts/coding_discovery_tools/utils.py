"""
Utility functions shared across the AI tools discovery system
"""

import contextlib
import copy
import functools
import json
import logging
import os
import platform
import random
import re
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, NamedTuple, Optional, Tuple

try:
    import pwd
except ImportError:
    pwd = None  # Not available on Windows

from .constants import AUTH_STATUS_TIMEOUT, COMMAND_TIMEOUT, CURSOR_DB_TIMEOUT, CURSOR_PLAN_KEY, DSCL_TIMEOUT, INVALID_SERIAL_VALUES, is_symlink_or_junction, KEYCHAIN_SERVICE_NAME, KEYCHAIN_TIMEOUT, MACOS_MIN_HUMAN_UID, is_skipped_windows_user_dir, MACOS_SKIP_USER_DIRS, NON_INTERACTIVE_SHELLS, VERSION_TIMEOUT
from .vscode_extension_helpers import VSCODE_EDITOR_KEYS, reset_vscode_registry_state, vscode_registry_state

logger = logging.getLogger(__name__)


def is_valid_serial(serial: str) -> bool:
    """
    Check if serial number is valid (not a placeholder value).
    
    Args:
        serial: Serial number to validate
        
    Returns:
        True if valid, False otherwise
    """
    return serial and serial.upper() not in INVALID_SERIAL_VALUES


def extract_version_number(text: str) -> Optional[str]:
    """
    Extract clean version number from text.
    
    Examples:
        '2.0.37 (Claude Code)' -> '2.0.37'
        'Version: 1.2.3' -> '1.2.3'
    
    Args:
        text: Text containing version information
        
    Returns:
        Version number string or None
    """
    if not text:
        return None

    # Try to extract version pattern (e.g., 2.0.37)
    version_match = re.search(r'(\d+\.\d+\.\d+)', text)
    if version_match:
        return version_match.group(1)

    # Fallback: return first line with digits
    for line in text.split('\n'):
        if any(char.isdigit() for char in line):
            return line.strip()

    return text.strip() if text.strip() else None


def _running_as_root() -> bool:
    if os.name == "nt":
        return _windows_process_is_elevated()
    return hasattr(os, "geteuid") and os.geteuid() == 0


def safe_exec_argv(command: list) -> Optional[list]:
    """``command`` with argv[0] resolved, or None when it is unsafe to run.

    Root-only: running your own binary as yourself escalates nothing, and gating it
    there would drop versions for ordinary Homebrew installs. On Windows only
    administrator-only folders pass: a profile or ProgramData binary is its user's to swap.
    """
    if not command or not _running_as_root() or not os.path.isabs(str(command[0])):
        return command
    resolved = os.path.realpath(str(command[0]))
    if platform.system() == "Windows":
        safe = _in_admin_only_windows_dir(resolved)
    else:
        safe = _is_safe_exec_path(resolved)
    if not safe:
        logger.debug(f"Refusing to execute {command[0]}: another account could have planted it")
        return None
    # Stem, not filename: npm ships claude as claude.exe.
    named = os.path.normcase(Path(str(command[0])).name)
    resolved_name = os.path.normcase(Path(resolved).name)
    if resolved_name != named and Path(resolved_name).stem != Path(named).stem:
        logger.debug(f"Refusing to execute {command[0]}: resolves to {Path(resolved).name}")
        return None
    return [resolved, *command[1:]]


def _in_admin_only_windows_dir(path: str) -> bool:
    """True if ``path`` is under Program Files or System32 and only admins can write it or any folder up to that root."""
    from .windows_extraction_helpers import _under
    roots = _trusted_program_files_roots()
    system_dir = _windows_system_dir()
    if system_dir:
        roots.append(system_dir)
    root = next((root for root in roots if _under(path, root)), None)
    if root is None:
        return False
    target = path
    while _under(target, root):
        if not _only_admins_can_write(target):
            return False
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    return True


def _trusted_program_files_roots() -> List[str]:
    """Program Files roots from HKLM, which the launching process's environment cannot redefine."""
    try:
        import winreg
        roots = []
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion",
                            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            for name in ("ProgramW6432Dir", "ProgramFilesDir", "ProgramFilesDir (x86)"):
                try:
                    value, kind = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                # REG_EXPAND_SZ would need the environment to expand.
                if kind == winreg.REG_SZ and value:
                    roots.append(value)
        return roots
    except (ImportError, OSError):
        return []


# SYSTEM, Administrators, TrustedInstaller.
_WINDOWS_ADMIN_SIDS = frozenset((
    "S-1-5-18", "S-1-5-32-544", "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"))
# Write data, append data or add subfolder, delete child, delete, write DACL, write owner, generic all, generic write.
_WINDOWS_WRITE_RIGHTS = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000


def _only_admins_can_write(path: str) -> bool:
    """True if an admin SID owns ``path`` and no other SID holds a write right on it. Fails closed."""
    try:
        import ctypes
        from ctypes import wintypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        void_p = ctypes.POINTER(ctypes.c_void_p)
        advapi32.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                                   void_p, void_p, void_p, void_p, void_p]
        advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
        advapi32.GetAce.argtypes = [ctypes.c_void_p, wintypes.DWORD, void_p]
        advapi32.GetAce.restype = wintypes.BOOL
        advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, void_p]
        advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        def sid_text(sid) -> Optional[str]:
            text = ctypes.c_void_p()
            if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                return None
            try:
                return ctypes.wstring_at(text.value)
            finally:
                kernel32.LocalFree(text)

        owner, dacl, descriptor = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
        # SE_FILE_OBJECT; OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION.
        if advapi32.GetNamedSecurityInfoW(path, 1, 0x1 | 0x4, ctypes.byref(owner), None,
                                          ctypes.byref(dacl), None, ctypes.byref(descriptor)):
            return False
        try:
            # A null DACL grants everyone full access.
            if sid_text(owner) not in _WINDOWS_ADMIN_SIDS or not dacl.value:
                return False
            ace_count = ctypes.cast(dacl.value + 4, ctypes.POINTER(wintypes.WORD)).contents.value
            for index in range(ace_count):
                ace = ctypes.c_void_p()
                if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                    return False
                ace_type, ace_flags = ctypes.cast(ace.value, ctypes.POINTER(ctypes.c_ubyte * 2)).contents
                # Inherit-only and deny entries grant nothing on this object.
                if ace_flags & 0x8 or ace_type in (1, 6, 10):
                    continue
                if ace_type not in (0, 9):
                    return False
                mask = ctypes.cast(ace.value + 4, ctypes.POINTER(wintypes.DWORD)).contents.value
                if mask & _WINDOWS_WRITE_RIGHTS and sid_text(ace.value + 8) not in _WINDOWS_ADMIN_SIDS:
                    return False
            return True
        finally:
            kernel32.LocalFree(descriptor)
    except (OSError, ValueError, AttributeError):
        return False


def safe_shell_argv(command: list) -> Optional[list]:
    """``command`` for a Windows ``shell=True`` probe, or None when an elevated scan must not run it.

    Elevated, argv[0] is resolved here and run by path, so cmd.exe cannot pick a different file.
    """
    if not command or platform.system() != "Windows" or not _running_as_root():
        return command
    found = shutil.which(str(command[0]))
    # cmd.exe reads & | < > ^ % " in an unquoted path as syntax, so such a path is skipped rather than run.
    if not found or any(c in found for c in '&|<>^%"'):
        return None
    return safe_exec_argv([os.path.abspath(found), *command[1:]])


def run_command(command: list, timeout: int = COMMAND_TIMEOUT) -> Optional[str]:
    """
    Run a shell command and return its output.

    Args:
        command: Command and arguments as list
        timeout: Command timeout in seconds

    Returns:
        Command output as string or None if failed
    """
    command = safe_exec_argv(command)
    if command is None:
        return None
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except Exception as e:
        logger.debug(f"Command {command} failed: {e}")
    return None


def run_command_status(command: list, timeout: int = COMMAND_TIMEOUT) -> Tuple[Optional[str], bool]:
    """``(output, ran)`` — like ``run_command``, but says whether it got to run.

    ``run_command`` returns None both for a clean search that matched nothing and
    for a timeout, so a caller cannot tell absence from ignorance. ``ran`` is True
    only for a clean exit-zero run, so a caller may read an empty output as absence.
    """
    command = safe_exec_argv(command)
    if command is None:
        return None, False
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        logger.debug(f"Command {command} failed: {e}")
        return None, False
    if result.returncode != 0:
        logger.debug(f"Command {command} exited {result.returncode}")
        return None, False
    return (result.stdout.strip() or None), True


LOGIN_SHELL_TIMEOUT = 10
LOGIN_SHELL_TOOLS = ("claude", "junie", "cursor-agent", "copilot")
_MARKER = "__unbound__"

_login_shell_cache: Dict[str, Dict[str, str]] = {}
_safe_helper_cache: Dict[str, Optional[str]] = {}


def _safe_helper(name: str) -> Optional[str]:
    """Absolute path for a helper we exec as root, or None if PATH offers no safe one.

    These run before any privilege drop, so a bare name would let root's own PATH
    decide what executes. Skipping beats falling back to the bare name.
    """
    if name not in _safe_helper_cache:
        _safe_helper_cache[name] = _which_no_cwd(name)
    return _safe_helper_cache[name]


def _login_shell_owner(user_home: Path):
    """passwd entry for ``user_home``, only when that account's own home IS this path."""
    try:
        entry = pwd.getpwuid(user_home.stat().st_uid)
    except (KeyError, PermissionError, OSError) as e:
        logger.debug(f"No passwd entry for {user_home}: {e}")
        return None
    try:
        if os.path.realpath(entry.pw_dir) != os.path.realpath(str(user_home)):
            logger.debug(f"{user_home} is owned by {entry.pw_name}, whose home is elsewhere")
            return None
    except OSError:
        return None
    return entry


def user_login_shell_tool_path(tool: str, user_home: Path) -> Optional[str]:
    """Absolute path ``user_home``'s own login shell resolves for ``tool``, else None.

    Root-only: a non-root scan already has the ``which`` backstop.
    """
    if platform.system() == "Windows" or pwd is None or not _running_as_root():
        return None

    key = str(user_home)
    if key not in _login_shell_cache:
        _login_shell_cache[key] = _resolve_login_shell_tools(user_home)
    return _login_shell_cache[key].get(tool)


def _resolve_login_shell_tools(user_home: Path) -> Dict[str, str]:
    entry = _login_shell_owner(user_home)
    if entry is None:
        return {}

    sudo = _safe_helper("sudo")
    if sudo is None:
        logger.debug("No safe sudo on PATH; skipping the login-shell lookup")
        return {}

    # Marker-prefixed so profile banner output cannot be mistaken for a path.
    # PATH first: when a tool resolves to a shim, that PATH is what gets walked
    # for the real install -- the scanner's own PATH would name the wrong owner.
    script = "; ".join(
        [f'printf "{_MARKER}PATH\\t%s\\n" "$PATH"']
        + [f'p=$(command -v {tool} 2>/dev/null) && printf "{_MARKER}%s\\t%s\\n" {tool} "$p"'
           for tool in LOGIN_SHELL_TOOLS]
    )
    try:
        result = subprocess.run(
            [sudo, "-n", "-u", entry.pw_name, "-i", "sh", "-c", script],
            capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=LOGIN_SHELL_TIMEOUT,
        )
    except Exception as e:
        logger.debug(f"Login-shell lookup as {entry.pw_name} failed: {e}")
        return {}

    found: Dict[str, str] = {}
    user_path = ""
    for line in result.stdout.splitlines():
        if not line.startswith(_MARKER) or "\t" not in line:
            continue
        tool, _, path = line[len(_MARKER):].partition("\t")
        if tool == "PATH":
            user_path = path.strip()
            continue
        resolved = Path(path.strip())
        # The name as given, so a profile cannot rename another binary as a tool.
        if resolved.name != tool:
            logger.debug(f"Login shell answered {tool} with {resolved.name}; ignoring")
            continue
        try:
            if is_session_temp_path(str(resolved)):
                # A shim first on the user's PATH hides the real install behind
                # it, so keep walking that PATH rather than losing the tool.
                recovered = _next_real_install_on_path(tool, user_path)
                if not recovered:
                    logger.debug(f"Login shell answered {tool} with a session shim")
                    continue
                resolved = Path(recovered)
            # Applies to the shell's own answer and to anything the walk found,
            # so a link inside temp is stored as its target here too.
            resolved = Path(_stable_path(str(resolved)))
            # Ownership on the target, not the link: the candidate loops reject
            # another account's install and this must not add it back. Resolved
            # after any shim recovery, so it describes what gets stored.
            real = Path(os.path.realpath(str(resolved)))
            if (resolved.is_absolute() and real.is_file() and os.access(str(real), os.X_OK)
                    and machine_global_binary_owned_by_user(real, user_home)):
                found[tool] = str(resolved)
            else:
                logger.debug(f"Login shell gave an unusable path for {tool}: {path!r}")
        except (PermissionError, OSError) as e:
            logger.debug(f"Could not stat {path!r} for {tool}: {e}")
    if not found:
        logger.debug(f"Login shell resolved no tools for {entry.pw_name} (rc={result.returncode})")
    return found


def resolve_npm_global_tool_bin(
    tool: str, user_home: Path, is_root: bool
) -> Optional[str]:
    """Resolve the install path of an npm-global Node CLI (e.g. ``gemini``,
    ``openclaw``) whose real binary lives at ``<npm global prefix>/bin/<tool>``.

    The npm global prefix varies (Homebrew node, nvm, pnpm), so we resolve it
    dynamically with ``npm prefix -g`` AND probe a set of static fallbacks.

    GUARD (cross-user FP class fixed in commit 93b5fc2): ``npm prefix -g``
    resolves the SCANNER's npm config — under a root/MDM multi-user scan that is
    NOT the target user's prefix, so honouring it would attribute the scanner's
    install to a user who has only residue. The ``npm prefix -g`` probe and the
    machine-global ``/opt/homebrew/bin`` fallback are therefore gated behind
    ``not is_root``. The ``user_home``-relative fallbacks (``~/.npm-global/bin``,
    nvm under ``user_home``, pnpm under ``user_home``) are correctly scoped to
    the user and stay unconditional. Never raises.

    Args:
        tool: The CLI/binary name (e.g. ``"gemini"`` / ``"openclaw"``).
        user_home: Home dir of the user being scanned.
        is_root: Whether the scan is running as root/SYSTEM.

    Returns:
        Absolute path to the resolved executable as a string, or None.
    """
    candidates: List[Path] = []

    # 1. Dynamic npm global prefix — SCANNER-scoped, so non-root only.
    if not is_root:
        prefix = _npm_global_prefix()
        if prefix:
            candidates.append(Path(prefix) / "bin" / tool)

    # 2. Machine-global Homebrew prefix — non-root only (shared install).
    if not is_root:
        candidates.append(Path("/opt/homebrew/bin") / tool)

    # 3. user_home-relative fallbacks — always safe (scoped to this user).
    candidates.append(user_home / ".npm-global" / "bin" / tool)
    candidates.append(user_home / ".local" / "share" / "pnpm" / tool)  # pnpm global
    candidates.append(user_home / "Library" / "pnpm" / tool)  # pnpm global, macOS
    candidates.append(user_home / ".volta" / "bin" / tool)
    candidates.append(user_home / ".asdf" / "shims" / tool)
    for versions_dir, rel in (
        (user_home / ".nvm" / "versions" / "node", ("bin",)),
        (user_home / ".local" / "share" / "fnm" / "node-versions", ("installation", "bin")),
        (user_home / ".local" / "share" / "mise" / "installs" / "node", ("bin",)),
    ):
        try:
            if not versions_dir.exists():
                continue
            for version_dir in sorted(versions_dir.iterdir()):
                try:
                    if version_dir.is_dir():
                        candidates.append(version_dir.joinpath(*rel, tool))
                except (PermissionError, OSError):
                    continue
        except (PermissionError, OSError) as e:
            logger.debug(f"Could not enumerate {versions_dir} for {tool}: {e}")

    for candidate in candidates:
        try:
            if candidate.exists() and os.access(str(candidate), os.X_OK):
                return str(candidate)
        except (PermissionError, OSError):
            continue

    return None


# Diagnostic only — never a detection gate. These dirs survive uninstall and are
# written by other surfaces, which is why detection moved to the binary. On a
# ZERO-tool scan their presence separates "machine has no AI tooling" from "a tool
# ran here and we missed its binary".
_TOOL_CONFIG_DIRS = (
    ".claude", ".codex", ".copilot", ".cursor", ".augment",
    ".gemini", ".windsurf", ".junie", ".openclaw",
)


def tool_config_dirs_present(user_home: Path) -> List[str]:
    """Names of AI-tool config dirs under ``user_home``. Never raises."""
    found = []
    for name in _TOOL_CONFIG_DIRS:
        try:
            if (user_home / name).is_dir():
                found.append(name.lstrip("."))
        except (PermissionError, OSError):
            continue
    return found


# Where each platform keeps a VS Code-family editor's per-user data dir.
_VSCODE_USER_DATA_BASE = {
    "Darwin": ("Library", "Application Support"),
    "Windows": ("AppData", "Roaming"),
    "Linux": (".config",),
}

def vscode_editors_present(user_home: Path) -> List[str]:
    """VS Code-family editors with a user-data dir under ``user_home``. Never raises.

    Diagnostic only. On a ZERO-tool scan it separates "no editor on this machine"
    from "editor in use and we missed its Copilot extension", so a path it could
    not read is reported as ``unreadable`` rather than as absence.
    """
    base = _VSCODE_USER_DATA_BASE.get(platform.system())
    if base is None:
        return []
    found = []
    for editor in VSCODE_EDITOR_KEYS:
        path = user_home.joinpath(*base, editor, "User")
        try:
            # os.stat, not is_dir(): 3.14 returns False for an unreadable path.
            if stat.S_ISDIR(os.stat(path).st_mode):
                found.append(editor)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as e:
            logger.debug("Could not read VS Code user data dir %s: %s", path, e, exc_info=True)
            if "unreadable" not in found:
                found.append("unreadable")
    return found


# A tool's own session files prove it RAN on this machine. A config dir does not:
# our installer creates ~/.claude, ~/.codex and ~/.copilot on every managed device,
# which is why detection moved to the binary in the first place. Bounded, because
# workspaceStorage holds one dir per workspace and the scan runs under a watchdog.
SESSION_EVIDENCE_MAX_AGE_DAYS = 30
_EVIDENCE_DIR_CAP = 300
# Copilot Chat writes transcripts under the stable and Insiders channels only.
_VSCODE_CHAT_EDITORS = ("Code", "Code - Insiders")


def _descend_without_redirect(base: Path, *parts) -> Optional[Path]:
    """``base`` joined with ``parts``, or None when ANY component is a link or junction.

    Checked one component at a time on purpose: ``lstat`` resolves a path's ancestors
    transparently, so a guard on the leaf alone sees nothing when the redirect sits at
    ``Library``, ``Application Support``, ``.config``, ``AppData``, ``Roaming`` or
    ``Code``. An unprivileged account can plant one of those and, during a root scan,
    hand another profile's tree to this probe under its own lexical path.
    """
    current = base
    for part in parts:
        current = current / part
        if is_symlink_or_junction(current):
            logger.debug("Not descending into %s: redirected at %s", base, current)
            return None
    return current


def _newest_dirs_first(directory: Path, cap: int = _EVIDENCE_DIR_CAP) -> List[Path]:
    """Real subdirectories of ``directory``, newest first, capped. Never raises.

    Sorted rather than left in ``scandir`` order: this backs a LAST-RESORT probe, so
    the one workspace holding a recent transcript must not fall outside the cap on
    the luck of filesystem ordering — missing it leaves a live install reported
    absent, and absent is prunable. Links and junctions are skipped: under a
    privileged all-users scan, a workspace redirected outside the home would
    attribute another user's tool to this one.
    """
    if is_symlink_or_junction(directory):
        return []
    entries = []
    try:
        with os.scandir(directory) as scan:
            for entry in scan:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if is_symlink_or_junction(entry.path):
                        continue
                    entries.append((entry.stat(follow_symlinks=False).st_mtime, Path(entry.path)))
                except OSError:
                    continue
    except (PermissionError, OSError):
        return []
    entries.sort(key=lambda pair: pair[0], reverse=True)
    if len(entries) > cap:
        logger.debug("Reading the %d newest of %d entries under %s", cap, len(entries), directory)
    return [path for _, path in entries[:cap]]


def _has_recent_file(directory: Path, pattern: str, cutoff: float) -> bool:
    """True when ``directory`` holds a real file matching ``pattern`` modified since
    ``cutoff``. Links are skipped, for the same redirect reason. Never raises."""
    if is_symlink_or_junction(directory):
        return False
    try:
        for path in directory.glob(pattern):
            try:
                if is_symlink_or_junction(path):
                    continue
                st = os.stat(path)
                if stat.S_ISREG(st.st_mode) and st.st_mtime >= cutoff:
                    return True
            except (PermissionError, OSError):
                continue
    except (PermissionError, OSError):
        pass
    return False


def copilot_chat_evidence(user_home: Path,
                          max_age_days: int = SESSION_EVIDENCE_MAX_AGE_DAYS) -> Optional[Path]:
    """The VS Code ``User`` dir whose Copilot Chat transcripts were written recently.

    ``workspaceStorage/<id>/GitHub.copilot-chat/transcripts/*.jsonl`` is written by the
    Copilot Chat extension itself, so a fresh one proves the extension ran here even
    when neither the marketplace registry nor the app bundle can be read. The mtime
    bound is what keeps it from resurrecting an uninstalled extension, whose
    workspaceStorage survives removal (microsoft/vscode#119022).
    """
    base = _VSCODE_USER_DATA_BASE.get(platform.system())
    if base is None:
        return None
    cutoff = time.time() - (max_age_days * 86400)
    for editor in _VSCODE_CHAT_EDITORS:
        user_dir = _descend_without_redirect(user_home, *base, editor, "User")
        if user_dir is None:
            continue
        for workspace in _newest_dirs_first(user_dir / "workspaceStorage"):
            transcripts = _descend_without_redirect(workspace, "GitHub.copilot-chat", "transcripts")
            if transcripts is not None and _has_recent_file(transcripts, "*.jsonl", cutoff):
                return user_dir
    return None


def copilot_chat_evidence_row(user_home: Path) -> List[Dict]:
    """One Copilot Chat row backed by recent transcripts, or ``[]``. Never raises.

    Last resort, after both the marketplace registry and the app bundle come back
    empty. Reporting nothing there marks a live install absent, and an absent install
    is prunable — so a user whose editor we cannot read drops out of inventory.
    """
    user_dir = copilot_chat_evidence(user_home)
    if user_dir is None:
        return []
    return [{
        "name": "GitHub Copilot Chat (VS Code)",
        "version": "unknown",
        "publisher": "GitHub",
        # The editor's User dir, not the transcript's workspace dir: install_path is
        # part of the manifest identity, so a per-workspace path would churn the row.
        "install_path": str(user_dir),
    }]


def copilot_cli_sessions_recent(copilot_dir: Path,
                                max_age_days: int = SESSION_EVIDENCE_MAX_AGE_DAYS) -> bool:
    """True when the Copilot CLI wrote a session under ``copilot_dir`` recently.

    ``session-state/<id>/events.jsonl`` is written by the CLI itself; the presence of
    ``~/.copilot`` alone is not evidence of anything but our own installer.

    One leaf check is the whole chain here, unlike the VS Code probe: ``copilot_dir``
    is ``<user_home>/.copilot``, a single component below the home. A ``COPILOT_HOME``
    override can point elsewhere, but ``_resolve_copilot_dir`` honours it only for the
    running user's own home, so it redirects nobody but its owner.
    """
    if is_symlink_or_junction(copilot_dir):
        return False
    cutoff = time.time() - (max_age_days * 86400)
    for session in _newest_dirs_first(copilot_dir / "session-state"):
        if _has_recent_file(session, "events.jsonl", cutoff):
            return True
    return False


def fail_if_anomalous(user_home, detail: str) -> None:
    """Raise only when this scan had any business reading ``user_home``.

    A denied read leaves presence unknown, and raising is what marks the scan
    incomplete so nothing is pruned from it. But an unprivileged scan cannot read a
    sibling home at all, macOS homes are 0700, so raising there would mark every scan
    on every multi-user box incomplete and nothing would ever be pruned.
    """
    privileged = _windows_process_is_elevated() if platform.system() == "Windows" else _is_root()
    if privileged or _is_scanning_users_own_home(Path(user_home)):
        raise PermissionError(detail)
    logger.debug("Read denied under %s; expected for another user's home", user_home)


def claude_code_sessions_recent(claude_dir: Path,
                                max_age_days: int = SESSION_EVIDENCE_MAX_AGE_DAYS) -> bool:
    """True when Claude Code wrote a session under ``claude_dir`` recently.

    ``projects/<slug>/<id>.jsonl`` is written by Claude Code itself. ``~/.claude``
    alone is not evidence: it holds settings and MCP config, survives an uninstall,
    and our installer creates it on every managed device.
    """
    if is_symlink_or_junction(claude_dir):
        return False
    cutoff = time.time() - (max_age_days * 86400)
    for project in _newest_dirs_first(claude_dir / "projects"):
        if _has_recent_file(project, "*.jsonl", cutoff):
            return True
    return False


def _real_subdirs(directory: Path) -> Tuple[List[Path], bool]:
    """``(subdirectories, unreadable)``: links skipped, and any entry or listing we
    could not read reported rather than dropped. Never raises."""
    found, unreadable = [], False
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                try:
                    os.lstat(entry.path)
                except FileNotFoundError:
                    continue
                except OSError:
                    unreadable = True
                    continue
                if not is_symlink_or_junction(entry.path) and entry.is_dir(follow_symlinks=False):
                    found.append(Path(entry.path))
    except FileNotFoundError:
        pass
    except OSError:
        unreadable = True
    return found, unreadable


def cowork_sessions_recent(user_home: Path, sessions_dir: Path,
                           max_age_days: int = SESSION_EVIDENCE_MAX_AGE_DAYS) -> Optional[bool]:
    """Whether Claude Desktop wrote a Cowork session under ``sessions_dir`` recently;
    None when a folder or file on the way could not be read, which is not absence.

    ``<account>/<org>/local_<id>.json`` is written by the app for each session, so a
    fresh one proves Cowork ran even when its bundle is somewhere we do not probe. The
    sessions tree alone is not evidence: it survives an uninstall.
    """
    try:
        sessions_dir = _descend_without_redirect(user_home, *sessions_dir.relative_to(user_home).parts)
    except ValueError:
        return False
    if sessions_dir is None:
        return False
    cutoff = time.time() - (max_age_days * 86400)
    accounts, unknown = _real_subdirs(sessions_dir)
    for account in accounts:
        orgs, denied = _real_subdirs(account)
        unknown = unknown or denied
        for org in orgs:
            try:
                with os.scandir(org) as entries:
                    for entry in entries:
                        if not (entry.name.startswith("local_") and entry.name.endswith(".json")):
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        except OSError:
                            unknown = True
                            continue
                        if stat.S_ISREG(st.st_mode) and st.st_mtime >= cutoff:
                            return True
            except FileNotFoundError:
                continue
            except OSError:
                unknown = True
    return None if unknown else False


def dir_state(path) -> str:
    """``present``, ``absent`` or ``unreadable`` for a directory. Never raises.

    os.stat, not Path.exists(): 3.14 returns False for an unreadable path, so a
    denied directory would otherwise report as an absent tool.
    """
    try:
        return "present" if stat.S_ISDIR(os.stat(path).st_mode) else "absent"
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return "absent"
    except OSError:
        return "unreadable"


# Where each platform keeps the per-user application data every detector reads.
_USER_DATA_DIR = {"Darwin": "Library", "Windows": "AppData", "Linux": ".config"}


def _listable_state(path) -> str:
    """``present``, ``absent`` or ``unreadable`` for a directory we must LIST.

    Listing, not stat: a 0700 directory still stats fine from outside, so only an
    attempted read distinguishes denied from empty.
    """
    try:
        with os.scandir(path) as entries:
            next(iter(entries), None)
        return "present"
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unreadable"


def home_is_readable(user_home) -> bool:
    """Whether the scan can see everything it must read for this user. Never raises.

    Not the home alone: a macOS home is listable by its group while ``Library``
    inside it is 0700, so a home-level check would call a user covered whose tool
    data we cannot reach. Only a denial disqualifies — a home or data dir that is
    not there holds nothing we could have missed.
    """
    user_home = Path(user_home)
    paths = [user_home]
    data_dir = _USER_DATA_DIR.get(platform.system())
    if data_dir is not None:
        paths.append(user_home / data_dir)
    return all(_listable_state(path) != "unreadable" for path in paths)


def wsl_distros_present(user_home: Path) -> List[str]:
    """Names of WSL distros installed for ``user_home``. Never raises.

    WSL2 keeps the distro in ``LocalState/ext4.vhdx``, WSL1 in ``LocalState/rootfs``.
    One relocated by ``wsl --import`` is not found.
    """
    found = []
    try:
        packages = user_home / "AppData" / "Local" / "Packages"
        for package in packages.iterdir():
            try:
                state = package / "LocalState"
                if (state / "ext4.vhdx").exists() or (state / "rootfs").is_dir():
                    found.append(package.name.split("_")[0])
            except (PermissionError, OSError):
                continue
    except (PermissionError, OSError):
        pass
    return found


def newest_tool_config_dir_age_days(user_homes) -> Optional[int]:
    """Days since the most recently touched AI-tool config dir across ``user_homes``.

    Separates uninstall residue (old) from a tool in active use whose binary we
    failed to resolve (recent). None when no config dir is readable.
    """
    newest = None
    for user_home in user_homes:
        for name in _TOOL_CONFIG_DIRS:
            try:
                mtime = (Path(user_home) / name).stat().st_mtime
            except (PermissionError, OSError):
                continue
            if newest is None or mtime > newest:
                newest = mtime
    if newest is None:
        return None
    return max(0, int((time.time() - newest) // 86400))


_PATH_TAG_MAX_CHARS = 180


def windows_user_path_dirs() -> str:
    """Loaded users' PATH directories, profile-relative, for the no-tools tag.

    An over-budget entry is skipped, not a stopping point: ending the loop would
    let one long entry hide every short candidate behind it.
    """
    if platform.system() != "Windows":
        return ""
    from .windows_extraction_helpers import registry_user_path_dirs
    out, used = [], 0
    for entry in registry_user_path_dirs():
        if used + len(entry) + 1 > _PATH_TAG_MAX_CHARS:
            continue
        out.append(entry)
        used += len(entry) + 1
    return ",".join(out)


_SURFACE_MAX_HOMES = 5
_SURFACE_MAX_NAMES = 120
_SURFACE_MAX_NAME_CHARS = 64
_SURFACE_MAX_TOTAL_CHARS = 8000


def _install_surface_roots(user_homes) -> List[Tuple[str, Path]]:
    """(label, path) install surfaces for this platform. Labels carry no username.

    Signal before noise: the shared char budget is spent in this order, and
    AppData\\Local is hundreds of cache entries, so listing it per home ahead of
    the rest would starve the later homes entirely.
    """
    system = platform.system()
    roots: List[Tuple[str, Path]] = []
    bulk: List[Tuple[str, Path]] = []
    if system == "Windows":
        # Env vars, not a literal C:\ — a D:\Program Files install is invisible otherwise.
        for label, var in (("ProgramFiles", "ProgramW6432"),
                           ("ProgramFiles", "ProgramFiles"),
                           ("ProgramFiles(x86)", "ProgramFiles(x86)")):
            value = os.environ.get(var)
            if value:
                roots.append((label, Path(value)))
    elif system == "Darwin":
        roots.append(("/Applications", Path("/Applications")))

    for index, user_home in enumerate(list(user_homes)[:_SURFACE_MAX_HOMES]):
        user_home = Path(user_home)
        suffix = f"#{index}" if index else ""
        if system == "Windows":
            local = user_home / "AppData" / "Local"
            # Programs joins its parent: every per-user editor install lands inside it.
            roots.append((f"LocalAppData\\Programs{suffix}", local / "Programs"))
            roots.append((f"Roaming{suffix}", user_home / "AppData" / "Roaming"))
            bulk.append((f"LocalAppData{suffix}", local))
        elif system == "Darwin":
            roots.append((f"~/Applications{suffix}", user_home / "Applications"))
    return roots + bulk


def install_surface_listing(user_homes) -> Tuple[Dict, int, bool]:
    """Top-level names in the OS install surfaces, for the zero-tool event. Never raises.

    A name here that we did not report is a path bug, not an empty machine. The
    caller wraps the whole event, so a raise would drop the other discriminators too.
    """
    surfaces: Dict[str, Dict] = {}
    total = 0
    truncated = False
    try:
        used_chars = 0
        seen_paths = set()
        for label, path in _install_surface_roots(user_homes):
            try:
                resolved = os.path.realpath(path)
            except OSError:
                resolved = str(path)
            if resolved in seen_paths or label in surfaces:
                continue
            seen_paths.add(resolved)
            names: List[str] = []
            count = 0
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        count += 1
                        name = entry.name[:_SURFACE_MAX_NAME_CHARS]
                        if (len(names) >= _SURFACE_MAX_NAMES
                                or used_chars + len(name) + 1 > _SURFACE_MAX_TOTAL_CHARS):
                            truncated = True
                            continue
                        names.append(name)
                        used_chars += len(name) + 1
                state = "present"
            except (FileNotFoundError, NotADirectoryError):
                state = "absent"
            except OSError:
                state = "unreadable"
            surfaces[label] = {"state": state, "n": count, "names": sorted(names)}
            total += count
    except Exception as surface_err:
        logger.debug(f"Install-surface listing failed: {surface_err}")
    return surfaces, total, truncated


def windows_program_files_roots() -> List[Path]:
    """Machine-wide install roots, from the environment so a non-C: install counts."""
    roots, seen = [], set()
    for var in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)"):
        value = os.environ.get(var)
        if not value:
            continue
        key = os.path.normcase(value.rstrip("\\"))
        if key in seen:
            continue
        seen.add(key)
        roots.append(Path(value))
    return roots


_NVM_WINDOWS_VERSION_DIR = re.compile(r"^v?\d+(?:\.\d+)*\Z")


def windows_node_manager_shims(user_home: Path, tool: str) -> List[Path]:
    """``user_home``-relative shims for Windows Node managers that move the npm global prefix."""
    roots = [
        user_home / "AppData" / "Local" / "Volta" / "bin",
        user_home / "AppData" / "Local" / "pnpm",
    ]
    try:
        nvm_root = user_home / "AppData" / "Roaming" / "nvm"
        # Version dirs only: the shim is probed under shell=True and `&`/`^` are legal in dir names.
        roots.extend(
            d for d in sorted(nvm_root.iterdir())
            if d.is_dir() and _NVM_WINDOWS_VERSION_DIR.match(d.name)
        )
    except (PermissionError, OSError) as e:
        logger.debug(f"Could not enumerate nvm-windows dirs for {tool}: {e}")

    return [root / f"{tool}{ext}" for root in roots for ext in (".cmd", ".exe")]


def machine_global_binary_owned_by_user(candidate: Path, user_home: Path) -> bool:
    """Under a root/MDM multi-user scan, decide whether a MACHINE-GLOBAL binary
    (Homebrew / /usr/local / /usr/bin) should be attributed to ``user_home``.

    - Owned by a REGULAR user (Homebrew on macOS and manual /usr/local installs
      are owned by the installing user): attribute to that owner ONLY — this is
      what prevents one user's install fanning out to every user (the 93b5fc2
      cross-user FP).
    - Owned by ROOT/system (uid 0, e.g. /usr/bin/claude from apt/dnf): genuinely
      system-wide and available to every user, so attribute to whoever is being
      scanned.

    Compared by uid against the home's own uid. Resolving the owner to a home
    PATH instead fails closed when the binary is genuinely theirs: a directory
    account with no local passwd record, a home that is not ``/Users/<dirname>``,
    or the Data-volume firmlink that ``resolve()`` does not collapse.

    POSIX only, by caller: ``machine_global`` is empty on Windows so nothing
    reaches here. Do not add a Windows caller — ``st_uid`` is always 0 there,
    indistinguishable from a root-owned system-wide binary, so every shared
    binary would be attributed to every user.

    Never raises: any stat failure returns False (do not attribute).

    Args:
        candidate: Absolute path to a machine-global binary.
        user_home: Home dir of the user currently being scanned.

    Returns:
        True if the binary should be attributed to ``user_home``, else False.
    """
    try:
        uid = os.stat(str(candidate)).st_uid
    except (OSError, PermissionError):
        return False
    if uid == 0:
        return True  # system-wide -> available to every scanned user
    try:
        owned = uid == os.stat(str(user_home)).st_uid
    except (OSError, PermissionError):
        record_rejected_binary(candidate, "home_stat_failed")
        return False
    if not owned:
        record_rejected_binary(candidate, "owner_mismatch")
    return owned


@functools.lru_cache(maxsize=1)
def in_container() -> bool:
    """Best-effort detection of whether we're running inside a container.

    Combines several signals because no single one is reliable across runtimes
    and kernels:
      - ``/.dockerenv`` / ``/run/.containerenv`` — Docker / Podman runtime markers.
      - root filesystem mounted as ``overlay`` — cgroup-version-agnostic.
      - ``/proc/1/cgroup`` docker/lxc/kube markers — cgroup v1 ONLY (v2 shows
        ``0::/`` from inside, so this is a fallback, not the primary check).

    This is for honest behavioural branching, not security — every marker here
    is forgeable by whoever controls the container. Result is cached for the
    process lifetime.
    """
    try:
        if os.path.exists("/.dockerenv") or os.path.exists("/run/.containerenv"):
            return True
    except OSError:
        pass

    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[1] == "/" and parts[2] == "overlay":
                    return True
    except OSError:
        pass

    try:
        with open("/proc/1/cgroup", encoding="utf-8") as f:
            blob = f.read()
        if any(marker in blob for marker in ("/docker", "/lxc", "kubepods", "/containerd")):
            return True
    except OSError:
        pass

    return False


class DsclBatchData(NamedTuple):
    uid_map: Dict[str, int]
    shell_map: Dict[str, str]
    hidden_set: FrozenSet[str]


def _parse_dscl_list_output(output: Optional[str]) -> Dict[str, str]:
    """Parse ``dscl . -list`` output into {username: value}."""
    if not output:
        return {}
    result: Dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            result[parts[0]] = parts[-1]
    return result


def _fetch_dscl_batch_data() -> DsclBatchData:
    """Fetch UID, shell, and IsHidden data for all users in 3 bulk dscl calls.

    Each query is independently try/excepted — a single failure yields
    an empty map for that attribute while the others remain populated.
    """
    uid_map: Dict[str, int] = {}
    shell_map: Dict[str, str] = {}
    hidden_set: FrozenSet[str] = frozenset()

    try:
        raw = run_command(["dscl", ".", "-list", "/Users", "UniqueID"], timeout=DSCL_TIMEOUT)
        for name, val in _parse_dscl_list_output(raw).items():
            try:
                uid_map[name] = int(val)
            except ValueError:
                pass
    except Exception as exc:
        logger.debug(f"Batch dscl UniqueID query failed: {exc}")

    try:
        raw = run_command(["dscl", ".", "-list", "/Users", "UserShell"], timeout=DSCL_TIMEOUT)
        shell_map = _parse_dscl_list_output(raw)
    except Exception as exc:
        logger.debug(f"Batch dscl UserShell query failed: {exc}")

    try:
        raw = run_command(["dscl", ".", "-list", "/Users", "IsHidden"], timeout=DSCL_TIMEOUT)
        hidden_set = frozenset(
            name for name, val in _parse_dscl_list_output(raw).items() if val == "1"
        )
    except Exception as exc:
        logger.debug(f"Batch dscl IsHidden query failed: {exc}")

    return DsclBatchData(uid_map=uid_map, shell_map=shell_map, hidden_set=hidden_set)


def _is_human_user_macos(username: str, batch_data: DsclBatchData) -> bool:
    """Check if a macOS username is a real human user using batch dscl data.

    Empty maps (from failed batch queries) cause that check to pass through.
    """
    try:
        if batch_data.uid_map and username not in batch_data.uid_map:
            logger.debug(f"Filtering user '{username}': not in uid_map")
            return False
    except Exception as exc:
        logger.debug(f"uid_map lookup failed for '{username}': {exc}")

    try:
        uid = batch_data.uid_map.get(username)
        if uid is not None and uid < MACOS_MIN_HUMAN_UID:
            logger.debug(f"Filtering user '{username}': UID {uid} < {MACOS_MIN_HUMAN_UID}")
            return False
    except Exception as exc:
        logger.debug(f"UID check failed for '{username}': {exc}")

    try:
        shell = batch_data.shell_map.get(username)
        if shell in NON_INTERACTIVE_SHELLS:
            logger.debug(f"Filtering user '{username}': non-interactive shell {shell}")
            return False
    except Exception as exc:
        logger.debug(f"Shell check failed for '{username}': {exc}")

    try:
        if username in batch_data.hidden_set:
            logger.debug(f"Filtering user '{username}': hidden")
            return False
    except Exception as exc:
        logger.debug(f"Hidden check failed for '{username}': {exc}")

    return True


def get_all_users_macos() -> List[str]:
    """
    Get all user directories from /Users on macOS.

    Filters out hidden directories, directories in MACOS_SKIP_USER_DIRS,
    and accounts that fail the _is_human_user_macos checks (service
    accounts, MDM profiles, etc.).

    Returns:
        List of usernames (directory names in /Users)
    """
    users = []
    if platform.system() != "Darwin":
        return users

    users_dir = Path("/Users")
    if not users_dir.exists():
        return users

    batch_data = _fetch_dscl_batch_data()

    try:
        for user_dir in users_dir.iterdir():
            if (user_dir.is_dir()
                    and not user_dir.name.startswith('.')
                    and user_dir.name not in MACOS_SKIP_USER_DIRS
                    and _is_human_user_macos(user_dir.name, batch_data=batch_data)):
                users.append(user_dir.name)
    except (PermissionError, OSError) as e:
        logger.warning(f"Could not list users from /Users: {e}")

    return users


@functools.lru_cache(maxsize=1)
def windows_user_homes() -> Dict[str, Path]:
    """
    Map every Windows profile on this machine to its real home directory.

    The ``C:\\Users`` listing alone answers neither question we need: it cannot
    see a profile relocated to another drive, and it treats any leftover folder
    as a user. ``ProfileList`` is Windows' own record, so the two are combined —
    a walked folder is kept only when a profile record vouches for the name, and
    registry profiles the walk missed are added at their real path. The skip-list
    applies to both, so a name the walk drops cannot return through the registry.

    A profile whose recorded path is a UNC share still vouches for its local
    ``C:\\Users`` cache, and an incomplete registry read vouches for nothing, so
    neither can remove a real user. Names are reconciled case-insensitively, as
    Windows paths are, and reported with the profile record's spelling, so one
    profile is never scanned twice under two spellings of its name.

    Cached for the process: a scan resolves the same machine throughout, and the
    call sites would otherwise re-walk ``C:\\Users`` for every tool/user pair.

    Returns:
        ``{home_user: home path}``, empty when not running on Windows.
    """
    if platform.system() != "Windows":
        return {}

    walked: Dict[str, Path] = {}
    try:
        win_users_dir = Path(Path.home().anchor) / "Users"
        if win_users_dir.exists():
            for user_dir in win_users_dir.iterdir():
                if (user_dir.is_dir()
                        and not user_dir.name.startswith('.')
                        and not is_skipped_windows_user_dir(user_dir.name)):
                    walked[user_dir.name] = user_dir
    except (PermissionError, OSError) as e:
        logger.warning(f"Could not list users from Windows Users directory: {e}")

    from .windows_extraction_helpers import registry_profile_paths
    registry, complete = registry_profile_paths()
    if not registry:
        return walked

    homes: Dict[str, Path] = {}
    vouched: Dict[str, str] = {}
    for path in registry:
        if not path.name or is_skipped_windows_user_dir(path.name):
            continue
        key = path.name.lower()
        vouched.setdefault(key, path.name)
        if not str(path).startswith("\\\\"):
            homes.setdefault(key, path)

    resolved = {vouched[key]: path for key, path in homes.items()}
    for name, path in walked.items():
        key = name.lower()
        if key in homes:
            continue
        if complete and key not in vouched:
            continue
        resolved[vouched.get(key, name)] = path
    return resolved


def get_all_users_windows() -> List[str]:
    """
    Names of the Windows profiles on this machine. See ``windows_user_homes``.
    """
    return list(windows_user_homes())


def windows_home_for_user(username: str) -> Path:
    """Home directory for a Windows profile, which is not always under C:\\Users."""
    return windows_user_homes().get(
        username, Path(Path.home().anchor) / "Users" / username
    )


def get_all_users_linux() -> List[str]:
    """
    Get all human user directory names from /home on Linux.

    Parses /etc/passwd to filter out system accounts (UID < 1000) and
    accounts with non-interactive shells (nologin, false, etc.).
    Falls back to listing /home subdirectories when /etc/passwd is unreadable.

    Returns:
        List of usernames (directory names under /home), or an empty list
        if not running on Linux or /home does not exist.
    """
    if platform.system() != "Linux":
        return []

    home_dir = Path("/home")
    if not home_dir.exists():
        # Docker/CI root-only containers may have no /home at all
        if _is_root():
            return ["root"]
        return []

    # Build a set of usernames with UID >= 1000 and interactive shells
    # from /etc/passwd so we filter out service accounts.
    human_users: set = set()
    try:
        with open("/etc/passwd", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(":")
                if len(parts) < 7:
                    continue
                username, _, uid_str, _, _, home_path, shell = (
                    parts[0], parts[1], parts[2], parts[3], parts[4], parts[5], parts[6]
                )
                try:
                    uid = int(uid_str)
                except ValueError:
                    continue
                if uid < 1000:
                    continue
                if shell in NON_INTERACTIVE_SHELLS:
                    continue
                # Only include users whose home is under /home
                if home_path.startswith("/home/"):
                    human_users.add(username)
    except Exception as e:
        logger.debug(f"Could not parse /etc/passwd: {e}")

    users: List[str] = []
    try:
        for user_dir in home_dir.iterdir():
            if not user_dir.is_dir() or user_dir.name.startswith("."):
                continue
            # If we got passwd data, require UID >= 1000 filter; otherwise allow all
            if human_users and user_dir.name not in human_users:
                continue
            users.append(user_dir.name)
    except (PermissionError, OSError) as e:
        logger.warning(f"Could not list users from /home: {e}")

    # Always include root's own account when running as root, regardless of /home contents
    if _is_root():
        root_name = Path("/root").name  # "root"
        if root_name not in users:
            users.append(root_name)

    return users


# Identities that are never a real human end-user. We map these to None for the
# audit/payload value so the backend never attributes a machine to a service
# account. Matching is case-insensitive against the whole, trimmed name.
# Trade-off: a rare human whose login literally equals one of these (e.g. an
# admin named "administrator", or a person named "daemon"/"nginx") is also
# rejected. We accept that — for audit attribution a false None is safer than
# mislabelling a machine with a service identity (the FE shows "No AI tools
# detected" rather than a wrong owner).
_NON_HUMAN_USERS: FrozenSet[str] = frozenset(
    {
        "root",
        "system",
        "unknown",
        # Windows built-in / service identities (may also appear bare, without a
        # DOMAIN prefix, depending on how whoami resolves them).
        "administrator",
        "localsystem",
        "local service",
        "network service",
        # Common Linux service accounts.
        "www-data",
        "postgres",
        "nobody",
        "daemon",
        "nginx",
        "mysql",
    }
)

# Windows domains that only ever own service principals (e.g.
# ``NT AUTHORITY\LOCAL SERVICE``, ``NT SERVICE\MSSQLSERVER``). Any user under
# these is a service account, never a human end-user.
_NON_HUMAN_WINDOWS_DOMAINS: FrozenSet[str] = frozenset({"nt authority", "nt service"})


def _strip_windows_domain(name: str) -> str:
    """Return the bare username from a Windows ``DOMAIN\\username`` string.

    ``whoami`` on Windows returns ``DOMAIN\\username`` (or ``MACHINE\\username``);
    we only want the trailing username component. Names without a backslash are
    returned unchanged.

    Args:
        name: Raw whoami output (possibly ``DOMAIN\\username``).

    Returns:
        The bare username with any domain prefix stripped.
    """
    if name and "\\" in name:
        return name.split("\\")[-1]
    return name


def _real_user_or_none(name: Optional[str]) -> Optional[str]:
    """Return the trimmed username if it is a real human, otherwise None.

    Maps junk / service / machine identities to None so scan-lifecycle audit
    payloads never attribute a machine to a non-human account. This is the
    canonical filter and is self-contained: it strips any Windows ``DOMAIN\\``
    prefix itself, so it is safe regardless of the caller's path. Rejected
    (case-insensitive, after trimming + domain-stripping):
      - empty / whitespace-only
      - anything under the ``NT AUTHORITY`` / ``NT SERVICE`` Windows domains
        (e.g. ``NT AUTHORITY\\LOCAL SERVICE``, ``NT SERVICE\\MSSQLSERVER``)
      - the literal ``"unknown"``
      - ``"root"``, ``"system"``, and Windows built-ins (administrator,
        localsystem, local service, network service)
      - anything starting with ``"_"`` (macOS daemon accounts)
      - anything ending with ``"$"`` (Windows machine accounts)
      - common Linux service accounts (www-data, postgres, nobody, daemon,
        nginx, mysql)

    Args:
        name: Candidate username (may be None, may be ``DOMAIN\\username``).

    Returns:
        The trimmed, domain-stripped username if it is a real human, else None.
    """
    if not name:
        return None
    raw = name.strip()
    # Reject service principals by their Windows domain before stripping it.
    if "\\" in raw and raw.split("\\")[0].strip().lower() in _NON_HUMAN_WINDOWS_DOMAINS:
        return None
    stripped = _strip_windows_domain(raw).strip()
    if not stripped:
        return None
    if stripped.startswith("_"):
        return None
    if stripped.endswith("$"):
        return None
    if stripped.lower() in _NON_HUMAN_USERS:
        return None
    return stripped


def get_audit_user() -> Optional[str]:
    """Return the real human user running the scan, or None.

    This is the value to attach to scan-lifecycle audit payloads: it is the
    real human OR None, never a junk/service/machine identity. For
    container/daemon/root scans where no human can be resolved, returns None
    rather than a synthesized owner.

    Returns:
        The real human username, or None when no human user can be resolved.
    """
    # On Windows, resolve the RAW, domain-qualified identity (``whoami`` →
    # ``DOMAIN\\user``) so _real_user_or_none can apply its NT AUTHORITY /
    # NT SERVICE domain rejection. get_user_info() pre-strips the ``DOMAIN\\``
    # prefix (path-building needs the bare name), which would otherwise hide a
    # service principal like ``NT SERVICE\\MSSQLSERVER`` behind its bare,
    # non-denylisted name. Fall back to get_user_info() if whoami yields nothing.
    if platform.system() == "Windows":
        raw = run_command(["whoami"], COMMAND_TIMEOUT)
        if raw:
            return _real_user_or_none(raw)
    return _real_user_or_none(get_user_info())


def get_user_info() -> str:
    """
    Get current user information (whoami equivalent).
    Cross-platform function that returns username.
    Gets username directly from system information, not environment variables.

    On macOS, when running as root, finds the user with the most storage space
    in /Users directory to get the actual user instead of "root".

    On Windows, returns ``whoami`` with any ``DOMAIN\\`` prefix stripped, falling
    back to ``getpass.getuser()``. (It does NOT currently resolve the real
    interactive user when running as a service/SYSTEM — get_audit_user() maps
    such non-human identities to None.)

    NOTE: This ALWAYS returns a usable, non-None string (falling back to
    "unknown"). Callers that build filesystem paths like ``/Users/<user>`` rely
    on that guarantee. For an audit/payload value that is the real human OR
    None, use ``get_audit_user()`` instead.

    Returns:
        Current username as string (never None)
    """
    try:
        username = None

        if platform.system() == "Windows":
            # Use whoami command on Windows (works reliably)
            whoami_output = run_command(["whoami"], COMMAND_TIMEOUT)
            # Extract just the username if whoami returns DOMAIN\username format
            username = _strip_windows_domain(whoami_output) if whoami_output else None
        else:
            # On macOS/Linux, check if running as root first
            current_user = run_command(["whoami"], COMMAND_TIMEOUT)
            
            # If running as root on macOS, try to find the actual user
            if current_user == "root" and platform.system() == "Darwin":
                # Method 1: Get console user (most direct and reliable)
                username = run_command(["stat", "-f", "%Su", "/dev/console"], COMMAND_TIMEOUT)
                
                # Method 2: Fallback to finding user with most storage space in /Users
                # Command: du -sk /Users/* 2>/dev/null | awk '!/\/Shared$/ {print}' | sort -nr | head -1 | awk -F/ '{print $NF}'
                # Using shell=True to properly handle glob expansion and pipes
                if not username:
                    try:
                        result = subprocess.run(
                            "du -sk /Users/* 2>/dev/null | awk '!/\\/Shared$/ {print}' | sort -nr | head -1 | awk -F/ '{print $NF}'",
                            shell=True,
                            capture_output=True,
                            text=True,
                            timeout=COMMAND_TIMEOUT
                        )
                        if result.returncode == 0 and result.stdout.strip():
                            username = result.stdout.strip()
                    except Exception as e:
                        logger.debug(f"Failed to get user from storage space: {e}")
            
            # If not root or methods above didn't work, use standard methods
            if not username:
                username = current_user
                if not username:
                    # Fallback to id -un
                    username = run_command(["id", "-un"], COMMAND_TIMEOUT)
        
        # Final fallback to getpass (uses system user database)
        if not username:
            import getpass
            username = getpass.getuser()
        
        return username or "unknown"
    except Exception as e:
        logger.warning(f"Could not extract username: {e}")
        return "unknown"


def resolve_windows_shortcut(shortcut_path: Path) -> Optional[Path]:
    """
    Resolve Windows .lnk shortcut to its target path.
    
    Args:
        shortcut_path: Path to the .lnk file
        
    Returns:
        Target path or None if resolution failed
    """
    try:
        ps_command = (
            f'$shell = New-Object -ComObject WScript.Shell; '
            f'$shortcut = $shell.CreateShortcut({repr(str(shortcut_path))}); '
            f'$shortcut.TargetPath'
        )
        output = run_command(["powershell", "-NoProfile", "-Command", ps_command], VERSION_TIMEOUT)
        if output and Path(output).exists():
            return Path(output)
    except Exception:
        pass
    return None

def normalize_url(domain: str) -> str:
    """Normalize domain to proper URL format."""
    domain = domain.strip()
    
    if domain.startswith("http://") or domain.startswith("https://"):
        url = domain
    else:
        url = f"https://{domain}"
    
    return url.rstrip('/')

def send_scan_event(
    backend_url: str,
    api_key: str,
    device_id: str,
    run_id: str,
    scan_event: str,
    app_name: Optional[str] = None,
    home_user: Optional[str] = None,
    scan_error: Optional[Dict] = None,
    sentry_context: Optional[Dict] = None,
    system_user: Optional[str] = None,
    manifest: Optional[List[Dict]] = None,
    covered_home_users: Optional[List[str]] = None,
    deadline: Optional[float] = None,
    failure: Optional[Dict] = None,
    response: Optional[Dict] = None,
    reason: Optional[str] = None,
    capabilities: Optional[List[str]] = None,
) -> Tuple[bool, bool]:
    """
    Send scan lifecycle event to backend (in_progress, completed, failed, skipped).

    Args:
        backend_url: Backend URL to send the event to
        api_key: API key for authentication
        device_id: Device identifier
        run_id: UUID for this scan run (client-generated)
        scan_event: Event type - "in_progress", "completed", "failed" or "skipped"
        app_name: Optional application name (e.g., JumpCloud)
        home_user: Optional user context (for user-specific failures)
        scan_error: Optional error data (required when scan_event="failed")
        sentry_context: Optional context dict forwarded to Sentry on failure
        system_user: Optional real human user running the scan (or None). Used by
            the backend to attribute empty machines. MUST be a real human or
            None (see ``get_audit_user``), never a junk/service identity.
        manifest: Optional [{"home_user", "tool_name"}] seen this run; sent only on
            "completed" so the backend set-diffs it to prune the rest.
        covered_home_users: Optional home users covered; sent only on "completed" to
            bound the prune scope.
        failure: Optional dict, as send_report_to_backend describes it.
        response: Optional dict, as send_report_to_backend describes it.
        reason: Optional text saying why a "skipped" run did not scan.
        capabilities: Optional agent capabilities, e.g. ["memory_fix"]; sent only when non-empty.

    Returns:
        Tuple of (success, retryable): success=True if sent, retryable=True if caller should queue
    """
    payload = {
        "device_discovery_id": device_id,
        "run_id": run_id,
        "scan_event": scan_event,
        "source": "session_start" if os.environ.get("UNBOUND_SCAN_SOURCE") == "session_start" else "command",
    }

    if reason:
        payload["reason"] = reason

    # Differentiates a lifecycle-send failure from a per-tool one in the dedup signature.
    sentry_context = dict(sentry_context or {}, scan_event=scan_event)

    if app_name:
        payload["app_name"] = app_name

    if system_user:
        payload["system_user"] = system_user

    if home_user:
        payload["home_user"] = home_user

    if scan_error:
        payload["scan_error"] = scan_error

    if manifest is not None:
        payload["manifest"] = manifest

    if covered_home_users is not None:
        payload["covered_home_users"] = covered_home_users

    if capabilities:
        payload["capabilities"] = capabilities

    return send_report_to_backend(
        backend_url,
        api_key,
        payload,
        app_name,
        sentry_context,
        deadline=deadline,
        failure=failure,
        response=response,
    )


# curl exit codes meaning nothing was ever handed to the backend. Anything else
# reads as "it may have arrived": a redundant upload beats a row left stale.
# 6/7 never opened a socket; the rest failed the TLS handshake, which happens
# after the socket opens but before any request is written -- the ordinary
# outcome on a machine whose proxy presents a CA this host does not trust.
CURL_NEVER_CONNECTED = frozenset({6, 7, 35, 51, 58, 59, 60, 83})


def never_connected(returncode: int, connects: str) -> bool:
    """Whether the backend was ever handed a request. A dropped packet reports the
    same timeout as a stalled server, so only the connection count separates
    those two; a TLS failure has a connection and still sent nothing."""
    return returncode in CURL_NEVER_CONNECTED or connects == "0"


# A host that drops packets rather than refusing them would otherwise hold each
# attempt for the whole request budget.
CONNECT_TIMEOUT_SECONDS = 10
# One Sentry event's own budget when the caller has not given it a tighter one.
SENTRY_EVENT_TIMEOUT_SECONDS = 3
# The metrics POST's own budget when the run has not given it a tighter one.
METRICS_TIMEOUT_SECONDS = 10

MAX_ATTEMPTS = 5
BACKOFF_BASE_SECONDS = 15
BACKOFF_CAP_SECONDS = 120
REQUEST_TIMEOUT_SECONDS = 60
# How long past its own timeout curl gets before the process gives up on it.
# Drops to a second inside a deadline, whose tail can be under five.
CURL_KILL_GRACE_SECONDS = 5


def clip_to_deadline(timeout: int, deadline: Optional[float]) -> Optional[int]:
    """A request timeout clipped to what the deadline leaves, or None past it."""
    if deadline is None:
        return timeout
    left = int(deadline - time.monotonic())
    return min(timeout, left) if left >= 1 else None


def curl_kill_grace(deadline: Optional[float]) -> int:
    """The process-level backstop for one request, kept inside a caller's
    deadline when there is one."""
    return 1 if deadline is not None else CURL_KILL_GRACE_SECONDS


def send_report_to_backend(backend_url: str, api_key: str, report: Dict, app_name: Optional[str] = None, sentry_context: Optional[Dict] = None, deadline: Optional[float] = None, failure: Optional[Dict] = None, stop_if_unreachable: bool = False, response: Optional[Dict] = None) -> Tuple[bool, bool]:
    """
    Send discovery report to backend endpoint using curl with retry logic.

    Uses curl subprocess to avoid Zscaler certificate issues with urllib.
    Retries up to MAX_ATTEMPTS times for retryable errors, sleeping with
    equal-jittered exponential backoff (ceilings 15s, 30s, 60s, 120s).
    Non-retryable HTTP errors (400, 401, 403, 404, 405, 422) fail immediately.

    For data reports (payloads carrying a non-empty ``tools`` list), tries the
    S3 presigned-upload path first (3-step: upload-url → S3 PUT → from-s3). On
    any failure, falls through to this legacy direct-POST endpoint, which has
    its own retry/queue logic. Scan-lifecycle events bypass S3 and use the
    legacy endpoint directly — they are tiny.

    Args:
        backend_url: Backend URL to send the report to
        api_key: API key for authentication
        report: Report dictionary to send
        app_name: Optional application name (e.g., JumpCloud) to include in request body
        sentry_context: Optional context dict forwarded to Sentry on failure
        deadline: Optional time.monotonic() value. No upload or backoff is started
            past it, and every request's own timeout is clipped to what is left, so
            a caller working to a budget is never held beyond it by one report.
        failure: Optional dict the caller owns, whose "kind" records how the send
            resolved: "delivered" (accepted), "unreachable" (nothing reached the
            backend), "uncertain" (sent, but no answer came, so it may have
            landed) or "rejected" (answered and refused). "uncertain" wins over
            a later attempt, since it cannot be made untrue by one. Its
            "sending" says whether a request is on the wire right now, which a
            reader on another thread needs: between attempts the kind describes
            the send, while during one it describes only the attempt before.
        stop_if_unreachable: give up on the first failure that never reached the
            backend, without retrying or sleeping. A caller whose queue is itself
            the retry gains nothing from a curve that cannot connect.
        response: Optional dict the caller owns, whose "body" receives the body of
            an accepted (2xx) answer from the report endpoint.

    Returns:
        Tuple of (success, retryable): success=True if sent, retryable=True if caller should queue
    """
    NON_RETRYABLE_CODES = (400, 401, 403, 404, 405, 422)
    # Too large for THIS endpoint, not a bad report: S3 exists for these bodies.
    # Retrying cannot help, but discarding loses the only copy.
    PAYLOAD_TOO_LARGE = 413

    def _left_for_telemetry() -> Optional[float]:
        """What a failure report may spend: whatever is left of the deadline, so
        telemetry cannot take the time detection and the completed event need."""
        if deadline is None:
            return None
        return max(0.0, deadline - time.monotonic())

    def _sending(state: bool) -> None:
        """Whether a request is on the wire. Set around each attempt, because a
        request that has not resolved may still be being accepted."""
        if failure is not None:
            failure["sending"] = state

    def _note(kind: str) -> bool:
        """Record how this attempt resolved; True means abandon the send now.
        "uncertain" survives a later refusal, which cannot make it untrue."""
        if failure is not None:
            if failure.get("kind") != "uncertain":
                failure["kind"] = kind
            # Dropped with the outcome, not before: a reader between the two
            # would take the previous attempt's for this one's.
            failure["sending"] = False
        return stop_if_unreachable and kind == "unreachable"

    url = f"{normalize_url(backend_url)}/api/v1/ai-tools/report/"
    ctx = sentry_context or {}

    if not api_key or not api_key.strip():
        logger.error("API key is empty or missing. Please provide a valid API key.")
        return (False, False)

    payload = dict(report)
    if app_name:
        payload["app_name"] = app_name

    # Skill folders are an add-on: a report too big for the backend goes without them, never not at all.
    # Size is judged on the compact form (repeated texts sent once); the hash below is of the expanded tools.
    from . import skill_folder_helpers
    from .shared_contents import dedup_shared_contents
    tools = payload.get("tools")
    if isinstance(tools, list):
        payload["tools"] = dedup_shared_contents(tools)
        if len(json.dumps(payload)) > skill_folder_helpers.MAX_REPORT_BYTES:
            tools = payload["tools"] = copy.deepcopy(tools)
            dropped = skill_folder_helpers.drop_all_folders(payload)
            payload["tools"] = dedup_shared_contents(tools)
            if dropped:
                logger.warning(f"Report is over {skill_folder_helpers.MAX_REPORT_BYTES // (1024 * 1024)} MB; "
                               f"sending {dropped} skill(s) as SKILL.md only, without their folders")

    # Stamp tool_name + hash atomically; backend uses both to dedup unchanged re-scans.
    from .s3_uploader import compute_payload_hash, should_use_s3, try_s3_upload
    if isinstance(tools, list) and len(tools) == 1 and isinstance(tools[0], dict):
        raw_name = tools[0].get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            try:
                payload_hash = compute_payload_hash(tools[0])
                payload["tool_name"] = raw_name.strip()
                payload["payload_hash"] = payload_hash
                if isinstance(tools[0].get("memories"), dict):
                    payload["memories_hash"] = tools[0]["memories"].get("hash")
            except Exception as e:
                # Hash failure should never block the upload — log and proceed.
                logger.warning(f"Could not compute payload hash, dedup disabled for this report: {e}")

    if deadline is not None and time.monotonic() >= deadline:
        _note("unreachable")
        return (False, True)

    if should_use_s3(payload):
        s3_failure = {}
        s3_success, _ = try_s3_upload(
            backend_url, api_key, payload, sentry_context=ctx, deadline=deadline,
            failure=s3_failure,
        )
        if s3_success:
            return (True, False)
        # A lost answer from the from-s3 notification means the backend may hold
        # this payload already; the legacy attempts below cannot make that untrue.
        if s3_failure.get("kind") == "uncertain":
            _note("uncertain")
        logger.info("S3 upload path failed; falling back to legacy /api/v1/ai-tools/report/")

    payload_json = json.dumps(payload)
    ctx = {
        **ctx,
        "payload_size_bytes": len(payload_json),
        "payload_keys": ",".join(sorted(payload.keys())),
    }

    # Write payload to a temp file to avoid OSError when payload exceeds ARG_MAX.
    # The file is written once and reused across retries, then cleaned up in finally.
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="ai-discovery-payload-", suffix=".json")
    except OSError as e:
        logger.error(f"Could not create temp file for payload: {e}")
        report_to_sentry(e, {**ctx, "phase": "send_report_tmpfile"}, level="warning",
                         max_seconds=_left_for_telemetry())
        return (False, True)

    try:
        try:
            os.write(fd, payload_json.encode("utf-8"))
        finally:
            os.close(fd)

        for attempt in range(1, MAX_ATTEMPTS + 1):
            request_timeout = REQUEST_TIMEOUT_SECONDS
            if deadline is not None:
                request_timeout = int(min(request_timeout, deadline - time.monotonic()))
                if request_timeout < 1:
                    _note("unreachable")
                    return (False, True)
            try:
                _sending(True)
                result = subprocess.run(
                    [
                        "curl", "-s",
                        "-X", "POST",
                        "-H", f"Authorization: Bearer {api_key}",
                        "-H", "Content-Type: application/json",
                        "-H", "User-Agent: AI-Tools-Discovery/1.0",
                        "-d", f"@{tmp_path}",
                        "--max-time", str(request_timeout),
                        "--connect-timeout",
                        str(min(CONNECT_TIMEOUT_SECONDS, request_timeout)),
                        "-w", "\n%{num_connects} %{http_code}",
                        url,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=request_timeout + curl_kill_grace(deadline),
                )

                lines = result.stdout.rsplit("\n", 1)
                connects, _, status_str = (lines[-1] if lines else "").strip().partition(" ")
                status_str = status_str.strip()
                response_body = lines[0] if len(lines) > 1 else ""

                if result.returncode != 0 or not status_str.isdigit():
                    # Connection/DNS failure — retryable
                    error_msg = result.stderr.strip() or f"curl exit code {result.returncode}"
                    logger.error(f"Attempt {attempt}/{MAX_ATTEMPTS} failed: {error_msg}")
                    give_up = _note(
                        "unreachable"
                        if never_connected(result.returncode, connects)
                        else "uncertain"
                    )
                    if not give_up and attempt < MAX_ATTEMPTS and _backoff(attempt, deadline):
                        continue
                    try:
                        raise RuntimeError(error_msg)
                    except RuntimeError as exc:
                        report_to_sentry(exc, {**ctx, "phase": "send_report", "attempt": attempt, "curl_exit_code": result.returncode, "curl_stderr": (result.stderr.strip() or "")[:1024]}, level="warning",
                                         max_seconds=_left_for_telemetry())
                    return (False, True)

                http_code = int(status_str)

                if 200 <= http_code < 300:
                    _note("delivered")
                    if response is not None:
                        response["body"] = response_body
                    return (True, False)

                logger.error(f"Attempt {attempt}/{MAX_ATTEMPTS} failed: HTTP {http_code}")
                _note("rejected")
                _log_http_error_details(http_code, response_body or None)

                if http_code == PAYLOAD_TOO_LARGE:
                    # One attempt, not a curve: the same endpoint will refuse the
                    # same body. Kept queued, per the constant above.
                    try:
                        raise RuntimeError(f"HTTP {http_code}: payload too large for the legacy endpoint")
                    except RuntimeError as exc:
                        report_to_sentry(exc, {**ctx, "phase": "send_report", "http_code": http_code, "attempt": attempt}, level="warning",
                                         max_seconds=_left_for_telemetry())
                    return (False, True)

                # Cloudflare 403s with error 1010 are transient rate limits — allow retry
                is_cloudflare_block = http_code == 403 and response_body and "1010" in response_body
                if http_code in NON_RETRYABLE_CODES and not is_cloudflare_block:
                    try:
                        error_detail = f"HTTP {http_code}"
                        if response_body:
                            error_detail += f": {response_body[:200]}"
                        raise RuntimeError(error_detail)
                    except RuntimeError as exc:
                        report_to_sentry(exc, {**ctx, "phase": "send_report", "http_code": http_code, "attempt": attempt, "response_body": (response_body or "")[:1024]}, level="warning",
                                         max_seconds=_left_for_telemetry())
                    return (False, False)

                if attempt < MAX_ATTEMPTS and _backoff(attempt, deadline):
                    continue
                try:
                    error_detail = f"HTTP {http_code}"
                    if response_body:
                        error_detail += f": {response_body[:200]}"
                    raise RuntimeError(error_detail)
                except RuntimeError as exc:
                    report_to_sentry(exc, {**ctx, "phase": "send_report", "http_code": http_code, "attempt": attempt, "response_body": (response_body or "")[:1024]}, level="warning",
                                     max_seconds=_left_for_telemetry())
                return (False, True)

            except subprocess.TimeoutExpired:
                logger.error(f"Attempt {attempt}/{MAX_ATTEMPTS} timed out")
                _note("uncertain")
                if attempt < MAX_ATTEMPTS and _backoff(attempt, deadline):
                    continue
                try:
                    raise RuntimeError("curl timeout")
                except RuntimeError as exc:
                    report_to_sentry(exc, {**ctx, "phase": "send_report", "attempt": attempt}, level="warning",
                                     max_seconds=_left_for_telemetry())
                return (False, True)

            except OSError as e:
                # curl missing or not executable: local, not transient, so sleeping cannot help.
                logger.error(f"Cannot execute curl: {e}")
                _note("unreachable")
                report_to_sentry(e, {**ctx, "phase": "send_report", "attempt": attempt}, level="warning",
                                 max_seconds=_left_for_telemetry())
                return (False, True)

            except Exception as e:
                logger.error(f"Attempt {attempt}/{MAX_ATTEMPTS} error: {e}")
                _note("uncertain")
                if attempt < MAX_ATTEMPTS and _backoff(attempt, deadline):
                    continue
                report_to_sentry(e, {**ctx, "phase": "send_report", "attempt": attempt}, level="warning",
                                 max_seconds=_left_for_telemetry())
                return (False, True)


        return (False, True)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _log_http_error_details(code: int, error_body: Optional[str]) -> None:
    """Log contextual details for specific HTTP error codes."""
    if code == 403:
        if error_body and "1010" in error_body:
            logger.error("403 Forbidden - Cloudflare/WAF blocked the request (Error 1010)")
        else:
            logger.error("403 Forbidden - Authentication failed. Check API key.")
        if error_body:
            logger.error(f"  Backend message: {error_body}")
    elif error_body:
        logger.error(f"Backend response: {error_body}")


def _backoff_seconds(name: str, default: float) -> float:
    """Backoff tuning, for tests that must exercise the retry path without sleeping."""
    try:
        value = float(os.environ.get(name) or default)
        return value if value > 0 else default
    except (TypeError, ValueError):
        return default


def _backoff(attempt: int, deadline: Optional[float] = None) -> bool:
    """Sleep with equal-jittered exponential backoff; jitter keeps a fleet that failed
    together from retrying together. False means the deadline left no room to wait."""
    base = _backoff_seconds("AI_DISCOVERY_BACKOFF_BASE_SECONDS", BACKOFF_BASE_SECONDS)
    cap = _backoff_seconds("AI_DISCOVERY_BACKOFF_CAP_SECONDS", BACKOFF_CAP_SECONDS)
    ceiling = min(base * 2 ** (attempt - 1), cap)
    wait = random.uniform(ceiling / 2, ceiling)
    if deadline is not None and time.monotonic() + wait > deadline:
        logger.info("  Out of time to retry; leaving this report queued.")
        return False
    logger.info(f"  Retrying in {wait:.1f}s...")
    time.sleep(wait)
    return True


# ---------------------------------------------------------------------------
# Persistence: queue failed reports for the next run
# ---------------------------------------------------------------------------

def _get_queue_file_path() -> Path:
    """Return platform-appropriate queue file path.

    If AI_DISCOVERY_QUEUE_FILE is set (and non-empty) in the environment,
    that path is used verbatim. This lets the test harness redirect the
    queue away from the real per-UID /var/tmp file so an interrupted test
    can never leave a fixture that a later real agent run would drain and
    POST to production.

    On Unix, /var/tmp persists across reboots (unlike /tmp).
    The filename includes the current UID so that different users
    (e.g. root via MDM vs. a regular login user) each get their own
    queue file, avoiding PermissionError on files created with 0600.
    On Windows, fall back to the standard temp directory (already per-user).
    """
    override = (os.environ.get("AI_DISCOVERY_QUEUE_FILE") or "").strip()
    if override:
        return Path(os.path.expanduser(os.path.expandvars(override)))
    if platform.system() == "Windows":
        return Path(tempfile.gettempdir()) / "ai-discovery-queue.json"
    uid = os.getuid()
    return Path(f"/var/tmp/ai-discovery-queue-{uid}.json")


QUEUE_MAX_AGE_SECONDS = 86400  # 24 hours
MAX_QUEUE_SIZE = 100  # Prevent unbounded growth across successive failures


def _report_key(report) -> Optional[str]:
    """Stable identity for a queued report, for matching it against the queue file."""
    try:
        return json.dumps(report, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return None


def _without_memories(report: Dict) -> Dict:
    """A copy of the report whose tools carry no memories block; the report itself is left as it is."""
    tools = report.get("tools") if isinstance(report, dict) else None
    if not isinstance(tools, list):
        return report
    return {**report, "tools": [
        {key: value for key, value in tool.items() if key != "memories"} if isinstance(tool, dict) else tool
        for tool in tools
    ]}


def _queued_at_by_report(envelopes: List[Dict]) -> Dict[str, str]:
    """Each report's earliest queued_at in the existing queue file."""
    found: Dict[str, str] = {}
    for envelope in envelopes:
        if not isinstance(envelope, dict):
            continue
        key = _report_key(envelope.get("report"))
        queued_at = envelope.get("queued_at")
        if key and isinstance(queued_at, str) and key not in found:
            found[key] = queued_at
    return found


def save_failed_reports(reports: List[Dict], replace: bool = False) -> None:
    """Write report envelopes to the queue, merging unless replace=True, which treats
    ``reports`` as all that is owed. An entry keeps its queued_at, so it still ages out."""
    try:
        existing = _load_queue_file_safe()
        now_iso = datetime.now(timezone.utc).isoformat()
        first_queued = _queued_at_by_report(existing) if replace else {}
        envelopes = ([] if replace else existing) + [
            {"report": r, "queued_at": first_queued.get(_report_key(r), now_iso)}
            for r in map(_without_memories, reports)
        ]
        # Keep only the most recent entries to prevent unbounded growth
        envelopes = envelopes[-MAX_QUEUE_SIZE:]
        queue_file = _get_queue_file_path()
        _write_file_secure(queue_file, json.dumps(envelopes).encode())
        logger.info(f"Saved {len(reports)} failed report(s) to {queue_file}")
    except Exception as e:
        logger.warning(f"Could not save failed reports: {e}")
        report_to_sentry(e, {"phase": "queue"}, level="warning")


def load_pending_reports() -> List[Dict]:
    """Load pending reports from the queue file and return the list.

    Reports older than 24 hours are silently discarded.
    """
    old_shared = Path("/var/tmp/ai-discovery-queue.json")
    if platform.system() != "Windows" and old_shared.exists():
        logger.info(
            f"Legacy shared queue file detected at {old_shared}"
            f" -- can be removed with: sudo rm {old_shared}"
        )

    queue_file = _get_queue_file_path()
    if not queue_file.exists():
        return []

    try:
        envelopes = json.loads(_read_queue_file(queue_file))
    except Exception as e:
        logger.warning(f"Could not load pending reports: {e}")
        report_to_sentry(e, {"phase": "queue"}, level="warning")
        return []

    now = datetime.now(timezone.utc)
    valid: List[Dict] = []
    if not isinstance(envelopes, list):
        logger.warning("Queue file does not hold a list of envelopes; ignoring it")
        return []
    for envelope in envelopes:
        # The recovery branch below reads the entry as a mapping, so anything that
        # is not one has to go before it: raising here aborts the whole scan.
        if not isinstance(envelope, dict):
            logger.debug("Discarding malformed queue entry")
            continue
        try:
            queued_at = datetime.fromisoformat(envelope["queued_at"])
            if (now - queued_at).total_seconds() > QUEUE_MAX_AGE_SECONDS:
                logger.debug("Discarding stale queued report (older than 24h)")
                continue
            valid.append(envelope["report"])
        except Exception:
            # Malformed envelope -- keep the report data if present
            valid.append(envelope.get("report", envelope))

    expired_count = len(envelopes) - len(valid)
    logger.info(f"Loaded {len(valid)} pending report(s) from queue ({expired_count} expired)")
    return valid


def _load_queue_file_safe() -> List[Dict]:
    """Load existing queue file contents, returning an empty list on any error."""
    queue_file = _get_queue_file_path()
    if not queue_file.exists():
        return []
    try:
        return json.loads(_read_queue_file(queue_file))
    except Exception:
        return []


def _read_queue_file(path: Path) -> str:
    """Read the queue only if it is a regular, non-symlink file owned by us and not group/world-writable."""
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Queue file is not a regular file: {path}")
        # st_nlink: a hard link to another root-owned file passes the owner check (macOS has no protected_hardlinks).
        if hasattr(os, "geteuid") and (st.st_uid != os.geteuid() or st.st_mode & 0o022 or st.st_nlink != 1):
            raise ValueError(f"Queue file has untrusted owner, mode or link count: {path}")
        return f.read().decode("utf-8")


def _write_file_secure(path: Path, data: bytes) -> None:
    """Write 0600 and swap into place: the watchdog can end the process mid-write,
    and a half-written queue file loads as nothing, costing the whole backlog."""
    # Ensure the parent exists so a queue-path override with a missing parent
    # doesn't silently drop the write (and lose the failed reports).
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                               dir=str(path.parent))
    try:
        try:
            # mkstemp is already 0600; keep it that way through the rename.
            os.fchmod(fd, 0o600)
        except (OSError, AttributeError):
            pass
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Claude Code subscription plan detection
# ---------------------------------------------------------------------------


def _is_root() -> bool:
    """Check if the current process is running as root (UID 0).

    Returns False on Windows where os.getuid() is not available.
    """
    try:
        return os.getuid() == 0
    except AttributeError:
        return False


def _get_uid_for_user(username: str) -> Optional[int]:
    """Resolve username to UID via the pwd module.

    Returns the numeric UID or None if the user cannot be found.
    """
    if pwd is None:
        return None
    try:
        return pwd.getpwnam(username).pw_uid
    except (KeyError, ImportError):
        return None


def _is_daemon_container() -> bool:
    """Detect if running inside a macOS Daemon Container (e.g. Rippling MDM).

    Daemon Containers redirect Path.home() to a path under
    ~/Library/Daemon Containers/<UUID>/Data/Downloads.
    """
    return "Daemon Containers" in str(Path.home())


def _get_real_home(username: str) -> Optional[str]:
    """Resolve the real home directory for a user via the pwd module.
    Returns the home directory path or None if it cannot be resolved.
    """
    if pwd is None:
        return None
    try:
        return pwd.getpwnam(username).pw_dir
    except (KeyError, ImportError):
        return None


_COMPATIBLE_SHELLS = frozenset({"/bin/bash", "/bin/zsh", "/bin/sh"})


def _get_compatible_shell(username: str) -> str:
    """Return the user's login shell if it supports ``-lc``, else ``/bin/bash``.

    Reads the shell from the system passwd database via ``pwd.getpwnam``.
    Only shells in the allowlist (bash, zsh, sh) are returned directly;
    exotic shells like fish or csh are replaced with ``/bin/bash`` because
    their ``-lc`` behaviour is incompatible.

    Args:
        username: System username to look up.

    Returns:
        Absolute path to a shell that accepts ``-lc``.
    """
    if pwd is None:
        return "/bin/bash"
    try:
        shell = pwd.getpwnam(username).pw_shell
        if shell in _COMPATIBLE_SHELLS:
            return shell
    except (KeyError, ImportError):
        pass
    return "/bin/bash"


# Known stderr from the plan-detection commands, as fixed codes. Free text never
# leaves the host: login-shell steps can print profile output holding secrets.
_STDERR_CODES = (
    ("could not be found in the keychain", "keychain_item_not_found"),
    ("user interaction is not allowed", "keychain_locked"),
    ("a password is required", "sudo_password_required"),
    ("not in the sudoers", "sudo_not_allowed"),
    ("not allowed to execute", "sudo_not_allowed"),
    ("not logged in", "not_logged_in"),
    ("command not found", "command_not_found"),
    ("no such file or directory", "no_such_file"),
    ("operation not permitted", "operation_not_permitted"),
    ("permission denied", "permission_denied"),
    ("could not switch to audit session", "launchctl_session_error"),
    ("unknown login", "su_unknown_user"),
    ("authentication failure", "su_auth_failure"),
)


def _stderr_code(stderr: Optional[str]) -> Optional[str]:
    """A fixed code for the last stderr line, "other" when it is unknown, None when empty."""
    if not isinstance(stderr, str) or not stderr.strip():
        return None
    # Profile output comes first; the command's own error is the last line.
    line = stderr.strip().splitlines()[-1].lower()
    for needle, code in _STDERR_CODES:
        if needle in line:
            return code
    return "other"


_AUTH_STATE_VALUE = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _auth_status_json(stdout: Optional[str]) -> Optional[dict]:
    """The auth-status JSON object, or None when stdout is not one."""
    try:
        parsed = json.loads((stdout or "").strip())
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _record_auth_state(parsed: dict, error_info: dict) -> None:
    """Copy the non-secret sign-in fields (loggedIn, authMethod, apiProvider) into the diagnostics."""
    if isinstance(parsed.get("loggedIn"), bool):
        error_info["logged_in"] = parsed["loggedIn"]
    provider = parsed.get("apiProvider")
    if isinstance(provider, str) and _AUTH_STATE_VALUE.fullmatch(provider):
        error_info["api_provider"] = provider


def plan_skip_reason(diagnostics: List[Dict]) -> Optional[str]:
    """Why a missing Claude Code plan is expected (signed out, or not a subscription sign-in), None when it is a failure."""
    data = [d.get("data") or {} for d in diagnostics]
    if any(d.get("logged_in") is False or d.get("stderr_code") == "not_logged_in" for d in data):
        return "signed_out"
    answered = [d for d in data if d.get("ok") is True]
    if answered:
        last = answered[-1]
        if last.get("auth_method") == "claude.ai" and not last.get("key_source"):
            return None
        return "no_subscription_sign_in"
    if not any(d.get("gate_refused") for d in data):
        return "cli_did_not_answer"
    return None


def plan_failure_is_actionable(diagnostics: List[Dict]) -> bool:
    """Whether a missing Claude Code plan is a detection failure worth an alert."""
    return plan_skip_reason(diagnostics) is None


def _run_auth_status(
    cmd: list,
    username: str,
    method: str = "direct",
    env: Optional[dict] = None,
    error_info: Optional[dict] = None,
) -> Tuple[bool, Optional[str], Optional[str], Optional[str]]:
    """Execute an auth-status command and parse the subscription type.

    Returns a tuple of (success, subscription_type, auth_method, api_key_source):
    - (True, "max", "claude.ai", None)           — user has a personal plan
    - (True, "api_key", "api_key", "ANTHROPIC_API_KEY") — API key auth
    - (True, None, "claude.ai", "/login managed key")   — org-managed login
    - (True, None, None, None)                   — user is not logged in
    - (False, None, None, None)                  — command failed

    The direct branch runs a resolved binary without dropping privileges, unlike the
    launchctl and su branches, so it takes the same gate as run_command.

    On failure, ``error_info`` (when given) gets the exit code and a stderr code.
    """
    if error_info is None:
        error_info = {}
    cmd = safe_exec_argv(cmd)
    if cmd is None:
        return False, None, None, None
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=AUTH_STATUS_TIMEOUT,
            env=env,
        )

        parsed = _auth_status_json(result.stdout)
        if parsed is not None:
            _record_auth_state(parsed, error_info)
        if result.returncode != 0:
            error_info["rc"] = result.returncode
            error_info["stderr_code"] = _stderr_code(getattr(result, "stderr", None))
            logger.debug(
                f"claude auth status ({method}) returned non-zero for "
                f"{username}: rc={result.returncode}, "
                f"stderr={result.stderr.strip()}"
            )
            # A signed-out CLI exits 1 but still answers; that is an answer, not a failure.
            if parsed is not None and parsed.get("loggedIn") is False:
                return (True, None, parsed.get("authMethod"), None)
            return (False, None, None, None)

        if parsed is None:
            raise json.JSONDecodeError("auth status output is not a JSON object", result.stdout or "", 0)
        auth_method = parsed.get("authMethod")
        api_key_source = parsed.get("apiKeySource")
        plan = parsed.get("subscriptionType")
        if plan is None and "api_key" in str(auth_method or "").lower():
            plan = "api_key"
        return (True, plan, auth_method, api_key_source)

    except subprocess.TimeoutExpired:
        error_info["error"] = "timeout"
        logger.debug(f"claude auth status ({method}) timed out for {username}")
        return (False, None, None, None)
    except json.JSONDecodeError:
        error_info["error"] = "non_json_output"
        logger.warning(f"claude auth status ({method}) returned non-JSON for {username}")
        return (False, None, None, None)
    except OSError as e:
        error_info["error"] = type(e).__name__
        logger.debug(f"Could not run claude auth status ({method}) for {username}: {e}")
        return (False, None, None, None)


def _get_plan_from_keychain(username: str, error_info: Optional[dict] = None) -> Optional[str]:
    """Read Claude Code subscription plan directly from macOS Keychain.

    Reads the ``Claude Code-credentials`` entry for the given user from
    the macOS Keychain via the ``security`` CLI.  This avoids launching
    the full Node.js-based Claude CLI, making it ~25x faster and fully
    deterministic (no network, no timeout variability).

    When running as root the user's login keychain is not on the default
    search list, so we pass the path explicitly.

    Args:
        username: macOS username whose keychain entry to read.
        error_info: When given, gets the exit code and a stderr code on failure.

    Returns:
        Subscription type string (e.g. "max", "pro") or None on any failure.
    """
    if error_info is None:
        error_info = {}
    cmd = [
        "security", "find-generic-password",
        "-s", KEYCHAIN_SERVICE_NAME,
        "-a", username, "-w",
    ]

    is_root = _is_root()
    is_darwin = platform.system() == "Darwin"

    keychain_path = None
    if is_root:
        real_home = _get_real_home(username)
        if real_home:
            keychain_path = f"{real_home}/Library/Keychains/login.keychain-db"
            cmd.append(keychain_path)

    is_container = is_darwin and _is_daemon_container()
    if is_darwin and (is_root or is_container):
        uid = _get_uid_for_user(username)
        launchctl = _safe_helper("launchctl")
        if uid is not None and launchctl:
            cmd = [launchctl, "asuser", str(uid)] + cmd
        elif keychain_path is None:
            # Neither scoped to their keychain nor run as them: this would read
            # the scanner's own, so a hit would belong to the wrong account.
            logger.debug(f"No keychain context for {username}; skipping the probe")
            error_info["error"] = "no_keychain_context"
            return None

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT,
        )
        if result.returncode != 0:
            # stdout carries the credentials on success; it is never recorded.
            error_info["rc"] = result.returncode
            error_info["stderr_code"] = _stderr_code(getattr(result, "stderr", None))
            logger.debug(f"No keychain entry for {username}: rc={result.returncode}")
            return None

        creds = json.loads(result.stdout.strip())
        plan = creds.get("claudeAiOauth", {}).get("subscriptionType")
        if plan:
            logger.debug(f"Keychain plan for {username}: {plan}")
        return plan

    except subprocess.TimeoutExpired:
        error_info["error"] = "timeout"
        logger.debug(f"Keychain read timed out for {username}")
        return None
    except (json.JSONDecodeError, ValueError):
        error_info["error"] = "non_json_output"
        logger.debug(f"Keychain entry for {username} is not valid JSON")
        return None
    except OSError as e:
        error_info["error"] = type(e).__name__
        logger.debug(f"Could not read keychain for {username}: {e}")
        return None


def _get_plan_from_credentials_file(user_home: Path) -> Optional[str]:
    """Read the Claude subscription plan from ``<user_home>/.claude/.credentials.json``.

    On Linux and Windows, Claude caches the plan as
    ``claudeAiOauth.subscriptionType`` there. Reading it directly — like Cursor's
    plan read — works cross-user in a privileged all-users scan, avoiding a CLI
    run that would read the scanner's own session. Opens non-blocking and checks
    the descriptor is a regular file, so a raced/planted FIFO can't stall the
    scan. Returns None on any failure (including a ``null`` ``subscriptionType``),
    so the caller falls back to the CLI.
    """
    path = os.path.join(str(user_home), ".claude", ".credentials.json")
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None  # missing / no permission / symlink (O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None  # FIFO / device / dir — don't block or stream
        # The opened file must resolve inside the home and be the file we opened
        # (fd-anchored, so a redirect swapped in around open can't slip through).
        real_home = os.path.realpath(str(user_home))
        resolved = os.path.realpath(path)
        if os.path.normcase(os.path.commonpath([resolved, real_home])) != os.path.normcase(real_home):
            return None
        rst = os.stat(resolved)
        if (rst.st_ino, rst.st_dev) != (st.st_ino, st.st_dev):
            return None
        # Reject a hardlink (shares an inode, stays in-home, passing the checks
        # above). rst is the validated stat; os.stat gives st_nlink on Windows too.
        if rst.st_nlink > 1:
            return None
        # POSIX: also require the file to belong to the home's owner.
        if hasattr(os, "geteuid"):
            try:
                if st.st_uid != os.stat(str(user_home)).st_uid:
                    return None
            except OSError:
                return None
        raw = os.read(fd, 1_000_000).decode("utf-8", "replace")  # tiny file; cap
    except (OSError, ValueError) as e:
        logger.debug("Could not read Claude credentials at %s: %s", path, e)
        return None
    finally:
        os.close(fd)
    try:
        creds = json.loads(raw)
    except (ValueError, RecursionError) as e:
        # RecursionError (deeply nested JSON) isn't a ValueError; catch it too so
        # a planted file can't propagate an exception out of the fast path.
        logger.debug("Claude credentials at %s not parseable: %s", path, type(e).__name__)
        return None
    oauth = creds.get("claudeAiOauth") if isinstance(creds, dict) else None
    plan = oauth.get("subscriptionType") if isinstance(oauth, dict) else None
    if isinstance(plan, str):
        plan = plan.strip()
        # The file is user-writable in an all-users scan; accept only a plain tier
        # identifier so a crafted value can't inject into logs / the report field.
        if re.fullmatch(r"[A-Za-z0-9_-]{1,64}", plan):
            return plan
    return None


# Claude reports both Max and Ultra as "max". The usage tier in the account profile
# (~/.claude.json) says which; any other tier, or none, keeps "max".
CLAUDE_MAX_TIERS = {"default_claude_max_20x": "ultra", "default_claude_max_5x": "max"}
CLAUDE_PROFILE_MAX_BYTES = 8 * 1024 * 1024


def _claude_max_plan(user_home: Optional[Path]) -> Optional[str]:
    """Which Max-family plan the account in ``<home>/.claude.json`` is on, as a plan id
    ("ultra", "max"), or None when the profile can't be read."""
    if user_home is None:
        return None
    home = Path(user_home)
    raw = _read_own_regular_file(home / ".claude.json", home, CLAUDE_PROFILE_MAX_BYTES)
    try:
        account = json.loads(raw).get("oauthAccount") if raw else None
    except (ValueError, RecursionError, AttributeError):
        return None
    tier = account.get("organizationRateLimitTier") if isinstance(account, dict) else None
    return CLAUDE_MAX_TIERS.get(tier) if isinstance(tier, str) else None


def get_claude_subscription_type(
    username: str,
    claude_binary: Optional[str] = None,
    diagnostics: Optional[List[Dict]] = None,
    user_home: Optional[Path] = None,
) -> Optional[str]:
    """Claude Code plan id for ``username``, with "max" refined to the Max-family plan
    the account is actually on (Max or Ultra). See ``_detect_claude_subscription_type``."""
    plan = _detect_claude_subscription_type(username, claude_binary, diagnostics, user_home)
    if plan == "max":
        plan = _claude_max_plan(user_home) or plan
    return plan


def _detect_claude_subscription_type(
    username: str,
    claude_binary: Optional[str] = None,
    diagnostics: Optional[List[Dict]] = None,
    user_home: Optional[Path] = None,
) -> Optional[str]:
    """
    Get the Claude Code subscription type for a specific user.

    On macOS, first attempts a fast-path read directly from the macOS
    Keychain (~15ms).  Falls back to running 'claude auth status --json'
    as the specified user if the keychain read fails.

    When ``claude_binary`` is ``None``, the command is passed through the
    user's login shell (``shell -lc "claude auth status --json"``) so that
    the shell's PATH resolves the binary.  This covers installations via
    non-standard package managers (volta, pnpm, fnm, asdf, mise, etc.)
    without needing to know the exact install path.

    On macOS when running as root, uses 'launchctl asuser <uid>' to execute
    in the user's Mach bootstrap namespace (required for Keychain access).
    Falls back to 'su - {username} -c ...' if launchctl fails.

    On macOS when running inside a Daemon Container (e.g. Rippling MDM),
    also tries 'launchctl asuser' to escape the sandbox.

    On other platforms or when not running as root, runs directly.

    Args:
        username: System username to run the command as
        claude_binary: Absolute path to the claude binary, or None to
            let the user's login shell resolve ``claude`` via PATH.
        diagnostics: Optional list to collect breadcrumb dicts for
            diagnostic reporting.  When ``None`` (the default), no
            breadcrumbs are recorded and behaviour is identical to
            previous versions.

    Returns:
        Subscription type string (e.g., "max", "pro", "team", "enterprise",
        "api_key") or None if detection fails or user is not logged in
    """
    try:
        is_root = _is_root()
        binary_status = "provided" if claude_binary else "shell_resolution"

        if diagnostics is not None:
            diagnostics.append({
                "category": "plan_detection",
                "message": "Starting plan detection",
                "level": "info",
                "data": {
                    "os": platform.system(),
                    "is_root": is_root,
                    "binary_status": binary_status,
                    "username": username,
                },
            })

        # Fast path: read directly from macOS Keychain (no CLI needed)
        if platform.system() == "Darwin":
            keychain_error: dict = {}
            plan = _get_plan_from_keychain(username, error_info=keychain_error)
            if diagnostics is not None:
                diagnostics.append({
                    "category": "keychain",
                    "message": f"Keychain result: {plan}" if plan else "Keychain returned None",
                    "level": "info" if plan else "warning",
                    "data": {"plan": plan, **keychain_error},
                })
            if plan:
                return plan

        # Fast path: read the cached plan from <user_home>/.claude/.credentials.json
        # (Linux/Windows only). A plain file read that works cross-user in an
        # all-users scan, unlike the CLI below which would read the scanner's own
        # session. Skipped on macOS: there the keychain above is the live source
        # and this file is often stale/leftover, so it must not shadow the CLI.
        if user_home is not None and platform.system() != "Darwin":
            plan = _get_plan_from_credentials_file(user_home)
            if diagnostics is not None:
                diagnostics.append({
                    "category": "credentials_file",
                    "message": f"Credentials-file result: {plan}" if plan else "Credentials file returned None",
                    "level": "info" if plan else "warning",
                    "data": {"plan": plan},
                })
            if plan:
                return plan

        # Build the auth command — full path when known, bare name otherwise
        if claude_binary:
            auth_cmd = f"{shlex.quote(claude_binary)} auth status --json"
        else:
            auth_cmd = "claude auth status --json"

        # CLI fallback: spawn 'claude auth status --json'
        is_darwin = platform.system() == "Darwin"
        is_container = is_darwin and _is_daemon_container()
        use_launchctl = is_darwin and (is_root or is_container)

        if use_launchctl:
            uid = _get_uid_for_user(username)
            launchctl = _safe_helper("launchctl")
            sudo = _safe_helper("sudo")
            if uid is not None and launchctl and sudo:
                shell = _get_compatible_shell(username)
                # asuser adopts the namespace but not the uid; sudo drops it.
                cmd = [
                    launchctl, "asuser", str(uid),
                    sudo, "-n", "-u", username,
                    shell, "-lc",
                    auth_cmd,
                ]
                run_error: dict = {}
                ok, plan, auth_method, key_source = _run_auth_status(
                    cmd, username, method="launchctl asuser", error_info=run_error
                )
                if diagnostics is not None:
                    diagnostics.append({
                        "category": "launchctl_asuser",
                        "message": f"ok={ok}, plan={plan}",
                        "level": "info" if ok else "warning",
                        "data": {"ok": ok, "plan": plan, "auth_method": auth_method, "key_source": key_source, "uid": uid, "shell": shell, **run_error},
                    })
                if ok:
                    return plan
                logger.debug(
                    f"launchctl asuser failed for {username}, "
                    f"trying fallback"
                )
            else:
                logger.debug(
                    f"Could not resolve UID for {username}, "
                    f"skipping launchctl asuser"
                )
                if diagnostics is not None:
                    diagnostics.append({
                        "category": "launchctl_asuser",
                        "message": "UID resolution failed, skipping launchctl",
                        "level": "warning",
                        "data": {"uid": None},
                    })

        # Fallback for root on macOS: su - username
        if is_darwin and is_root:
            cmd = [
                "su", "-", username, "-c",
                auth_cmd,
            ]
            run_error = {}
            ok, plan, auth_method, key_source = _run_auth_status(cmd, username, method="su", error_info=run_error)
            if diagnostics is not None:
                diagnostics.append({
                    "category": "su_fallback",
                    "message": f"ok={ok}, plan={plan}",
                    "level": "info" if ok else "warning",
                    "data": {"ok": ok, "plan": plan, "auth_method": auth_method, "key_source": key_source, **run_error},
                })
            if ok:
                return plan

        # Direct execution — final fallback for all platforms
        shell_fallback = False
        if claude_binary:
            cmd = [claude_binary, "auth", "status", "--json"]
        else:
            # No binary path known — use login shell to resolve via PATH
            shell_fallback = True
            shell = _get_compatible_shell(username)
            cmd = [shell, "-lc", auth_cmd]
        env = None
        if is_container:
            real_home = _get_real_home(username)
            if real_home:
                env = dict(os.environ)
                env["HOME"] = real_home
                logger.debug(
                    f"Overriding HOME to {real_home} for {username} "
                    f"(daemon container detected)"
                )
        run_error = {}
        ok, plan, auth_method, key_source = _run_auth_status(
            cmd, username, method="direct", env=env, error_info=run_error
        )
        # Distinguishes "we declined to run it" from "it ran and said nothing".
        gate_refused = safe_exec_argv(cmd) is None
        if diagnostics is not None:
            diagnostics.append({
                "category": "direct_exec",
                "message": f"ok={ok}, plan={plan}",
                "level": "info" if ok else "warning",
                "data": {
                    "ok": ok,
                    "plan": plan,
                    "auth_method": auth_method,
                    "key_source": key_source,
                    "binary": claude_binary,
                    "shell_fallback": shell_fallback,
                    "gate_refused": gate_refused,
                    "daemon_container": is_container if is_darwin else False,
                    **run_error,
                },
            })
        return plan

    except Exception as e:
        logger.debug(f"Unexpected error getting subscription for {username}: {e}")
        if diagnostics is not None:
            diagnostics.append({
                "category": "unexpected_error",
                "message": f"{type(e).__name__}: {e}",
                "level": "error",
                "data": {"error_type": type(e).__name__, "error_message": str(e)},
            })
        return None


# ---------------------------------------------------------------------------
# Cursor IDE subscription plan detection
# ---------------------------------------------------------------------------


def _get_cursor_db_path(user_home: Path) -> Optional[Path]:
    """Return the path to Cursor's state.vscdb for the given user home directory.

    Supports macOS and Windows. Returns None if the platform is unsupported
    or the database file does not exist.

    Args:
        user_home: Path to the user's home directory.

    Returns:
        Path to state.vscdb or None.
    """
    system = platform.system()
    if system == "Darwin":
        db_path = user_home / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    elif system == "Windows":
        db_path = user_home / "AppData" / "Roaming" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    elif system == "Linux":
        db_path = user_home / ".config" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    else:
        return None

    if not db_path.is_file():
        return None

    return db_path


def get_cursor_subscription_type(user_home: Path) -> Optional[str]:
    """Get the Cursor IDE subscription plan for a specific user.

    Reads the plan string from Cursor's SQLite state database using a
    temporary copy to avoid holding locks on the live file.

    Args:
        user_home: Path to the user's home directory.

    Returns:
        Plan string (e.g. "pro", "enterprise", "free", "business")
        or None if detection fails.
    """
    temp_db_path = None
    try:
        db_path = _get_cursor_db_path(user_home)
        if db_path is None:
            return None

        with tempfile.NamedTemporaryFile(suffix=".vscdb", delete=False) as temp_db:
            temp_db_path = temp_db.name

        shutil.copy2(db_path, temp_db_path)

        conn = sqlite3.connect(temp_db_path, timeout=CURSOR_DB_TIMEOUT)
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM ItemTable WHERE key = ?", (CURSOR_PLAN_KEY,))
            row = cursor.fetchone()
        finally:
            conn.close()

        if not row:
            return None

        raw_value = row[0]
        if isinstance(raw_value, bytes):
            plan = raw_value.decode("utf-8", errors="ignore").strip()
        else:
            plan = str(raw_value).strip()

        return plan if plan else None

    except Exception:
        return None
    finally:
        if temp_db_path:
            try:
                Path(temp_db_path).unlink(missing_ok=True)
            except Exception:
                pass


def _windows_process_is_elevated():
    """True/False, or None when the check could not run.

    Shares one probe with the detectors so telemetry can never report a
    privilege the scan did not actually have. SYSTEM is not in the
    Administrators group, so it must be recognised by SID first, exactly as
    ``is_running_as_admin`` does; None still means the check could not run.
    """
    from .windows_extraction_helpers import (
        _running_as_local_system,
        windows_admin_state,
    )
    if _running_as_local_system():
        return True
    return windows_admin_state()


def _binary_in_cwd(path: str) -> bool:
    """True if ``path`` is inside the current working directory (a possible
    planted binary). A binary directly in the cwd counts even at a filesystem
    root; the nested-subtree check is skipped for a root cwd so real PATH installs
    aren't rejected. Case-folded for Windows. Fails closed on error."""
    try:
        nc = os.path.normcase  # case-fold on Windows; no-op on POSIX
        real_cwd = os.path.realpath(os.getcwd())
        cwd_is_root = os.path.dirname(real_cwd) == real_cwd
        abs_parent = os.path.dirname(os.path.abspath(path))
        # Check the parent lexically (catches a leaf like <cwd>/auggie) and
        # resolved (catches symlinks that would escape the tree).
        for parent, base in ((abs_parent, os.path.abspath(os.getcwd())),
                             (os.path.realpath(abs_parent), real_cwd)):
            parent, base = nc(parent), nc(base)
            if parent == base:
                return True
            if not cwd_is_root:
                try:
                    if os.path.commonpath([parent, base]) == base:
                        return True
                except ValueError:
                    pass  # different drive -> not under this cwd
        return False
    except OSError:
        return True


def _is_safe_exec_path(path: str) -> bool:
    """True if a resolved binary at ``path`` is safe to execute during a scan — not
    one another local account could have planted. POSIX: the binary and the
    every directory above it must be owned by the running user or root and not
    group/world-writable, so a shared-writable PATH entry (e.g. a group-writable
    ``/usr/local/bin``) can't supply it. Ancestors are walked because a writable one
    lets the binary be swapped underneath an otherwise safe leaf. Windows has no
    comparable cheap check, so only the CWD guard applies there. Fails closed on any
    error."""
    if os.name == "nt":
        return True
    try:
        euid = os.geteuid()
        target = os.path.realpath(path)
        while True:
            info = os.stat(target)
            if info.st_uid not in (euid, 0):
                return False
            if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                return False
            parent = os.path.dirname(target)
            if parent == target:
                return True
            target = parent
    except OSError:
        return False


# A directory that is named as a shim directory, rather than one that merely
# contains the letters: a real account was called ``omershimonatzmon``, and a
# substring test refuses that user's own installs.
_SHIM_DIR = re.compile(r"^(?:.*[-_.])?shims?$", re.IGNORECASE)

_SESSION_SHIM_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def is_session_temp_path(path) -> bool:
    """True when ``path`` is a per-session shim rather than an installation.

    A tool that wraps other tools writes throwaway shims into the temp dir and
    prepends them to PATH, so a ``which`` lookup answers with the wrapper: an
    install that never existed, with no version, under a new UUID each session.

    Under a temp dir is necessary but not sufficient -- tests root synthetic
    filesystems at ``mkdtemp()``, so ``<tmp>/home/alice/...`` is an ordinary
    fixture. A directory named as a shim directory -- ``shims``, or anything
    ending ``-shims`` such as cmux's -- or a UUID-named parent is what separates
    them. Named, not merely containing: a real account is called
    ``omershimonatzmon``. Ownership says nothing here: a per-user temp dir is mode 700 and so
    passes ``_is_safe_exec_path``.
    """
    if not path:
        return False
    try:
        resolved = os.path.realpath(str(path))
    except (OSError, ValueError):
        # Resolution can fail -- a link loop raises on Windows. Resolve the
        # parent instead, which cannot loop, rather than giving up: otherwise a
        # shim whose target will not resolve is reported as an install. The
        # parent has to be resolved too, since the roots are, and a temp dir is
        # reached through a symlink on macOS and a short name on Windows.
        try:
            resolved = os.path.join(
                os.path.realpath(os.path.dirname(str(path))),
                os.path.basename(str(path)))
        except (OSError, ValueError):
            return False

    if not _under_temp_root(resolved):
        return False

    parts = resolved.split(os.sep)
    if any(_SHIM_DIR.match(part) for part in parts):
        return True
    return bool(len(parts) >= 2 and _SESSION_SHIM_UUID.match(parts[-2]))


def _under_temp_root(resolved: str) -> bool:
    """True if ``resolved`` -- an already-resolved path -- lies in a temp dir."""
    roots = []
    try:
        roots.append(tempfile.gettempdir())
    except Exception:
        pass
    # TMPDIR is per-user on macOS, so the shared temp dirs are listed too.
    # _path_within resolves each root, which collapses the macOS /private forms.
    roots.extend(["/tmp", "/var/tmp", "/var/folders"])
    return any(_path_within(resolved, root) for root in roots)


def _plain_windows_path(target: str) -> str:
    """``target`` without Windows' extended-length prefix.

    ``os.readlink`` answers with the ``\\\\?\\`` form there. Kept as given it
    would record one install under two spellings depending on whether it was
    reached through a link, and it would not match a temp root either.
    """
    if target.startswith("\\\\?\\UNC\\"):
        return "\\\\" + target[8:]
    if target.startswith("\\\\?\\"):
        return target[4:]
    return target


def _stable_path(candidate: str) -> str:
    """``candidate``, or what it points at when it is a link inside a temp dir.

    A wrapper may plant a symlink to the real binary rather than a script. That
    is not a shim by the rule above -- it resolves outside temp -- but the
    link's own path goes away with the session, so recording it would report a
    different install on the next scan.

    Followed one link at a time, and only while the link itself sits in temp.
    Resolving the whole chain would walk past the install and land on what it
    points at: a Homebrew or version-manager binary is itself a link into a
    versioned directory, so the same install would be recorded as
    ``/opt/homebrew/bin/codex`` when found directly and as
    ``Caskroom/codex/0.139.0/bin/codex`` when found through a temp link -- two
    names for one install, and a new one on every upgrade.
    """
    try:
        path = candidate
        seen = set()
        while os.path.islink(path):
            if not _under_temp_root(os.path.realpath(os.path.dirname(path))):
                break           # the link is an install's own path; keep it
            target = _plain_windows_path(os.readlink(path))
            if not os.path.isabs(target):
                target = os.path.join(os.path.dirname(path), target)
            target = os.path.normpath(target)
            if target in seen:  # a loop; nothing stable to report
                return candidate
            seen.add(target)
            path = target
        return path
    except (OSError, ValueError):
        return candidate


def _path_within(resolved: str, root: str) -> bool:
    """True if ``resolved`` is ``root`` or sits beneath it. Never raises.

    Matched against the root both as given and resolved, and without regard to
    case where the platform ignores it. A path is not always fully resolvable --
    a link loop leaves a Windows short name in place -- and a short name matches
    neither the long name a resolved root carries nor the other way around, so
    one spelling alone lets such a path past.
    """
    spellings = [root]
    try:
        spellings.append(os.path.realpath(root))
    except (OSError, ValueError):
        pass
    target = os.path.normcase(resolved)
    for spelling in spellings:
        prefix = os.path.normcase(spelling).rstrip(os.sep)
        if not prefix:
            continue
        if target == prefix or target.startswith(prefix + os.sep):
            return True
    return False


def install_from_lookup(found):
    """The install to report for what a PATH lookup answered, or None.

    Takes the hits in the order the lookup listed them and answers with the
    first that is not a shim -- ``which`` prints one, ``where`` prints every
    match. When every hit is a shim the rest of PATH is searched, because a
    shim prepended to PATH hides a real install further along it and reporting
    nothing would turn a real install into no install at all.

    Takes the lookup's result rather than making the call, so each detector
    keeps its own ``which`` -- that call is the seam the detector tests patch.
    """
    shim_name = None
    for line in (found or "").splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        if not is_session_temp_path(candidate):
            return _stable_path(candidate)
        shim_name = shim_name or os.path.basename(candidate)
    if not shim_name:
        return None
    walked = _next_real_install_on_path(shim_name)
    return _stable_path(walked) if walked else None


def _next_real_install_on_path(name, path_env=None) -> Optional[str]:
    """The first executable ``name`` on ``path_env`` that is not a session shim.

    ``path_env`` defaults to this process's PATH. A root scan must pass the
    scanned user's own PATH instead, or the scanner's install gets attributed
    to a user who only has a shim.

    Deliberately not ``_which_no_cwd``: that refuses a group-writable directory,
    and ``/opt/homebrew/bin`` is group-writable by design, so it would drop the
    install this is recovering. POSIX-shaped, which is where ``which`` runs.
    """
    if not name:
        return None
    if path_env is None:
        path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        # Absolute only: PATH may hold "." or another relative entry, and a
        # match found through one would be recorded as a path relative to
        # wherever the scan happened to be running.
        if not entry or not os.path.isabs(entry):
            continue
        candidate = os.path.join(entry, name)
        try:
            if not (os.path.isfile(candidate) and os.access(candidate, os.X_OK)):
                continue
        except OSError:
            continue
        if not is_session_temp_path(candidate):
            return candidate
    return None


def _which_no_cwd(name: str) -> Optional[str]:
    """``shutil.which`` that rejects a match planted in the CWD or supplied by a
    shared-writable directory another local account could plant into."""
    found = shutil.which(name)
    if not found:
        return None
    found = os.path.abspath(found)
    if _binary_in_cwd(found) or not _is_safe_exec_path(found):
        return None
    return found


def _is_own_passwd_home(user_home: Optional[Path]) -> bool:
    """True if ``user_home`` is the home of the account this process runs as.

    Compares the passwd home on POSIX, never the spoofable ``$HOME``; Windows
    compares ``Path.home()``. Says nothing about privilege, so it answers only
    "is this the home my environment describes". A caller that must also refuse a
    privileged process wants :func:`_is_scanning_users_own_home`. Fails closed."""
    if user_home is None:
        return False
    try:
        if platform.system() == "Windows":
            own_home = Path.home()
        else:
            if not hasattr(os, "geteuid"):
                return False
            try:
                own_home = Path(pwd.getpwuid(os.geteuid()).pw_dir) if pwd else Path.home()
            except (KeyError, OSError):
                return False  # arbitrary UID with no passwd entry — soft-fail
        return Path(user_home).resolve() == own_home.resolve()
    except (OSError, RuntimeError):
        return False


def _is_scanning_users_own_home(user_home: Optional[Path]) -> bool:
    """True only if ``user_home`` is the scanning account's own home and the
    process isn't privileged. Both the plan probe and the detector PATH fallbacks
    gate on this so they can't drift. POSIX refuses ``euid == 0`` and compares the
    passwd home (not the spoofable ``$HOME``); Windows refuses an admin token and
    compares ``Path.home()``. Fails closed on any error."""
    try:
        if platform.system() == "Windows":
            if _windows_process_is_elevated():
                return False
        elif not hasattr(os, "geteuid") or os.geteuid() == 0:
            return False
    except (OSError, RuntimeError):
        return False
    return _is_own_passwd_home(user_home)


_AUGMENT_TENANT_HOST_SUFFIX = ".augmentcode.com"
_SESSION_MAX_BYTES = 1_000_000  # session.json is well under a KB; cap the read


def _windows_system_dir() -> Optional[str]:
    """The real Windows system directory (e.g. ``C:\\Windows\\System32``) from the OS
    via ``GetSystemDirectoryW``, not the ``%SystemRoot%`` env — so a caller-controlled
    env can't steer a trusted-path lookup. None on failure. Windows only."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
        k32.GetSystemDirectoryW.restype = wintypes.UINT
        buf = ctypes.create_unicode_buffer(260)
        n = k32.GetSystemDirectoryW(buf, 260)
        if not n or n >= 260:
            return None
        return buf.value
    except (OSError, ValueError, AttributeError):
        return None


def _trusted_curl() -> Optional[str]:
    """Absolute path to the system curl (trusted OS locations only, never PATH),
    or None. Keeps a privileged scan from handing the token to a planted curl."""
    if platform.system() == "Windows":
        sysdir = _windows_system_dir()
        if not sysdir:
            return None
        candidates = [os.path.join(sysdir, "curl.exe")]
    else:
        candidates = ["/usr/bin/curl", "/bin/curl"]
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _is_symlink_or_reparse(p: Path) -> bool:
    """True if ``p`` is a symlink or a Windows reparse point (junction), which
    could redirect a read elsewhere. Fails closed (True) if undetermined."""
    try:
        st = os.lstat(str(p))
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(getattr(st, "st_file_attributes", 0) & reparse)


def _strip_extended_prefix(p: str) -> str:
    """Drop a Windows extended-length prefix (``\\\\?\\``, ``\\??\\``, ``\\\\?\\UNC\\``)
    so a ``GetFinalPathNameByHandle`` result compares against a plain ``realpath``."""
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[len("\\\\?\\UNC\\"):]
    for pre in ("\\\\?\\", "\\??\\"):
        if p.startswith(pre):
            return p[len(pre):]
    return p


def _windows_final_path(fd: int) -> Optional[str]:
    """The real filesystem path an open fd points to (junctions/symlinks resolved),
    read from the handle so a later path swap can't change it. None on any failure.
    Windows only; a privileged scan uses this instead of an owner check because
    Windows file ownership is unreliable (elevated writes are owned by the
    Administrators group, not the user)."""
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                                                  wintypes.DWORD, wintypes.DWORD]
        k32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
        handle = msvcrt.get_osfhandle(fd)
        needed = k32.GetFinalPathNameByHandleW(handle, None, 0, 0)  # NORMALIZED|DOS
        if not needed:
            return None
        buf = ctypes.create_unicode_buffer(needed)
        if not k32.GetFinalPathNameByHandleW(handle, buf, needed, 0):
            return None
        return buf.value
    except (OSError, ValueError, AttributeError):
        return None


def _read_own_regular_file(path: Path, owner_ref: Path, max_bytes: int) -> Optional[str]:
    """Read up to ``max_bytes`` of ``path`` as a regular file inside ``owner_ref``'s
    home, or None. Hardened for an all-users scan: refuses redirects and non-regular
    files, and re-checks the opened fd. Cross-user reads are allowed on both
    platforms — POSIX verifies the fd's own owner, Windows verifies the handle's
    real path stays inside the home (ownership is unreliable there)."""
    # Refuse a redirect at the file or its parent dir, and capture the file's own
    # identity — lstat never follows — to compare against the opened fd below.
    if _is_symlink_or_reparse(path.parent) or _is_symlink_or_reparse(path):
        return None
    try:
        lst = os.lstat(str(path))
    except OSError:
        return None
    if not stat.S_ISREG(lst.st_mode):
        return None
    try:
        fd = os.open(str(path),
                     os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None  # FIFO/device/dir — don't block or stream
        # The opened fd must be the exact file lstat saw before the open — same
        # inode and device — which catches a symlink/junction swapped in around
        # the open (Windows has no effective O_NOFOLLOW for junctions).
        if (st.st_ino, st.st_dev) != (lst.st_ino, lst.st_dev):
            return None
        # The file must belong to the home's owner. A pathname re-check (realpath,
        # stat) can't guarantee this: a parent junction can be swapped back before
        # it runs, so only the fd is trusted.
        if platform.system() == "Windows":
            # Windows ownership is unreliable (elevated writes are Administrators-
            # owned, not the user's), so verify the handle's REAL path instead:
            # GetFinalPathNameByHandle resolves every junction/symlink from the open
            # handle, so a redirect swapped in around the open resolves to its true
            # target and is refused when it falls outside the owner's home.
            final = _windows_final_path(fd)
            if final is None:
                return None
            real = os.path.normcase(_strip_extended_prefix(final))
            home = os.path.normcase(_strip_extended_prefix(os.path.realpath(str(owner_ref))))
            if not (real == home or real.startswith(home.rstrip("\\") + "\\")):
                return None
        else:
            # POSIX: the fd's own owner can't be forged by a path swap.
            try:
                if st.st_uid != os.stat(str(owner_ref)).st_uid:
                    return None
            except OSError:
                return None
        return os.read(fd, max_bytes).decode("utf-8", "replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def _augment_tenant_host(url: str) -> Optional[str]:
    """Return the host if ``url`` is an ``https://…augmentcode.com`` tenant URL,
    else None. The only gate on where the token is sent, so it rejects anything
    that could resolve elsewhere or break the curl config. String parsing only
    (no urllib, for Zscaler)."""
    if not url or "://" not in url:
        return None
    # Reject spaces/control chars — they'd break the config line built from this.
    if any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None
    scheme, rest = url.split("://", 1)
    if scheme.lower() != "https":
        return None
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in host:                      # strip user:pass@ credentials
        host = host.rsplit("@", 1)[1]
    if host.startswith("["):             # IPv6 literal — never an Augment tenant
        return None
    host = host.split(":", 1)[0].lower()   # strip :port
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", host):   # real host chars only
        return None
    if host == "augmentcode.com" or host.endswith(_AUGMENT_TENANT_HOST_SUFFIX):
        return host
    return None


def _read_auggie_session(user_home: Path) -> Optional[Tuple[str, str]]:
    """Return ``(tenant_base_url, access_token)`` from ``~/.augment/session.json``,
    or None. A plain file read, so it works for any user's home in an all-users
    scan; the base URL is rebuilt from the validated host only."""
    home = Path(user_home)
    raw = _read_own_regular_file(home / ".augment" / "session.json", home, _SESSION_MAX_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    token = data.get("accessToken")
    tenant = data.get("tenantURL")
    if not isinstance(token, str) or not isinstance(tenant, str):
        return None
    # Usable as a header value: bounded, no control chars.
    if not 0 < len(token) <= 4096 or any(ord(c) < 32 or ord(c) == 127 for c in token):
        return None
    host = _augment_tenant_host(tenant)
    if host is None:
        return None
    return "https://" + host + "/", token


def _read_auggie_plan_via_cli(user_home: Path) -> Optional[str]:
    """Fallback plan lookup: ask the user's own ``auggie`` CLI. Only runs in a
    self-scan (``_is_scanning_users_own_home`` — same gate the detector uses), so
    a privileged all-users scan never executes another user's binary. Used when the
    stored token is expired/invalid and the billing API can't answer; the CLI reads
    (and can refresh) its own session. ``auggie account status --json`` prints
    ``planName``."""
    if not _is_scanning_users_own_home(user_home):
        return None
    auggie = _which_no_cwd("auggie")
    if auggie is None:
        return None
    try:
        result = subprocess.run(
            [auggie, "account", "status", "--json"],
            capture_output=True, text=True, timeout=AUTH_STATUS_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.debug("auggie account status fallback failed: %s", e)
        return None
    if result.returncode != 0:
        logger.debug("auggie account status rc=%s", result.returncode)
        return None
    try:
        parsed = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    plan = parsed.get("planName")
    if not isinstance(plan, str):
        return None
    plan = plan.strip()
    if not plan or len(plan) > 100 or not plan.isprintable():
        return None
    return plan


def get_auggie_subscription_type(user_home: Optional[Path]) -> Optional[str]:
    """Get the Auggie (Augment) subscription plan for ``user_home``, or None.

    Auggie keeps no plan on disk. Primary path: read the session token from
    ``~/.augment/session.json`` and query Augment's billing endpoint with curl — a
    file read plus an HTTP call, never running a binary, so it works for any user in
    an all-users scan. If that can't answer (a dead/expired token, unreadable
    session, no curl) and we're scanning our OWN home, fall back to the user's
    ``auggie`` CLI. Best-effort, optional field.
    """
    if user_home is None:
        return None
    plan = _auggie_plan_via_billing_api(user_home)
    if plan is not None:
        return plan
    return _read_auggie_plan_via_cli(user_home)


def _auggie_plan_via_billing_api(user_home: Path) -> Optional[str]:
    """Query Augment's billing endpoint for the plan using the stored session
    token, or None. See ``get_auggie_subscription_type`` for the overall flow."""
    # Trusted curl only, never PATH (see _trusted_curl).
    curl = _trusted_curl()
    if curl is None:
        logger.debug("no trusted curl found; skipping auggie plan lookup")
        return None
    session = _read_auggie_session(user_home)
    if session is None:
        return None
    base_url, token = session

    # Token goes via the stdin config, never argv (not ps-visible). curl (not
    # urllib) uses the system cert store, for customer VPN/proxy CAs (Zscaler).
    def _cfg_quote(value: str) -> str:
        return value.replace("\\", "\\\\").replace('"', '\\"')
    config = (
        'silent\n'
        'fail\n'                 # non-2xx -> non-zero exit, no error body to parse
        'proto = "=https"\n'     # https only, even if the URL were somehow rewritten
        'max-filesize = %d\n'    # bound the response so it can't inflate memory
        'request = "POST"\n'
        'header = "Authorization: Bearer %s"\n'
        'header = "Content-Type: application/json"\n'
        'data = "{}"\n'
        'max-time = %d\n'
        'url = "%s"\n'
    ) % (_SESSION_MAX_BYTES, _cfg_quote(token), AUTH_STATUS_TIMEOUT,
         _cfg_quote(base_url + "get-billing-summary"))

    try:
        result = subprocess.run(
            # -q: ignore any ambient ~/.curlrc on this token-bearing request.
            [curl, "-q", "--config", "-"],
            input=config,
            capture_output=True,
            text=True,
            timeout=AUTH_STATUS_TIMEOUT + 5,
        )
    except subprocess.TimeoutExpired:
        logger.debug("auggie billing lookup timed out")
        return None
    except OSError as e:
        logger.debug("Could not run auggie billing lookup: %s", e)
        return None

    if result.returncode != 0:
        # Log the code only — curl output can carry account details.
        logger.debug("auggie billing lookup curl rc=%s", result.returncode)
        return None
    try:
        parsed = json.loads(result.stdout.strip())
    except json.JSONDecodeError:
        logger.debug("auggie billing lookup returned non-JSON")
        return None
    if not isinstance(parsed, dict):
        return None
    plan = parsed.get("plan_name")
    if not isinstance(plan, str):
        return None
    plan = plan.strip()
    # Bound it before it enters logs/report: printable only (rejects control
    # chars, DEL, and line/paragraph separators that could smear a log line).
    if not plan or len(plan) > 100 or not plan.isprintable():
        return None
    return plan


# ---------------------------------------------------------------------------
# Sentry error reporting via raw HTTP (no SDK dependency)
# ---------------------------------------------------------------------------

_SENTRY_DSN = os.environ.get(
    "AI_DISCOVERY_SENTRY_DSN",
    "https://62a73a0043568547cb63a35394b63906@o4509196569149440.ingest.us.sentry.io/4510874666663936",
)
_SENTRY_ENV = os.environ.get("AI_DISCOVERY_SENTRY_ENV", "production")
# Every event sent to Sentry is also copied here, unless AI_DISCOVERY_SENTRY_DSN is set (even to empty).
_GLITCHTIP_DSN = "" if "AI_DISCOVERY_SENTRY_DSN" in os.environ else (
    "https://09d866a8f3f34a269220c73a069e3e49@sentry.unboundsecurity.ai/7"
)


def _parse_sentry_dsn(dsn: str) -> Optional[Dict[str, str]]:
    """Parse a Sentry DSN into its components."""
    try:
        # https://<key>@<host>/<project_id>
        scheme_rest = dsn.split("://", 1)
        scheme = scheme_rest[0]
        key_host_project = scheme_rest[1]
        key, host_project = key_host_project.split("@", 1)
        host, project_id = host_project.rsplit("/", 1)
        return {
            "key": key,
            "host": host,
            "project_id": project_id,
            "store_url": f"{scheme}://{host}/api/{project_id}/store/",
        }
    except Exception:
        return None


# Low-cardinality no_tools_found discriminators (bools + small ints); duration_ms stays in extra.
_SENTRY_TAG_KEYS = (
    "device_id", "app_name", "system_user",
    "tool_name", "domain", "phase", "http_code",
    "is_root", "is_elevated", "detect_scope",
    "used_fallback_user", "homes_enumerated", "users_scanned",
    "scan_event", "config_dirs_present", "config_dirs", "wsl_distros",
    "rejected_count", "rejected_reasons", "rejected_tools", "config_dirs_age_days",
    "npm_prefix", "vscode_editors", "vscode_bundles", "vscode_registry", "cowork_probe",
    "xcode_probe", "copilot_xcode_probe", "copilot_app_probe", "vs_probe", "user_path_dirs",
    # Scalars only: entry names are unbounded cardinality, so the listing stays in extra.
    "install_surfaces_total", "install_surfaces_truncated",
)

# Per-run guards. report_to_sentry() is wired into ~20 previously log-only paths
# (including the detect_all_tools loop) and shells out to curl synchronously. On a
# machine where the Sentry endpoint is slow or blocked (the corporate-proxy / Zscaler
# fleets this tool targets), an unguarded fan-out of failures would add the curl
# timeout to every failing step and stretch a fast scan into minutes. These bound it:
#   - dedup by signature + a hard cap, since Sentry dedups server-side anyway, so N
#     identical curls buy nothing;
#   - a circuit breaker that stops calling Sentry for the rest of the run once the
#     transport looks dead.
# Single-threaded by design: only the main scan thread calls report_to_sentry() (the
# heartbeat thread never does), so no locking is needed. A discovery run is a
# short-lived process, so "per run" == process lifetime; reset_sentry_run_state()
# restores the clean starting point for long-lived test processes.
_SENTRY_MAX_EVENTS_PER_RUN = 30
_SENTRY_BREAKER_THRESHOLD = 3
_sentry_sent_signatures = set()
_sentry_event_count = 0
_sentry_consecutive_fails = 0
_sentry_dead_this_run = False
_glitchtip_consecutive_fails = 0

# Threads that may not report: the per-run state above has no lock.
_sentry_thread_state = threading.local()


def silence_sentry_on_this_thread() -> None:
    """Make report_to_sentry a no-op on the calling thread, for a background
    thread whose sends can fail (the scan heartbeat)."""
    _sentry_thread_state.silenced = True


@contextlib.contextmanager
def sentry_silenced():
    """report_to_sentry is a no-op on this thread inside the block, for a send whose failure is expected."""
    previous = getattr(_sentry_thread_state, "silenced", False)
    _sentry_thread_state.silenced = True
    try:
        yield
    finally:
        _sentry_thread_state.silenced = previous


# Held by reference, so the fields main() adds later (device_id, run_id) reach
# every event without each call site having to thread the context through.
_sentry_run_context: Dict = {}


def set_sentry_run_context(context: Dict) -> None:
    """Register the run context merged into every ``report_to_sentry`` event."""
    global _sentry_run_context
    _sentry_run_context = context


# Binaries found on disk but not attributed; a silent rejection is otherwise
# indistinguishable from never having found the tool at all.
_REJECTED_BINARIES_CAP = 10
_rejected_binaries = []

# VS Code-family app bundles whose extensions dir was found this run. Without it a
# zero-tool scan on a machine that is plainly using VS Code cannot say whether no
# install was found at any probed path or one was found and its bundled Copilot
# folder was absent — the fix differs completely between the two.
_VSCODE_BUNDLES_CAP = 8
_vscode_bundles_found = set()
# Dirs between an app bundle and its extensions dir: <bundle>/Contents/Resources/app
# on macOS, <install>/resources/app elsewhere, and bare <install> for the Linux
# distro layout.
_VSCODE_BUNDLE_TAIL = frozenset({"extensions", "app", "resources", "contents"})

# Both halves of the Cowork gate return a bare None, so absent, denied and never-installed read alike.
_COWORK_PROBES_CAP = 9
_cowork_probes = set()

# Same for the Xcode gate, plus the agent subfolders that say which extractors are worth building.
_XCODE_PROBES_CAP = 8
_xcode_probes = set()
_copilot_xcode_probes = set()
_copilot_app_probes = set()
# Two-part gate, so a bare None cannot say which half was missing. Own cap: runs per user.
_VS_PROBES_CAP = 16
_vs_probes = set()

# Root scans skip the probe by design, so "not_probed" is expected there.
_npm_prefix_state = "not_probed"
_NPM_PREFIX_UNSET = object()
_npm_prefix_cached = _NPM_PREFIX_UNSET


def _npm_global_prefix() -> Optional[str]:
    """``npm prefix -g``, resolved once per run. It reports the SCANNER's npm, so it
    cannot vary between the tools and users a scan walks, and the resolver is called
    once per pair — 9 call sites times every profile on the machine."""
    global _npm_prefix_cached, _npm_prefix_state
    if _npm_prefix_cached is _NPM_PREFIX_UNSET:
        prefix = run_command(["npm", "prefix", "-g"], COMMAND_TIMEOUT)
        _npm_prefix_cached = prefix.strip() if prefix and prefix.strip() else None
        _npm_prefix_state = "resolved" if _npm_prefix_cached else "unresolved"
    return _npm_prefix_cached


def record_rejected_binary(candidate, reason: str) -> None:
    """Note a real binary that was found and then not attributed. Never raises."""
    try:
        if len(_rejected_binaries) < _REJECTED_BINARIES_CAP:
            _rejected_binaries.append((str(candidate), reason))
    except Exception:
        pass


def rejected_binaries() -> list:
    """The run's rejected binaries as ``(path, reason)`` pairs."""
    return list(_rejected_binaries)


def record_cowork_probe(part: str, state: str) -> None:
    """Note how one half of the Cowork gate resolved. Never raises."""
    try:
        if len(_cowork_probes) < _COWORK_PROBES_CAP:
            _cowork_probes.add(f"{part}:{state}")
    except Exception as e:
        logger.debug("Could not record Cowork probe %r:%r: %s", part, state, e, exc_info=True)


def cowork_probes() -> list:
    """This run's Cowork gate outcomes as ``<part>:<present|absent|unreadable>``."""
    return sorted(_cowork_probes)


def record_xcode_probe(part: str, state: str) -> None:
    """Note how one part of the Xcode gate resolved. Never raises."""
    try:
        if len(_xcode_probes) < _XCODE_PROBES_CAP:
            _xcode_probes.add(f"{part}:{state}")
    except Exception as e:
        logger.debug("Could not record Xcode probe %r:%r: %s", part, state, e, exc_info=True)


def xcode_probes() -> list:
    """This run's Xcode gate outcomes as ``<part>:<state>``."""
    return sorted(_xcode_probes)


def record_copilot_xcode_probe(part: str, state: str) -> None:
    """Note how one part of the Copilot for Xcode gate resolved. Never raises."""
    try:
        if len(_copilot_xcode_probes) < _XCODE_PROBES_CAP:
            _copilot_xcode_probes.add(f"{part}:{state}")
    except Exception as e:
        logger.debug("Could not record Copilot for Xcode probe %r:%r: %s", part, state, e, exc_info=True)


def copilot_xcode_probes() -> list:
    """This run's Copilot for Xcode gate outcomes as ``<part>:<state>``."""
    return sorted(_copilot_xcode_probes)


def record_copilot_app_probe(part: str, state: str) -> None:
    """Note how one Copilot app install dir resolved. Never raises."""
    try:
        if len(_copilot_app_probes) < _XCODE_PROBES_CAP:
            _copilot_app_probes.add(f"{part}:{state}")
    except Exception as e:
        logger.debug("Could not record Copilot app probe %r:%r: %s", part, state, e, exc_info=True)


def copilot_app_probes() -> list:
    """This run's Copilot app install-dir outcomes as ``<part>:<state>``."""
    return sorted(_copilot_app_probes)


def record_vs_probe(part: str, state: str) -> None:
    """Note how one part of the Visual Studio gate resolved. Never raises."""
    try:
        if len(_vs_probes) < _VS_PROBES_CAP:
            _vs_probes.add(f"{part}:{state}")
    except Exception as e:
        logger.debug("Could not record Visual Studio probe %r:%r: %s", part, state, e, exc_info=True)


def vs_probes() -> list:
    """This run's Visual Studio gate outcomes as ``<part>:<state>``."""
    return sorted(_vs_probes)


def record_vscode_bundle_probe(ext_root) -> None:
    """Note a VS Code-family app bundle whose extensions dir exists. Never raises."""
    try:
        ext_root = Path(ext_root)
        if not ext_root.is_dir():
            return
        parts = list(ext_root.parts)
        while parts and parts[-1].lower() in _VSCODE_BUNDLE_TAIL:
            parts.pop()
        if len(_vscode_bundles_found) < _VSCODE_BUNDLES_CAP:
            _vscode_bundles_found.add(parts[-1] if parts else str(ext_root))
    except (OSError, ValueError, TypeError):
        pass


def vscode_bundles_probed() -> list:
    """VS Code-family app bundles found on disk this run."""
    return sorted(_vscode_bundles_found)


def npm_prefix_state() -> str:
    """Whether ``npm prefix -g`` answered this run: resolved, unresolved, or not_probed.

    An npm-global CLI is found under that prefix, so a scan whose PATH lacks npm
    never looks where the tool actually is — indistinguishable, until now, from
    looking and finding nothing.
    """
    return _npm_prefix_state


def reset_sentry_run_state() -> None:
    """Reset the per-run Sentry dedup / circuit-breaker state."""
    global _sentry_event_count, _sentry_consecutive_fails, _sentry_dead_this_run
    global _glitchtip_consecutive_fails
    _sentry_sent_signatures.clear()
    _sentry_event_count = 0
    _sentry_consecutive_fails = 0
    _sentry_dead_this_run = False
    _glitchtip_consecutive_fails = 0
    _rejected_binaries.clear()
    _vscode_bundles_found.clear()
    _cowork_probes.clear()
    _copilot_xcode_probes.clear()
    _copilot_app_probes.clear()
    _vs_probes.clear()
    _login_shell_cache.clear()
    _safe_helper_cache.clear()
    reset_vscode_registry_state()
    global _sentry_run_context
    _sentry_run_context = {}
    global _npm_prefix_state, _npm_prefix_cached
    _npm_prefix_state = "not_probed"
    _npm_prefix_cached = _NPM_PREFIX_UNSET


def _ip_is_loopback(host: str) -> bool:
    """True when ``host`` is a loopback IP literal (IPv4 incl. shorthand, ::1, IPv4-mapped)."""
    try:
        return socket.inet_aton(host)[0] == 127
    except OSError:
        pass
    try:
        packed = socket.inet_pton(socket.AF_INET6, host)
    except (OSError, AttributeError):
        return False
    if packed == b"\x00" * 15 + b"\x01":
        return True
    if packed[:12] == b"\x00" * 10 + b"\xff\xff":
        return packed[12] == 127
    return False


def _event_domain_is_loopback(domain: str) -> bool:
    """True when ``domain``'s host is loopback. Plain string parsing, no urllib (Zscaler)."""
    if not domain:
        return False
    host = domain.strip().lower()
    if "://" in host:
        host = host.split("://", 1)[1]
    host = host.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if "@" in host:
        host = host.rsplit("@", 1)[1]
    if host.startswith("["):
        host = host[1:].split("]", 1)[0]
    elif host.count(":") <= 1:
        host = host.split(":", 1)[0]
    if host == "localhost" or host.endswith(".localhost") or host == "0.0.0.0":
        return True
    return _ip_is_loopback(host)


def _is_ci_or_local_event(ctx: Dict) -> bool:
    """True for CI/local-run events (loopback report domain). Never raises; defaults False."""
    try:
        return _event_domain_is_loopback(str(ctx.get("domain") or ""))
    except Exception:
        return False


def _post_sentry_event(dsn: Dict[str, str], payload_path: str, timeout: int) -> bool:
    """POST an event file to a Sentry-compatible store endpoint. True when curl exits 0."""
    sentry_auth = f"Sentry sentry_version=7, sentry_key={dsn['key']}, sentry_client=ai-tools-discovery/1.0.0"
    result = subprocess.run(
        [
            "curl", "-s", "-o", "/dev/null",
            "-w", "%{http_code}",
            "-X", "POST",
            "-H", "Content-Type: application/json",
            "-H", f"X-Sentry-Auth: {sentry_auth}",
            "-d", f"@{payload_path}",
            "--max-time", str(timeout),
            dsn["store_url"],
        ],
        capture_output=True,
        text=True,
        timeout=timeout + 1,
    )
    sent_ok = (result.returncode == 0)
    if sent_ok:
        logger.debug(f"Sentry event sent to {dsn['store_url']} ({result.stdout.strip()})")
    return sent_ok


_AGENT_PACKAGE_DIR = "coding_discovery_tools/"


def _frame_location(filename: str) -> str:
    """The frame's path inside the agent package, without the per-scan temp folder."""
    path = filename.replace("\\", "/")
    if _AGENT_PACKAGE_DIR in path:
        return path.rsplit(_AGENT_PACKAGE_DIR, 1)[1]
    return path.rsplit("/", 1)[-1]


def _grouping_fingerprint(payload: Dict) -> Optional[List[str]]:
    """Group by error type and code path, since GlitchTip would otherwise split on the temp folder."""
    exception = payload["exception"]["values"][-1]
    frames = exception["stacktrace"]["frames"]
    # Python 3.12 inlines comprehensions, so <listcomp>-style frames would split the same bug by version.
    named_frames = [frame for frame in frames if not str(frame.get("function", "")).startswith("<")]
    agent_frames = [
        frame for frame in named_frames if _AGENT_PACKAGE_DIR in str(frame.get("filename", "")).replace("\\", "/")
    ]
    chosen_frames = agent_frames or named_frames[-1:] or frames[-1:]
    if not chosen_frames:
        return None
    fingerprint = [str(exception["type"])]
    fingerprint += [f"{_frame_location(str(frame['filename']))}:{frame['function']}" for frame in chosen_frames[-10:]]
    http_code = payload["extra"].get("http_code")
    if http_code:
        fingerprint.append(f"HTTP {http_code}")
    curl_exit_code = payload["extra"].get("curl_exit_code")
    if curl_exit_code:
        fingerprint.append(f"curl exit {curl_exit_code}")
    return fingerprint


def _copy_event_to_glitchtip(payload: Dict, timeout: int, priority: bool) -> None:
    """Send the event to GlitchTip with a grouping fingerprint. Never raises or touches the Sentry breaker."""
    global _glitchtip_consecutive_fails
    try:
        dsn = _parse_sentry_dsn(_GLITCHTIP_DSN) if _GLITCHTIP_DSN else None
        if not dsn or timeout < 1:
            return
        if _glitchtip_consecutive_fails >= _SENTRY_BREAKER_THRESHOLD and not priority:
            return
        try:
            fingerprint = _grouping_fingerprint(payload)
        except Exception as fingerprint_err:
            logger.debug(f"GlitchTip fingerprint failed; sending with default grouping: {fingerprint_err}")
            fingerprint = None
        glitchtip_payload = {**payload, "fingerprint": fingerprint} if fingerprint else payload
        sent_ok = False
        fd, payload_path = tempfile.mkstemp(prefix="ai-discovery-glitchtip-", suffix=".json")
        try:
            try:
                os.write(fd, json.dumps(glitchtip_payload).encode("utf-8"))
            finally:
                os.close(fd)
            sent_ok = _post_sentry_event(dsn, payload_path, timeout)
        finally:
            _glitchtip_consecutive_fails = 0 if sent_ok else _glitchtip_consecutive_fails + 1
            try:
                os.unlink(payload_path)
            except OSError:
                pass
    except Exception as glitchtip_err:
        logger.debug(f"GlitchTip reporting failed: {glitchtip_err}")


def report_to_sentry(
    exception: Exception,
    context: Optional[Dict] = None,
    level: str = "error",
    priority: bool = False,
    max_seconds: Optional[float] = None,
) -> None:
    """Send an event to Sentry using the raw HTTP store endpoint.

    Args:
        exception: The exception to report.
        context: Extra tags/context (e.g. phase, tool_name, http_code).
        level: Sentry level -- "error" for crashes, "warning" for HTTP send failures.
        priority: Best-effort guarantee a terminal once-per-run diagnostic
            (e.g. the no_tools_found summary) is delivered. Bypasses both the
            per-run event cap AND the circuit breaker so earlier transient
            per-tool send failures can't silently skip it -- it still gets ONE
            attempt at the end of the run (bounded: at most one ~4s curl per destination). Dedup
            is still honored (no spam). Reserve for a single terminal event/run.
    """
    try:
        if getattr(_sentry_thread_state, "silenced", False):
            return
        dsn = _parse_sentry_dsn(_SENTRY_DSN)
        if not dsn:
            logger.debug("Sentry reporting skipped (no valid DSN configured)")
            return

        # Run context first: a per-call key (phase, tool_name) always wins.
        ctx = {**_sentry_run_context, **(context or {})}

        if _is_ci_or_local_event(ctx):
            logger.debug("Sentry reporting skipped (CI/local run)")
            return

        global _sentry_event_count, _sentry_consecutive_fails, _sentry_dead_this_run
        # Circuit breaker: once the transport looks dead, stop calling Sentry for the
        # rest of the run so a blocked endpoint can't add its timeout to every failure.
        # priority events bypass it for ONE bounded attempt so a transient mid-scan
        # outage doesn't silently drop the terminal diagnostic.
        if _sentry_dead_this_run and not priority:
            return
        # Declined before anything is spent: a skip must not record the signature,
        # charge the per-run cap, or count against the breaker as a transport fault.
        event_timeout = SENTRY_EVENT_TIMEOUT_SECONDS
        if max_seconds is not None:
            event_timeout = int(min(event_timeout, max_seconds))
            if event_timeout < 1:
                logger.debug("Sentry event skipped: no time left in the run's budget")
                return
        # Collapse duplicate events and hard-cap the synchronous curls per run.
        # priority events skip the count cap + breaker (but never dedup) so a
        # terminal once-per-run diagnostic isn't starved by earlier per-tool errors.
        signature = (type(exception).__name__, ctx.get("phase"),
                     ctx.get("tool_name"), ctx.get("scan_event"))
        if signature in _sentry_sent_signatures:
            return
        if not priority and _sentry_event_count >= _SENTRY_MAX_EVENTS_PER_RUN:
            return
        _sentry_sent_signatures.add(signature)
        _sentry_event_count += 1

        tags = {
            "os": platform.system(),
            "hostname": platform.node(),
            **{k: str(ctx[k]) for k in _SENTRY_TAG_KEYS if k in ctx},
        }

        payload = {
            "event_id": os.urandom(16).hex(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": level,
            "platform": "python",
            "environment": _SENTRY_ENV,
            "sdk": {"name": "ai-tools-discovery", "version": "1.0.0"},
            "tags": tags,
            "exception": {
                "values": [
                    {
                        "type": type(exception).__name__,
                        "value": str(exception),
                        "stacktrace": {"frames": _extract_frames(exception)},
                    }
                ]
            },
            "extra": ctx,
        }

        fd, tmp_path = tempfile.mkstemp(prefix="ai-discovery-sentry-", suffix=".json")
        sent_ok = False
        try:
            try:
                os.write(fd, json.dumps(payload).encode("utf-8"))
            finally:
                os.close(fd)
            post_started = time.monotonic()
            try:
                sent_ok = _post_sentry_event(dsn, tmp_path, event_timeout)
            finally:
                glitchtip_timeout = event_timeout if max_seconds is None else int(
                    min(event_timeout, max_seconds - (time.monotonic() - post_started)))
                _copy_event_to_glitchtip(payload, glitchtip_timeout, priority)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            # Trip the breaker on any transport failure (non-zero curl, timeout, or a
            # raised exception that is about to propagate to the outer handler) so a
            # blackholed endpoint stops being retried after a few attempts.
            if sent_ok:
                _sentry_consecutive_fails = 0
            else:
                _sentry_consecutive_fails += 1
                if _sentry_consecutive_fails >= _SENTRY_BREAKER_THRESHOLD:
                    _sentry_dead_this_run = True
    except Exception as sentry_err:
        # Sentry failures must never crash the script
        logger.debug(f"Sentry reporting failed: {sentry_err}")


def _extract_frames(exception: Exception) -> List[Dict]:
    """Convert exception traceback into Sentry-style frame dicts."""
    if not exception.__traceback__:
        return []
    return [
        {
            "filename": frame.filename,
            "lineno": frame.lineno,
            "function": frame.name,
        }
        for frame in traceback.extract_tb(exception.__traceback__)
    ]


def send_discovery_metrics(
    backend_url: str,
    api_key: str,
    device_id: str,
    sentry_metrics: Dict[str, Any],
    run_id: Optional[str] = None,
    app_name: Optional[str] = None,
    deadline: Optional[float] = None,
) -> bool:
    """Fire-and-forget POST of client-side timing metrics to the backend.

    Piggybacks on /api/v1/ai-tools/report/ with ``tools=[]`` so the backend's
    ``emit_discovery_metrics`` runs. Short timeout, no retries — metrics
    failures must never crash or slow down the discovery run.
    """
    if not backend_url or not api_key:
        return False

    url = f"{normalize_url(backend_url)}/api/v1/ai-tools/report/"
    payload: Dict[str, Any] = {
        "device_discovery_id": device_id,
        "tools": [],
        "sentry_metrics": sentry_metrics,
    }
    if run_id:
        payload["run_id"] = run_id
    if app_name:
        payload["app_name"] = app_name

    # Write payload to a temp file and pass via -d @path to avoid OSError when
    # payload exceeds ARG_MAX (matches the mitigation in send_report_to_backend).
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="ai-discovery-metrics-", suffix=".json")
    except OSError as e:
        logger.debug(f"Discovery metrics tempfile failed: {e}")
        return False

    try:
        try:
            os.write(fd, json.dumps(payload).encode("utf-8"))
        finally:
            os.close(fd)

        # Immediately before the completed event: unbounded, a slow POST here
        # spends the run's last seconds and the manifest never goes.
        max_time = METRICS_TIMEOUT_SECONDS
        if deadline is not None:
            max_time = int(min(max_time, deadline - time.monotonic()))
            if max_time < 1:
                logger.debug("Discovery metrics skipped: out of run budget")
                return False
        result = subprocess.run(
            [
                "curl", "-s",
                "-X", "POST",
                "-H", f"Authorization: Bearer {api_key}",
                "-H", "Content-Type: application/json",
                "-H", "User-Agent: AI-Tools-Discovery/1.0",
                "-d", f"@{tmp_path}",
                "--max-time", str(max_time),
                "-w", "\n%{http_code}",
                url,
            ],
            capture_output=True,
            text=True,
            timeout=max_time + curl_kill_grace(deadline),
        )
        status = result.stdout.rsplit("\n", 1)[-1].strip()
        ok = result.returncode == 0 and status.isdigit() and status.startswith("2")
        if ok:
            logger.debug(f"Discovery metrics sent (HTTP {status})")
        else:
            logger.debug(
                f"Discovery metrics send failed: rc={result.returncode} "
                f"status={status!r} stderr={result.stderr.strip()!r}"
            )
        return ok
    except Exception as e:
        logger.debug(f"Discovery metrics send raised: {e}")
        return False
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
