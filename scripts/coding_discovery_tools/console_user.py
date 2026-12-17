import logging
import ntpath
import os
import platform
import shutil
import time
from typing import Optional, Tuple

from .constants import COMMAND_TIMEOUT
from .utils import (
    _real_user_or_none,
    _running_as_root,
    _windows_system_dir,
    get_audit_user,
    in_container,
    run_command,
)

logger = logging.getLogger(__name__)

CONSOLE_KIND = "console"
_WINDOWS_CONSOLE_USER_ARGS = [
    "-NoProfile", "-NonInteractive", "-Command",
    "(Get-CimInstance Win32_ComputerSystem).UserName",
]
_MACOS_STAT = "/usr/bin/stat"
_LINUX_TRUSTED_PATH = "/usr/bin:/bin"
_LINUX_LOOKUP_BUDGET_SECONDS = 10
_GRAPHICAL_OR_TTY = frozenset({"x11", "wayland", "mir", "tty"})


def _run_until(command: list, end: Optional[float]) -> Optional[str]:
    if end is None:
        return run_command(command, COMMAND_TIMEOUT)
    left = end - time.monotonic()
    return run_command(command, min(COMMAND_TIMEOUT, left)) if left > 0 else None


def _windows_console_user(deadline: Optional[float] = None) -> Optional[str]:
    system_dir = _windows_system_dir() or ntpath.join(
        os.environ.get("SystemRoot", "C:\\Windows"), "System32"
    )
    powershell = ntpath.join(system_dir, "WindowsPowerShell", "v1.0", "powershell.exe")
    return _run_until([powershell, *_WINDOWS_CONSOLE_USER_ARGS], deadline)


def _macos_console_user(deadline: Optional[float] = None) -> Optional[str]:
    name = _run_until([_MACOS_STAT, "-f", "%Su", "/dev/console"], deadline)
    return None if name == "loginwindow" else name


def _linux_console_user(deadline: Optional[float] = None) -> Optional[str]:
    loginctl = None if in_container() else shutil.which("loginctl", path=_LINUX_TRUSTED_PATH)
    if not loginctl:
        return None
    end = time.monotonic() + _LINUX_LOOKUP_BUDGET_SECONDS
    if deadline is not None:
        end = min(end, deadline)

    def session_property(session_id: str, key: str) -> Optional[str]:
        return _run_until([loginctl, "show-session", session_id, "-p", key, "--value"], end)

    for line in (_run_until([loginctl, "list-sessions", "--no-legend"], end) or "").splitlines():
        if end - time.monotonic() <= 0:
            return None
        parts = line.split()
        if len(parts) < 3:
            continue
        session_id, name = parts[0], _real_user_or_none(parts[2])
        if name and (
            session_property(session_id, "Active") == "yes"
            and session_property(session_id, "Remote") == "no"
            and session_property(session_id, "Type") in _GRAPHICAL_OR_TTY
        ):
            return name
    return None


_LOOKUPS = {
    "Windows": _windows_console_user,
    "Darwin": _macos_console_user,
    "Linux": _linux_console_user,
}


def get_console_user(deadline: Optional[float] = None) -> Optional[str]:
    try:
        lookup = _LOOKUPS.get(platform.system())
        raw = lookup(deadline) if lookup else None
        return _real_user_or_none(raw) if raw else None
    except Exception as e:
        logger.debug(f"Console user lookup failed: {e}")
        return None


def resolve_system_user(deadline: Optional[float] = None) -> Tuple[Optional[str], Optional[str]]:
    runner = None
    try:
        runner = get_audit_user()
        if _running_as_root():
            console = get_console_user(deadline)
            return (console, CONSOLE_KIND) if console else (None, None)
    except Exception as e:
        logger.debug(f"System user resolution failed: {e}")
    return runner, None
