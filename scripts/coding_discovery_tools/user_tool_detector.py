"""
User-specific tool detection module.

This module handles detection of tools that are installed per-user, checking
user-specific paths like ~/.nvm, ~/.bun, and user configuration directories.
"""

import json
import logging
import os
import platform
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .agent_host_identity import (
    PRODUCT_GROK,
    agent_command_product,
    find_grok_cli_binary_for_user,
    version_from_agent_host_link,
)
from .claude_cowork_skills_helpers import COWORK_SESSIONS_DIR
from .coding_tool_base import BaseToolDetector
from .constants import MAX_CONFIG_FILE_SIZE, VERSION_TIMEOUT
from .macos_extraction_helpers import is_running_as_root
from .utils import (
    install_from_lookup,
    _is_own_passwd_home,
    _is_scanning_users_own_home,
    _read_own_regular_file,
    claude_code_sessions_recent,
    cowork_sessions_recent,
    dir_state,
    fail_if_anomalous,
    extract_version_number,
    machine_global_binary_owned_by_user,
    record_cowork_probe,
    resolve_npm_global_tool_bin,
    run_command,
    user_login_shell_tool_path,
    windows_node_manager_shims,
    windows_program_files_roots,
)
from .vscode_extension_helpers import (
    VSCODE_EDITOR_KEYS,
    extensions_dir_for_editor,
    find_extension_in_editor,
)

logger = logging.getLogger(__name__)

#: Every detector here is handed a home to scan, which under a root/MDM scan is
#: someone else's. ``os.environ`` then describes the scanner, so a variable like
#: ``GROK_HOME`` would re-target one user's verdict with another user's setting;
#: paths for a scanned home stay home-relative. Same rule as
#: ``cursor_cli_install_roots`` and ``LOCALAPPDATA``.
_NO_ENV: Dict[str, str] = {}

# Junie CLI version directories look like "1.4.2" / "v2025.1".
_JUNIE_VERSION_DIR = re.compile(r"^v?\d+(?:\.\d+)*$")


def detect_tool_for_user(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """
    Detect a specific tool for a user by checking their paths directly.

    This function handles user-specific tool installations that may not be
    in the system PATH, such as:
    - npm/nvm installations in ~/.nvm/versions
    - Bun global binaries in ~/.bun/bin
    - User configuration directories like ~/.claude, ~/.gemini

    Args:
        detector: Tool detector instance
        user_home: Path to the user's home directory

    Returns:
        Tool info dict with keys: name, version, install_path
        Returns None if tool is not found
    """
    detector.user_home = user_home

    tool_name = detector.tool_name.lower()

    # User-specific tools - check user's home directory paths
    # Priority: npm (via nvm) installs, then Bun fallback
    
    # Claude Code detection
    if tool_name == "claude code":
        return _detect_claude_code(detector, user_home)
    
    # Extension-based tools (Roo Code, Cline, Kilo Code)
    elif tool_name in ["roo code", "cline", "kilocode", "kilo code"]:
        return _detect_extension_tool(detector, user_home, tool_name)
    
    # Codex detection
    elif tool_name == "codex":
        return _detect_codex(detector, user_home)
    
    # OpenCode detection
    elif tool_name == "opencode":
        return _detect_opencode(detector, user_home)
    
    # Gemini CLI detection
    elif tool_name == "gemini cli":
        return _detect_gemini_cli(detector, user_home)

    # Cursor CLI detection
    elif tool_name == "cursor cli":
        return _detect_cursor_cli(detector, user_home)

    # Grok CLI detection -- the Cursor CLI's next channel, under its own root
    elif tool_name == "grok cli":
        return _detect_grok_cli(detector, user_home)

    # Claude Cowork detection
    elif tool_name == "claude cowork":
        return _detect_claude_cowork(detector, user_home)

    # Xcode coding intelligence detection
    elif tool_name == "xcode coding intelligence":
        return _detect_xcode(detector, user_home)

    # GitHub Copilot for Xcode detection
    elif tool_name == "github copilot (xcode)":
        return _detect_copilot_xcode(detector, user_home)

    # Junie detection
    elif tool_name == "junie":
        return _detect_junie(detector, user_home)

    # Default: Use detector's standard detection
    return detector.detect()


def _detect_claude_code(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Claude Code installation for a user.

    Gates on the claude binary, not the ~/.claude config directory. The config
    directory survives uninstall (residue), so detecting on it produces false
    positives. ~/.claude remains available to the rules/MCP extractor, which only
    runs once the tool is detected here.

    When no binary resolves, falls back to the session files under
    ``~/.claude/projects``. Those are written by Claude Code when it runs, unlike the
    config dir, so they carry none of the residue problem above.
    """
    claude_bin = find_claude_binary_for_user(user_home)
    if claude_bin:
        return {
            "name": detector.tool_name,
            "version": detector.get_version(claude_bin),
            "install_path": claude_bin
        }

    # Last resort: the session files Claude Code writes prove it ran under an install
    # path we do not probe. Reporting nothing marks a live install absent, and absent
    # is prunable.
    claude_dir = user_home / ".claude"
    if claude_code_sessions_recent(claude_dir):
        return {
            "name": detector.tool_name,
            "version": "unknown",
            "install_path": str(claude_dir),
        }

    return None


def _detect_extension_tool(
    detector: BaseToolDetector,
    user_home: Path,
    tool_name: str
) -> Optional[Dict]:
    """
    Detect extension-based tools (Roo Code, Cline, Kilo Code).

    Delegates to the detector's detect() method to get properly formatted results
    like "Roo Code (Cursor)", "Roo Code (VS Code)", etc.
    """
    return detector.detect()


def _npm_cli_version(path: Path, npm_package: str, user_home: Path) -> Optional[str]:
    """Version of the install at ``path``, read from its npm ``package.json``.

    The binary is never executed: it sits in a user-writable directory and the
    scan runs as root/SYSTEM. The metadata is read through
    ``_read_own_regular_file``, which binds its regular-file, redirect and size
    checks to the opened fd, so the scanned user cannot swap the path underneath.
    """
    bin_dir = path.parent
    candidates = [
        bin_dir / "node_modules" / npm_package / "package.json",
        bin_dir.parent / "lib" / "node_modules" / npm_package / "package.json",
    ]
    for package_json in candidates:
        raw = _read_own_regular_file(package_json, user_home, MAX_CONFIG_FILE_SIZE)
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        version = data.get("version") if isinstance(data, dict) else None
        if isinstance(version, str):
            return version
    logger.debug(f"No readable {npm_package} package.json beside {path}")
    return None



def _detect_npm_global_cli(detector: BaseToolDetector, user_home: Path, tool: str,
                           npm_package: str) -> Optional[Dict]:
    """Resolve an npm-distributed CLI under ``user_home``: nvm, the per-OS global
    locations, then Bun. ``detector.detect()`` resolves the SCANNER's PATH, so it
    is skipped when root (mirrors ``_detect_gemini_cli``)."""
    def found(path) -> Dict:
        return {
            "name": detector.tool_name,
            "version": _npm_cli_version(Path(path), npm_package, user_home) or "Unknown",
            "install_path": str(path),
        }

    is_root = is_running_as_root()

    nvm_node = user_home / ".nvm" / "versions" / "node"
    try:
        version_dirs = sorted(nvm_node.iterdir()) if nvm_node.exists() else []
    except (PermissionError, OSError):
        version_dirs = []
    for version_dir in version_dirs:
        candidate = version_dir / "bin" / tool
        try:
            if candidate.exists():
                return found(candidate)
        except OSError:
            continue

    if platform.system() == "Windows":
        npm_dir = user_home / "AppData" / "Roaming" / "npm"
        candidates = [
            npm_dir / f"{tool}.cmd",
            npm_dir / f"{tool}.ps1",
            npm_dir / tool,
            user_home / ".bun" / "bin" / f"{tool}.exe",
            *windows_node_manager_shims(user_home, tool),
        ]
        for candidate in candidates:
            try:
                if candidate.exists():
                    return found(candidate)
            except OSError:
                continue
    else:
        machine_global = [Path(f"/opt/homebrew/bin/{tool}"), Path(f"/usr/local/bin/{tool}")]
        user_relative = [
            user_home / ".local" / "bin" / tool,
            user_home / ".npm-global" / "bin" / tool,
        ]
        for candidate in machine_global + user_relative:
            try:
                if candidate.exists() and os.access(str(candidate), os.X_OK):
                    if is_root and candidate in machine_global \
                            and not machine_global_binary_owned_by_user(candidate, user_home):
                        continue
                    return found(candidate)
            except OSError:
                continue

        npm_resolved = resolve_npm_global_tool_bin(tool, user_home, is_root)
        if npm_resolved:
            return found(npm_resolved)

        bun_bin = user_home / ".bun" / "bin" / tool
        try:
            if bun_bin.exists():
                return found(bun_bin)
        except OSError:
            pass

    if is_root:
        return None
    return detector.detect()


def _detect_codex(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Codex installation for a user."""
    return _detect_npm_global_cli(detector, user_home, "codex", "@openai/codex")


def _detect_opencode(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect OpenCode installation for a user.

    npm/nvm/bun globals first; then the detector's own PATH-free resolution
    (curl installer ``~/.opencode/bin``, ``~/.bun/bin``, the desktop app bundle),
    which the npm helper does not know about. ``detector.detect()`` itself is
    still skipped: it resolves the SCANNER's PATH under root.
    """
    result = _detect_npm_global_cli(detector, user_home, "opencode", "opencode-ai")
    if result is not None:
        return result
    # Only detectors that implement the PATH-free resolver (macOS/Linux); the
    # isinstance check keeps duck-typed test doubles from short-circuiting here.
    if not isinstance(detector, BaseToolDetector) \
            or not callable(getattr(type(detector), "detect_user_install", None)):
        return None
    detector.user_home = user_home
    return detector.detect_user_install()


def _detect_gemini_cli(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Gemini CLI installation for a user.

    Gates on the gemini binary, not the ~/.gemini config directory. The config
    directory survives uninstall (residue), so detecting on it produces false
    positives. ~/.gemini remains available to the rules/MCP extractor, which only
    runs once the tool is detected here.
    """
    # Check user's .nvm versions for gemini (npm installs - most common)
    # npm creates symlinks with hash suffixes like .gemini-lUK4BXcM
    nvm_versions = user_home / ".nvm" / "versions" / "node"
    try:
        nvm_present = nvm_versions.exists()
    except OSError:
        nvm_present = False
    if nvm_present:
        try:
            for version_dir in nvm_versions.iterdir():
                if not version_dir.is_dir():
                    continue
                    
                bin_dir = version_dir / "bin"
                if not bin_dir.exists():
                    continue
                
                # Look for gemini binary (could be 'gemini' or '.gemini-*' symlink)
                for bin_file in bin_dir.iterdir():
                    if not (bin_file.name.startswith("gemini") or bin_file.name.startswith(".gemini")):
                        continue
                    
                    # Verify it points to gemini-cli package
                    is_gemini = False
                    if bin_file.is_symlink():
                        target = bin_file.readlink()
                        if "gemini-cli" in str(target).lower():
                            is_gemini = True
                    elif "gemini" in bin_file.name.lower():
                        is_gemini = True
                    
                    if is_gemini:
                        version = detector.get_version()
                        return {
                            "name": detector.tool_name,
                            "version": version or "Unknown",
                            "install_path": str(bin_file)
                        }
        except (PermissionError, OSError):
            pass

    if platform.system() == "Windows":
        # Windows npm installs drop shims into %APPDATA%\npm (no POSIX X_OK
        # semantics, so gate on existence like the Claude Windows branch and
        # the Bun fallback below). Mirrors how Claude has a Windows branch.
        npm_dir = user_home / "AppData" / "Roaming" / "npm"
        windows_candidates = [
            npm_dir / "gemini.cmd",
            npm_dir / "gemini.ps1",
            npm_dir / "gemini",
        ]
        for candidate in windows_candidates:
            try:
                if candidate.exists():
                    return {
                        "name": detector.tool_name,
                        "version": detector.get_version() or "Unknown",
                        "install_path": str(candidate)
                    }
            except OSError:
                continue
    else:
        # Check common user binary locations the nvm/bun scans miss.
        # ~/.local/bin and the npm-global prefix are user_home-relative (always
        # safe). Homebrew and /usr/local are MACHINE-GLOBAL — they are ALWAYS
        # probed, but under a root/MDM multi-user scan each is owner-attributed
        # so one user's Homebrew install isn't fanned out to every user (the
        # 93b5fc2 cross-user FP); a root-owned system-wide binary attributes to
        # each scanned user. User_home-relative candidates are path-scoped and
        # always pass (no owner check).
        machine_global = [
            Path("/opt/homebrew/bin/gemini"),
            Path("/usr/local/bin/gemini"),
        ]
        user_relative = [
            user_home / ".local" / "bin" / "gemini",
            user_home / ".npm-global" / "bin" / "gemini",
        ]
        is_root = is_running_as_root()
        for candidate in machine_global + user_relative:
            try:
                if candidate.exists() and os.access(str(candidate), os.X_OK):
                    if is_root and candidate in machine_global \
                            and not machine_global_binary_owned_by_user(candidate, user_home):
                        continue
                    return {
                        "name": detector.tool_name,
                        "version": detector.get_version() or "Unknown",
                        "install_path": str(candidate)
                    }
            except OSError:
                continue

        # Resolve the npm global prefix (Homebrew node / nvm / pnpm vary) and
        # probe ``<prefix>/bin/gemini`` plus pnpm/nvm fallbacks. The dynamic
        # ``npm prefix -g`` probe is root-guarded inside the helper (it resolves
        # the SCANNER's prefix, not the user's — the 93b5fc2 cross-user FP class).
        npm_resolved = resolve_npm_global_tool_bin("gemini", user_home, is_running_as_root())
        if npm_resolved:
            return {
                "name": detector.tool_name,
                "version": detector.get_version() or "Unknown",
                "install_path": npm_resolved
            }

    # Fallback: Check Bun global binaries
    bun_bin = user_home / ".bun" / "bin" / "gemini"
    try:
        bun_present = bun_bin.exists()
    except OSError:
        bun_present = False
    if bun_present:
        return {
            "name": detector.tool_name,
            "version": detector.get_version(),
            "install_path": str(bun_bin)
        }
    
    # Final fallback: detector.detect() resolves `which gemini` against the
    # SCANNER's PATH, not user_home. Under a root/MDM multi-user scan that would
    # mis-attribute the scanner's gemini to a user who has only residue, so skip
    # it when root — the explicit user_home candidates above already cover real
    # installs (mirrors the Claude find_claude_binary_for_user root guard).
    if is_running_as_root():
        return None
    return detector.detect()


def _detect_cursor_cli(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Cursor CLI (``cursor-agent``) installation for a user.

    Gates on the binary, not ``~/.cursor/cli-config.json`` — the Cursor IDE also
    writes ``~/.cursor`` and it survives a CLI uninstall, so gating on it produced
    false positives.

    Finding the binary is not enough to name the product. ``cursor-agent update
    --channel grok`` repoints ``cursor-agent`` and ``agent`` at the Grok CLI's
    agent host and keeps both names, so a switched install answers every probe
    below; reported as a Cursor CLI, it would carry a version read out of the
    other product. Where the binary really lives is what decides.
    """
    cursor_agent_bin = find_cursor_agent_binary_for_user(user_home)
    # Which roots exist is what the environment describes, so it is read on a
    # self-scan however privileged the process is -- the same gate the config
    # reader uses, so the two cannot disagree about where the install lives.
    environ = None if _is_own_passwd_home(user_home) else _NO_ENV
    if cursor_agent_bin and agent_command_product(cursor_agent_bin, user_home, environ) == PRODUCT_GROK:
        logger.debug(f"{cursor_agent_bin} runs the Grok CLI, not the Cursor CLI")
        return None
    if cursor_agent_bin:
        return {
            "name": detector.tool_name,
            # Probe the resolved binary directly: get_version() with no arg runs
            # against the scanner's PATH, which under a root/MDM scan lacks the
            # user's cursor-agent -> "Unknown" for every user.
            "version": detector.get_version(cursor_agent_bin) or "Unknown",
            "install_path": cursor_agent_bin
        }

    return None


def _detect_grok_cli(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect the Grok CLI for a user, however it got there.

    Two install shapes reach the same agent host: a Cursor CLI that ran
    ``update --channel grok``, and a fresh ``x.ai/cli/install.sh``. Candidates
    are confirmed by where they point rather than by name, so an unswitched
    Cursor CLI sharing those names is not picked up here.

    Scanning your own home and scanning someone else's are different problems,
    so they get different rules -- the same split the Claude Code path here makes.
    Handed another user's home by a privileged scan, ``$GROK_HOME`` names the
    scanner's root rather than the scanned user's, and executing what that user
    put in their home would run it with the scanner's privileges, which
    ``safe_exec_argv`` cannot refuse on Windows for want of a cheap ownership
    check there. Reading the environment and running the binary therefore gate
    differently: the environment describes this account whether or not the
    process is privileged, while the run is refused the moment it is.

    So a cross-user scan reads the version from the agent host's filename and
    stops. Only a fresh ``install.sh`` shape has no version in its name, and
    there it reports an unknown version rather than being run.
    """
    own_home = _is_scanning_users_own_home(user_home)
    environ = None if _is_own_passwd_home(user_home) else _NO_ENV
    binary = find_grok_cli_binary_for_user(user_home, environ)
    if not binary:
        # The switch repoints whatever path the Cursor CLI already occupied, and
        # that need not be one of the names above -- an npm, bun or shim install
        # keeps its own. ``_detect_cursor_cli`` stops reporting such a path once
        # it resolves into the Grok home, so without this the device would leave
        # the inventory altogether rather than change which product it reports.
        # Whatever is suppressed there is reported here, so the two stay paired.
        switched = find_cursor_agent_binary_for_user(user_home)
        if switched and agent_command_product(switched, user_home, environ) == PRODUCT_GROK:
            binary = switched
    if not binary:
        return None
    version = version_from_agent_host_link(binary)
    if not version and own_home:
        version = detector.get_version(binary)
    return {
        "name": detector.tool_name,
        "version": version or "Unknown",
        "install_path": binary,
    }


def _cowork_app_install(detector: BaseToolDetector, user_home: Path) -> Tuple[bool, Optional[Path]]:
    """``(checked, app_install)``: checked is False when the install could not be looked for."""
    find_install_dir = getattr(detector, "_find_install_dir", None)
    if not callable(find_install_dir):
        record_cowork_probe("bundle", "no_probe")
        return False, None
    try:
        # Pass the scanned user's home so an admin/MDM multi-user scan probes
        # THIS user's per-user install dir, not the scanner's (Windows).
        return True, find_install_dir(user_home)
    except OSError as e:
        record_cowork_probe("bundle", "unreadable")
        fail_if_anomalous(user_home, str(e))
        return False, None


def cowork_from_desktop_presence(detector: BaseToolDetector, user_home: Path, data_dir: Path) -> Optional[Dict]:
    """Cowork row when the Claude Desktop rule holds: app installed and this user's ``data_dir`` exists."""
    data_state = dir_state(data_dir)
    record_cowork_probe("data_dir", data_state)
    if data_state == "unreadable":
        fail_if_anomalous(user_home, f"Claude data dir unreadable: {data_dir}")
        return None
    if data_state != "present":
        return None
    checked, app_install = _cowork_app_install(detector, user_home)
    if not checked or app_install is None:
        return None
    return {
        "name": detector.tool_name,
        "version": detector.get_version(app_install),
        "install_path": str(data_dir),
    }


def _detect_claude_cowork(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Claude Cowork installation for a user.

    Reported when the Claude Desktop presence rule holds (macOS and Windows; Linux
    has no Desktop row), or when the on-disk Cowork sessions tree exists AND a
    Claude Desktop install is present. The per-user Claude config tree (which holds
    the sessions dir) survives uninstall (anthropics/claude-code#25013), so gating
    on the sessions dir alone produced false positives. All three OSes AND-require
    an install dir resolved by the OS detector's ``_find_install_dir`` (keeping the
    install-dir candidate lists in the OS modules — one source of truth).

    When the bundle is somewhere we do not probe, a session the app wrote recently
    stands in for it, as the session files do for Claude Code.
    """
    system = platform.system()
    if system == "Darwin":
        sessions_dir = user_home / "Library" / "Application Support" / "Claude" / COWORK_SESSIONS_DIR
        has_desktop_rule = True
    elif system == "Linux":
        sessions_dir = user_home / ".config" / "Claude" / COWORK_SESSIONS_DIR
        has_desktop_rule = False
    else:
        sessions_dir = user_home / "AppData" / "Roaming" / "Claude" / COWORK_SESSIONS_DIR
        has_desktop_rule = True

    sessions_state = dir_state(sessions_dir)
    record_cowork_probe("sessions", sessions_state)
    if sessions_state == "unreadable":
        fail_if_anomalous(user_home, f"Cowork sessions dir unreadable: {sessions_dir}")
        return None
    if sessions_state != "present":
        return cowork_from_desktop_presence(detector, user_home, sessions_dir.parent) if has_desktop_rule else None

    checked, app_install = _cowork_app_install(detector, user_home)
    if not checked:
        return None
    if app_install is None:
        evidence = cowork_sessions_recent(user_home, sessions_dir)
        if evidence is None:
            # Evidence we could not read is unknown, which must not read as absent.
            fail_if_anomalous(user_home, f"Cowork session evidence unreadable under {sessions_dir}")
            return None
        if not evidence:
            return None
        return {
            "name": detector.tool_name,
            "version": "unknown",
            "install_path": str(sessions_dir),
        }

    return {
        "name": detector.tool_name,
        # Probe the resolved bundle: get_version() with no arg uses the scanner's home.
        "version": detector.get_version(app_install),
        "install_path": str(sessions_dir)
    }


def _detect_xcode(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Xcode coding intelligence for a user.

    The detector already scopes every probe to ``detector.user_home``, which the
    caller has set, so this only has to turn a denied read into the anomaly path
    instead of the clean absence that would permit a prune.
    """
    try:
        return detector.detect()
    except OSError as e:
        fail_if_anomalous(user_home, str(e))
        return None


def _detect_copilot_xcode(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect GitHub Copilot for Xcode for a user.

    The detector scopes every probe to ``detector.user_home``; this only turns a
    denied read into the anomaly path instead of a prunable absence.
    """
    try:
        return detector.detect()
    except OSError as e:
        fail_if_anomalous(user_home, str(e))
        return None


def junie_version_from_binary(binary_path: str) -> Optional[str]:
    """Read the Junie CLI version from its versioned install path.

    The CLI installs to ``~/.local/share/junie/versions/<version>/junie``; the
    ``~/.local/bin/junie`` shim is resolved first so a symlinked install also
    yields its version. None when the path carries no version-shaped component.
    """
    try:
        parts = Path(binary_path).resolve().parts
        version = parts[parts.index("versions") + 1]
    except (OSError, ValueError, IndexError):
        return None
    return version if _JUNIE_VERSION_DIR.match(version) else None


def _junie_version_from_config(user_home: Path) -> Optional[str]:
    """Read the Junie version from ``~/.junie/config.json`` (or settings.json).

    ``~/.junie`` is residue and must NOT gate detection, but once Junie is
    confirmed via the binary/plugin it is still the authoritative version source.
    Best-effort: any read/parse error yields None ("Unknown" downstream).
    """
    junie_dir = user_home / ".junie"
    for name in ("config.json", "settings.json"):
        config_file = junie_dir / name
        try:
            if not config_file.exists():
                continue
            with open(config_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("version"), str):
                return data["version"]
        except (json.JSONDecodeError, OSError, PermissionError) as e:
            logger.debug(f"Could not read Junie config file {config_file}: {e}")
            continue
    return None


def _detect_junie(detector: BaseToolDetector, user_home: Path) -> Optional[Dict]:
    """Detect Junie installation for a user.

    Gates on a real install signal — the Junie CLI **binary** OR the **Junie
    plugin** present in a JetBrains IDE — not on the ``~/.junie`` directory.
    ``~/.junie`` is a user-authored guidelines dir (AGENTS.md / config.json):
    it survives uninstall AND is created by usage rather than install, so
    gating on it produced false positives. ``~/.junie`` remains the version
    source and the rules/MCP extraction source.

    Every surface is emitted as its own row (mirroring Augment / GitHub Copilot),
    so a machine with both the CLI and the plugin reports both rather than hiding
    one. Surface enumeration is delegated to the OS detector's
    ``_detect_junie_for_user`` (keeps the OS-specific JetBrains detector choice in
    the OS module, mirroring the ``_find_install_dir`` delegation used for Claude
    Cowork).
    """
    per_user_detect = getattr(detector, "_detect_junie_for_user", None)
    if callable(per_user_detect):
        try:
            return per_user_detect(user_home) or None
        except (PermissionError, OSError) as e:
            logger.debug(f"Junie detection failed for {user_home}: {e}")
            return None

    junie_bin = find_junie_binary_for_user(user_home)
    if junie_bin:
        return {
            "name": detector.tool_name,
            "version": junie_version_from_binary(junie_bin)
            or _junie_version_from_config(user_home)
            or "Unknown",
            "install_path": junie_bin,
        }

    return None


def find_junie_binary_for_user(user_home: Path) -> Optional[str]:
    """Find the absolute path to the ``junie`` CLI binary for a specific user.

    Mirrors ``find_claude_binary_for_user``. Junie's CLI ships a shim at
    ``~/.local/bin/junie`` plus versioned builds under
    ``~/.local/share/junie/versions/<v>/junie``, and is also installable via
    Homebrew, Bun and npm-global. Machine-global candidates (Homebrew,
    /usr/local) are owner-attributed under a root/MDM scan so one user's install
    is not fanned out to every user (the 93b5fc2 cross-user FP class). Never
    raises.

    Args:
        user_home: Path to the user's home directory.

    Returns:
        Absolute path to the junie binary as a string, or None if not found.
    """
    if platform.system() == "Windows":
        # Existence-gated, not os.access(X_OK): on Windows X_OK is True for any
        # file, so it cannot distinguish a binary.
        npm_dir = user_home / "AppData" / "Roaming" / "npm"
        candidates = [
            user_home / ".local" / "bin" / "junie.exe",
            user_home / ".local" / "bin" / "junie",
            npm_dir / "junie.cmd",
            npm_dir / "junie.exe",
            user_home / ".bun" / "bin" / "junie.exe",
        ]
        for candidate in candidates:
            try:
                if candidate.exists():
                    return str(candidate)
            except (PermissionError, OSError):
                continue

        # Native installer keeps the real binary under a versioned subdir; pick
        # the newest version so a stale older build isn't reported.
        versions_dir = user_home / ".local" / "share" / "junie" / "versions"
        try:
            if versions_dir.exists():
                version_dirs = sorted(
                    (d for d in versions_dir.iterdir() if d.is_dir()),
                    key=_version_sort_key,
                    reverse=True,
                )
                for version_dir in version_dirs:
                    versioned = version_dir / "junie.exe"
                    try:
                        if versioned.exists():
                            return str(versioned)
                    except (PermissionError, OSError):
                        continue
        except (PermissionError, OSError) as e:
            logger.debug(f"Could not enumerate Windows junie versions: {e}")
        return None

    # POSIX (macOS / Linux).
    user_relative = [
        user_home / ".local" / "bin" / "junie",        # Official installer shim
        user_home / ".bun" / "bin" / "junie",          # Bun global install
        user_home / ".npm-global" / "bin" / "junie",   # npm global prefix
    ]
    # Homebrew and /usr/local are MACHINE-GLOBAL — always probed, but under a
    # root/MDM multi-user scan each is owner-attributed (the loop below) so one
    # user's install isn't fanned out to every user.
    machine_global = [
        Path("/opt/homebrew/bin/junie"),   # Apple Silicon Homebrew
        Path("/usr/local/bin/junie"),      # Intel Mac / manual install
    ]

    is_root = is_running_as_root()
    for candidate in machine_global + user_relative:
        try:
            if candidate.exists() and os.access(str(candidate), os.X_OK):
                if is_root and candidate in machine_global \
                        and not machine_global_binary_owned_by_user(candidate, user_home):
                    continue
                return str(candidate)
        except (PermissionError, OSError):
            continue

    # Versioned install dir: pick the newest version's junie.
    versions_dir = user_home / ".local" / "share" / "junie" / "versions"
    try:
        if versions_dir.exists():
            version_dirs = sorted(
                (d for d in versions_dir.iterdir() if d.is_dir()),
                key=_version_sort_key,
                reverse=True,
            )
            for version_dir in version_dirs:
                versioned = version_dir / "junie"
                try:
                    if versioned.exists() and os.access(str(versioned), os.X_OK):
                        return str(versioned)
                except (PermissionError, OSError):
                    continue
    except (PermissionError, OSError) as e:
        logger.debug(f"Could not enumerate junie versions: {e}")

    # npm-global prefix backstop. Root-guarded inside the helper: ``npm prefix
    # -g`` resolves the scanner's prefix, not the user's.
    npm_resolved = resolve_npm_global_tool_bin("junie", user_home, is_root)
    if npm_resolved:
        return npm_resolved

    # PATH backstop: non-root only — under root ``which`` resolves the scanner's
    # PATH, mis-attributing its junie to a user who has only residue.
    if not is_root:
        which_path = install_from_lookup(run_command(["which", "junie"], VERSION_TIMEOUT))
        if which_path:
            try:
                resolved = Path(which_path)
                if resolved.exists() and os.access(str(resolved), os.X_OK):
                    return str(resolved)
            except (PermissionError, OSError):
                pass

    login_shell_path = user_login_shell_tool_path("junie", user_home)
    if login_shell_path:
        return login_shell_path

    return None


CLAUDE_CODE_EXTENSION_ID = "anthropic.claude-code"
# Registry versions reach a glob pattern, so anchor as strictly as the nvm dir allowlist.
_EXTENSION_VERSION = re.compile(r"^\d+(?:\.\d+)*\Z")


def claude_vscode_extension_binaries(user_home: Path) -> List[Path]:
    """``claude`` binaries bundled inside the Claude Code VS Code extension.

    Gated on a live ``extensions.json`` entry so uninstalled residue cannot match.
    The install dir is globbed rather than taken from the registry entry, whose
    recorded location is a VS Code URI (``/c:/Users/...`` on Windows) and is
    user-writable while the binary it names gets executed.
    """
    exe = "claude.exe" if platform.system() == "Windows" else "claude"
    binaries: List[Path] = []
    for editor in VSCODE_EDITOR_KEYS:
        extensions_dir = extensions_dir_for_editor(user_home, editor)
        if extensions_dir is None:
            continue
        found = find_extension_in_editor(user_home, editor, CLAUDE_CODE_EXTENSION_ID)
        if not found:
            continue
        # Dir is <id>-<version>[-<platform>]; superseded version dirs linger, so the
        # live version from the registry picks the one actually in use.
        version = found[1] if found[1] and _EXTENSION_VERSION.match(found[1]) else None
        pattern = f"{CLAUDE_CODE_EXTENSION_ID}-{version}*" if version else f"{CLAUDE_CODE_EXTENSION_ID}-*"
        try:
            install_dirs = sorted(extensions_dir.glob(pattern), reverse=True)
        except (PermissionError, OSError, ValueError) as exc:
            logger.debug(f"Could not list {extensions_dir}: {exc}")
            continue
        binaries.extend(d / "resources" / "native-binary" / exe for d in install_dirs)
    return binaries


def claude_native_version_binaries(user_home: Path) -> List[Path]:
    """Native-install binaries under ``~/.local/share/claude/versions``, newest first.

    ``~/.local/bin/claude`` is a symlink into this directory, so a custom or
    broken launcher leaves the installed versions as the only way to find it.
    """
    versions = user_home / ".local" / "share" / "claude" / "versions"
    try:
        return sorted(
            (p for p in versions.iterdir() if p.is_file()),
            key=_version_sort_key,
            reverse=True,
        )
    except (PermissionError, OSError) as exc:
        logger.debug(f"Could not list {versions}: {exc}")
        return []


def find_claude_binary_for_user(user_home: Path) -> Optional[str]:
    """
    Find the absolute path to the claude binary for a specific user.

    On macOS/Linux: Homebrew (Apple Silicon and Intel), .local/bin, Bun,
    npm-global, yarn-global, nvm, and a ``which claude`` PATH backstop.
    On Windows: .local/bin, AppData npm (.cmd and bare), AppData Local Programs,
    Bun, and the Node managers (nvm-windows, Volta, pnpm).
    On both: the legacy ``migrate-installer`` target, the native versions dir,
    the VS Code extension's bundled CLI, and the npm global prefix.

    Args:
        user_home: Path to the user's home directory

    Returns:
        Absolute path to claude binary as string, or None if not found
    """
    machine_global: list = []
    if platform.system() == "Windows":
        candidates = [
            user_home / ".local" / "bin" / "claude.exe",
            user_home / "AppData" / "Roaming" / "npm" / "claude.cmd",
            user_home / "AppData" / "Roaming" / "npm" / "claude.exe",
            user_home / "AppData" / "Local" / "Programs" / "claude" / "claude.exe",
            # WinGet is a documented primary installer; it drops a shim into the
            # per-user Links dir (NOT under AppData\Local\Programs\claude).
            user_home / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "claude.exe",
            user_home / ".bun" / "bin" / "claude.exe",
            *windows_node_manager_shims(user_home, "claude"),
            user_home / ".claude" / "local" / "claude.exe",
            user_home / ".claude" / "local" / "node_modules" / ".bin" / "claude.cmd",
        ]
        # The enterprise installer's root, already named by the managed rules,
        # settings and MCP extractors. Probed after the per-user paths so a
        # user's own install still wins. Not machine_global: every profile can
        # run it, so it attributes to each scanned user.
        candidates += [
            root / "ClaudeCode" / "claude.exe" for root in windows_program_files_roots()
        ]
    else:
        user_relative = [
            user_home / ".local" / "bin" / "claude",   # Official installer
            user_home / ".bun" / "bin" / "claude",     # Bun global install
            user_home / ".npm-global" / "bin" / "claude",  # npm global prefix
            user_home / ".config" / "yarn" / "global"  # yarn global install
            / "node_modules" / ".bin" / "claude",
            user_home / ".claude" / "local" / "claude",  # legacy migrate-installer
            user_home / ".claude" / "local" / "node_modules" / ".bin" / "claude",
        ]
        # Homebrew, /usr/local and /usr/bin are MACHINE-GLOBAL — they are
        # ALWAYS probed, but under a root/MDM multi-user scan each is
        # owner-attributed (see the loop below) so one user's Homebrew install
        # isn't fanned out to every user (the 93b5fc2 cross-user FP); a
        # root-owned system-wide binary attributes to each scanned user.
        machine_global = [
            Path("/opt/homebrew/bin/claude"),      # Apple Silicon Homebrew
            Path("/usr/local/bin/claude"),         # Intel Mac / manual install
            Path("/usr/bin/claude"),               # apt/dnf system package
        ]
        candidates = machine_global + user_relative

    candidates += claude_native_version_binaries(user_home)
    candidates += claude_vscode_extension_binaries(user_home)

    is_root = is_running_as_root()
    for candidate in candidates:
        try:
            if candidate.exists():
                # Machine-global binaries under root are owner-attributed; a
                # candidate owned by a different user is skipped so it isn't
                # fanned out to every scanned user.
                if is_root and candidate in machine_global \
                        and not machine_global_binary_owned_by_user(candidate, user_home):
                    continue
                if os.access(str(candidate), os.X_OK):
                    return str(candidate)
                logger.debug(
                    f"Claude binary exists but not executable: {candidate}"
                )
        except (PermissionError, OSError):
            continue

    # Walk nvm versions directory for node-installed claude binaries
    nvm_node_dir = user_home / ".nvm" / "versions" / "node"
    try:
        if nvm_node_dir.exists():
            for version_dir in nvm_node_dir.iterdir():
                if not version_dir.is_dir():
                    continue
                nvm_candidate = version_dir / "bin" / "claude"
                try:
                    if nvm_candidate.exists():
                        if os.access(str(nvm_candidate), os.X_OK):
                            return str(nvm_candidate)
                        logger.debug(
                            f"Claude binary exists but not executable: {nvm_candidate}"
                        )
                except (PermissionError, OSError):
                    continue
    except (PermissionError, OSError):
        pass

    # POSIX-shaped (``<prefix>/bin/<tool>``); the Windows candidates cover it above.
    if platform.system() != "Windows":
        # Only the scanner's own home can trust scanner-derived lookups; the
        # helper already refuses root, so it subsumes the previous is_root gate.
        npm_resolved = resolve_npm_global_tool_bin(
            "claude", user_home, not _is_scanning_users_own_home(user_home)
        )
        if npm_resolved:
            return npm_resolved

    # PATH backstop: catch custom install prefixes the explicit list misses.
    # Gated on scanning the scanner's OWN home, not on being non-root: a
    # non-root scan still walks every home in /Users, and ``which`` resolves the
    # SCANNER's PATH, so for any other user it reports that user as owning the
    # scanner's install. The explicit candidate list above is comprehensive and
    # already user_home-relative. Skipped on Windows, where ``which`` is not a
    # command and the .exe/.cmd candidates already cover it.
    if _is_scanning_users_own_home(user_home) and platform.system() != "Windows":
        which_path = install_from_lookup(run_command(["which", "claude"], VERSION_TIMEOUT))
        if which_path:
            try:
                resolved = Path(which_path)
                if resolved.exists() and os.access(str(resolved), os.X_OK):
                    return str(resolved)
            except (PermissionError, OSError):
                pass

    login_shell_path = user_login_shell_tool_path("claude", user_home)
    if login_shell_path:
        return login_shell_path

    return None


def _version_sort_key(version_dir: Path):
    """Numeric (major, minor, patch) key for a "X.Y.Z" version name.

    A string sort would order "1.10.0" before "1.9.0" and report a stale version;
    malformed names yield () and sort earliest.
    """
    return tuple(int(p) for p in version_dir.name.split(".") if p.isdigit())


def find_cursor_agent_binary_for_user(user_home: Path) -> Optional[str]:
    """Find the absolute path to the ``cursor-agent`` binary for a user.

    Mirrors ``find_claude_binary_for_user``. Checks the per-user installer
    locations and versioned dirs, then npm-global and a PATH backstop — both
    root-guarded, since under a root/MDM scan they resolve the scanner's PATH,
    not ``user_home``'s, and would mis-attribute the install.

    Args:
        user_home: Path to the user's home directory.

    Returns:
        Absolute path to the ``cursor-agent`` binary as a string, or None.
    """
    if platform.system() == "Windows":
        # Existence-gated, not os.access(X_OK): on Windows X_OK is True for any
        # file, so it can't distinguish a binary.
        install_dir = user_home / "AppData" / "Local" / "cursor-agent"
        candidates = [
            # Native Windows installer drops these at the root of the install dir.
            install_dir / "cursor-agent.exe",
            install_dir / "cursor-agent.cmd",
            install_dir / "agent.exe",
            install_dir / "agent.cmd",
            # Git-Bash variant: the Unix installer run under MINGW64 drops an
            # extensionless symlink into ~/.local/bin.
            user_home / ".local" / "bin" / "cursor-agent",
            user_home / ".local" / "bin" / "cursor-agent.exe",
            user_home / "AppData" / "Roaming" / "npm" / "cursor-agent.cmd",
            user_home / "AppData" / "Roaming" / "npm" / "cursor-agent.exe",
            user_home / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links" / "cursor-agent.exe",
            user_home / ".bun" / "bin" / "cursor-agent.exe",
            *windows_node_manager_shims(user_home, "cursor-agent"),
        ]
        for candidate in candidates:
            try:
                if candidate.exists():
                    return str(candidate)
            except (PermissionError, OSError):
                continue

        # Native installer keeps the real binary under a versioned subdir; pick the
        # newest version so a stale older build isn't reported.
        versions_dir = install_dir / "versions"
        try:
            if versions_dir.exists():
                version_dirs = sorted(
                    (d for d in versions_dir.iterdir() if d.is_dir()),
                    key=_version_sort_key,
                    reverse=True,
                )
                for version_dir in version_dirs:
                    versioned = version_dir / "cursor-agent.exe"
                    try:
                        if versioned.exists():
                            return str(versioned)
                    except (PermissionError, OSError):
                        continue
        except (PermissionError, OSError) as e:
            logger.debug(f"Could not enumerate Windows cursor-agent versions: {e}")
        return None

    # POSIX (macOS / Linux). Older builds installed a bare ``agent`` shim.
    candidates = [
        user_home / ".local" / "bin" / "cursor-agent",
        user_home / ".local" / "bin" / "agent",
    ]
    for candidate in candidates:
        try:
            if candidate.exists() and os.access(str(candidate), os.X_OK):
                return str(candidate)
        except (PermissionError, OSError):
            continue

    # Versioned install dir: pick the newest version's cursor-agent.
    versions_dir = user_home / ".local" / "share" / "cursor-agent" / "versions"

    try:
        if versions_dir.exists():
            version_dirs = sorted(
                (d for d in versions_dir.iterdir() if d.is_dir()),
                key=_version_sort_key,
                reverse=True,
            )
            for version_dir in version_dirs:
                versioned = version_dir / "cursor-agent"
                try:
                    if versioned.exists() and os.access(str(versioned), os.X_OK):
                        return str(versioned)
                except (PermissionError, OSError):
                    continue
    except (PermissionError, OSError) as e:
        logger.debug(f"Could not enumerate cursor-agent versions: {e}")

    # npm-global prefix backstop. Root-guarded inside the helper: ``npm prefix -g``
    # resolves the scanner's prefix, not the user's.
    npm_resolved = resolve_npm_global_tool_bin(
        "cursor-agent", user_home, is_running_as_root()
    )
    if npm_resolved:
        return npm_resolved

    # PATH backstop: non-root only — under root ``which`` resolves the scanner's
    # PATH, mis-attributing its cursor-agent to a user who has only residue.
    if not is_running_as_root():
        which_path = install_from_lookup(run_command(["which", "cursor-agent"], VERSION_TIMEOUT))
        if which_path:
            try:
                resolved = Path(which_path)
                if resolved.exists() and os.access(str(resolved), os.X_OK):
                    return str(resolved)
            except (PermissionError, OSError):
                pass

    login_shell_path = user_login_shell_tool_path("cursor-agent", user_home)
    if login_shell_path:
        return login_shell_path

    return None
