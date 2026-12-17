import logging
import platform
import time
from typing import Optional, Tuple

from .constants import COMMAND_TIMEOUT
from .utils import (
    _real_user_or_none,
    _running_as_root,
    get_audit_user,
    in_container,
    run_command,
)

logger = logging.getLogger(__name__)

CONSOLE_KIND = "console"
_WINDOWS_CONSOLE_USER_CMD = [
    "powershell", "-NoProfile", "-NonInteractive", "-Command",
    "(Get-CimInstance Win32_ComputerSystem).UserName",
]
_LOGINCTL_SESSIONS = ["loginctl", "list-sessions", "--no-legend"]
_LINUX_LOOKUP_BUDGET_SECONDS = 10
_GRAPHICAL_OR_TTY = frozenset({"x11", "wayland", "mir", "tty"})


def _windows_console_user() -> Optional[str]:
    return run_command(_WINDOWS_CONSOLE_USER_CMD, COMMAND_TIMEOUT)


def _macos_console_user() -> Optional[str]:
    name = run_command(["stat", "-f", "%Su", "/dev/console"], COMMAND_TIMEOUT)
    return None if name == "loginwindow" else name


def _linux_console_user() -> Optional[str]:
    if in_container():
        return None
    start = time.monotonic()

    def remaining() -> float:
        return _LINUX_LOOKUP_BUDGET_SECONDS - (time.monotonic() - start)

    def run(command: list) -> Optional[str]:
        left = remaining()
        return run_command(command, min(COMMAND_TIMEOUT, left)) if left > 0 else None

    def session_property(session_id: str, key: str) -> Optional[str]:
        return run(["loginctl", "show-session", session_id, "-p", key, "--value"])

    for line in (run(_LOGINCTL_SESSIONS) or "").splitlines():
        if remaining() <= 0:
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


def get_console_user() -> Optional[str]:
    try:
        lookup = _LOOKUPS.get(platform.system())
        raw = lookup() if lookup else None
        return _real_user_or_none(raw) if raw else None
    except Exception as e:
        logger.debug(f"Console user lookup failed: {e}")
        return None


def resolve_system_user() -> Tuple[Optional[str], Optional[str]]:
    runner = None
    try:
        runner = get_audit_user()
        if _running_as_root():
            console = get_console_user()
            return (console, CONSOLE_KIND) if console else (None, None)
    except Exception as e:
        logger.debug(f"System user resolution failed: {e}")
    return runner, None
