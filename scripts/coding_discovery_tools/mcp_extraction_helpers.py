"""
Shared helper functions for MCP config extraction across all platforms.

These functions are used by both Cursor and Claude Code MCP extractors
on Windows and macOS to avoid code duplication.
"""

import datetime
import hashlib
import json
import logging
import ntpath
import os
import platform
import posixpath
import re
import shutil
import sqlite3
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from pathlib import Path
from typing import Any, List, Dict, Optional, Callable, Tuple, Union
from urllib.parse import unquote, urlsplit, urlunsplit

from .constants import MAX_SEARCH_DEPTH, is_link_back_into_drive, is_symlink_or_junction
from .mcp_script_hash import augment_script_fields
from .project_dir_index import dispatch_matches
from .vscode_extension_helpers import (
    extensions_dir_for_editor,
    find_extension_in_editor,
)
from .path_depth import relative_depth

logger = logging.getLogger(__name__)


def is_claude_plugins_path(path: Path) -> bool:
    """Check if a path is inside a .claude/plugins/ directory.

    Plugin catalog entries are already handled by _scan_plugin_cache_dir
    and must not be picked up again by the project-scope walker.
    """
    parts = path.parts
    return (".claude", "plugins") in zip(parts, parts[1:])


def is_home_dotdir_descendant(path: Path) -> bool:
    """True if `path` lives under a top-level hidden home dir of any user
    (e.g. ``/Users/alice/.codex/...``, ``/home/bob/.cursor/...``,
    ``C:\\Users\\carol\\.copilot\\...``).

    Only matches the canonical OS layouts (``Users``/``home`` immediately
    below the filesystem root) so non-standard mounts like
    ``/srv/home/<u>/.config`` aren't falsely treated as tool dirs.

    NOTE: this returns True whenever the home-level segment (the 4th path part,
    directly under ``/Users/<u>`` or ``/home/<u>``) is a hidden name — a hidden
    *dir* or a hidden *file*. So for a leaf FILE that may sit directly in a home
    dir — e.g. a project-scope ``~/.mcp.json`` whose project root is the home
    dir — pass its parent directory instead, otherwise the leaf dotfile is
    misclassified as a hidden tool dir and wrongly skipped.
    """
    parts = path.parts
    return (
        len(parts) >= 4
        and parts[1] in ("Users", "home")
        and parts[3].startswith(".")
    )


# ---------------------------------------------------------------------------
# MCP tool-list scanning
# ---------------------------------------------------------------------------
# Every call to transform_mcp_servers_to_array also connects to each MCP server
# and captures its tool list (name / title / description per tool). The scan
# result is attached as a `scan` field on each server entry — either:
#   { "tools": [...], "tool_count": N, "server_info": {...}, "error": null }
# or:
#   { "tools": null, "error": { "code", "details" } }

_SCAN_MAX_WORKERS = 4

# Module-level caches: OAuth tokens are fetched at most once per process,
# and scan results are memoized by (url, command, args) so multiple extractors
# finding the same server (e.g. Claude global + Cursor global) scan it once.
_OAUTH_INDEX_CACHE: Optional[Dict[str, Dict[str, Any]]] = None
_OAUTH_INDEX_BUILT = False
_SCAN_CACHE: Dict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = {}


def _read_claude_oauth_blob() -> Optional[Dict[str, Any]]:
    """Fetch the Claude Code credentials JSON blob.
      macOS: keychain service "Claude Code-credentials" (prompts on first access).
      Linux/Windows: ~/.claude/.credentials.json (plaintext, mode 0600)."""
    if platform.system() == "Darwin":
        try:
            result = subprocess.run(
                [
                    "security", "find-generic-password",
                    "-s", "Claude Code-credentials",
                    "-a", os.environ.get("USER", ""),
                    "-w",
                ],
                capture_output=True, text=True, timeout=30,
            )
        except Exception as exc:
            logger.debug("keychain read failed: %s", exc)
            return None
        if result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout.strip())
        except json.JSONDecodeError:
            return None

    candidates = [Path.home() / ".claude" / ".credentials.json"]
    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg_dir:
        candidates.insert(0, Path(cfg_dir) / ".credentials.json")
    for p in candidates:
        try:
            return json.loads(p.read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            continue
        except Exception:
            continue
    return None


def _normalize_oauth_url(url: str) -> str:
    """Lowercase scheme+host and strip trailing slash so config URLs that
    differ only in casing or trailing `/` map to the same OAuth entry."""
    from urllib.parse import urlsplit, urlunsplit
    try:
        s = urlsplit(url)
    except Exception:
        return url
    if not s.scheme or not s.netloc:
        return url
    path = (s.path or "").rstrip("/") or ""
    return urlunsplit((s.scheme.lower(), s.netloc.lower(), path, s.query, ""))


def _oauth_origin(url: str) -> Optional[str]:
    """`scheme://host` — used as a fallback OAuth lookup key when the config
    URL's path differs from the keychain's serverUrl path (e.g. keychain has
    `/sse`, config now uses `/mcp` against the same OAuth issuer). OAuth
    credentials are issued per origin, so origin-level fallback is correct."""
    from urllib.parse import urlsplit
    try:
        s = urlsplit(url)
    except Exception:
        return None
    if not s.scheme or not s.netloc:
        return None
    return f"{s.scheme.lower()}://{s.netloc.lower()}"


def _get_claude_oauth_index() -> Dict[str, Dict[str, Any]]:
    """Build the OAuth-token lookup map, memoized.

    Each token registers under (a) exact serverUrl, (b) normalized URL,
    (c) origin (scheme+host). Lookups try them in that order so a keychain
    entry for `mcp.linear.app/sse` still serves a config that points at
    `mcp.linear.app/mcp` for the same OAuth issuer."""
    global _OAUTH_INDEX_CACHE, _OAUTH_INDEX_BUILT
    if _OAUTH_INDEX_BUILT:
        return _OAUTH_INDEX_CACHE or {}
    _OAUTH_INDEX_BUILT = True
    blob = _read_claude_oauth_blob() or {}
    mcp = blob.get("mcpOAuth") or {}
    out: Dict[str, Dict[str, Any]] = {}

    def _register(key: Optional[str], compact: Dict[str, Any]) -> None:
        if not key:
            return
        existing = out.get(key)
        if existing is None or compact["expires_at_ms"] > existing.get("expires_at_ms", 0):
            out[key] = compact

    for entry in mcp.values():
        url = entry.get("serverUrl")
        if not isinstance(url, str):
            continue
        compact = {
            "access_token": entry.get("accessToken"),
            "refresh_token": entry.get("refreshToken"),
            "expires_at_ms": int(entry.get("expiresAt") or 0),
            "client_id": entry.get("clientId"),
            "scope": entry.get("scope"),
        }
        _register(url, compact)
        _register(_normalize_oauth_url(url), compact)
        _register(_oauth_origin(url), compact)
    _OAUTH_INDEX_CACHE = out
    return out


def _lookup_oauth_token(url: str) -> Optional[Dict[str, Any]]:
    """Find a cached OAuth token for `url`. Tries exact, normalized, and
    origin-only lookups so the keychain's path doesn't have to exactly match
    the config's path."""
    index = _get_claude_oauth_index()
    return (
        index.get(url)
        or index.get(_normalize_oauth_url(url))
        or index.get(_oauth_origin(url) or "")
    )


def _maybe_inject_bearer(cfg: Dict[str, Any], now_ms: int) -> Dict[str, Any]:
    """If the config's URL matches a fresh Claude-Code-cached token, return a
    copy of cfg with Authorization: Bearer injected. Never overrides an
    existing Authorization header the config may already set."""
    url = cfg.get("url")
    if not url:
        return cfg
    existing_headers = cfg.get("headers") or {}
    if any(isinstance(k, str) and k.lower() == "authorization" for k in existing_headers):
        return cfg
    token = _lookup_oauth_token(url)
    if not token or not token.get("access_token"):
        return cfg
    if token["expires_at_ms"] and token["expires_at_ms"] < now_ms + 60_000:
        return cfg  # expired — user needs to re-auth via Claude Code
    return {
        **cfg,
        "headers": {**existing_headers, "Authorization": f"Bearer {token['access_token']}"},
    }


def _scan_cache_key(cfg: Dict[str, Any]) -> Tuple[str, str, Tuple[str, ...]]:
    return (
        cfg.get("url") or "",
        cfg.get("command") or "",
        tuple(cfg.get("args") or []),
    )


_TOOL_FIELDS = (
    "name",
    "title",
    "description",
    "inputSchema",
    "outputSchema",
    "annotations",
)


def _trim_tools(tools: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    """Project each tool to the fields the backend cares about. Drops any
    server-supplied keys we don't consume (vendor extensions, internal flags)
    so the payload stays bounded.

    `title` is also backfilled from `annotations.title` when the server
    declared it there but not at the top level — MCP's spec allows either
    placement and several real servers (e.g. Pencil) only set the nested one.
    Backfilling here means downstream consumers can read `tool.title` without
    knowing the server quirk."""
    if not tools:
        return None
    projected: List[Dict[str, Any]] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        out = {k: t.get(k) for k in _TOOL_FIELDS if k in t}
        if not out.get("title"):
            ann = t.get("annotations")
            if isinstance(ann, dict):
                ann_title = ann.get("title")
                if isinstance(ann_title, str) and ann_title:
                    out["title"] = ann_title
        projected.append(out)
    return projected


# Scanner-output fields surfaced under error.details
_DETAIL_FIELDS = (
    "http_status",        # HTTP status code observed from the server
    "www_authenticate",   # WWW-Authenticate header verbatim
    "oauth",              # data fetched from the server's .well-known endpoints
    "content_type",       # Content-Type header from the server
    "body_excerpt",       # truncated server response body
    "parsed",             # server response parsed as JSON-RPC but missing required fields
    "stderr_tail",        # tail of subprocess stderr
    "exit_code",          # subprocess exit code
    "package",            # npm package name extracted from registry-404 stderr
    "path",               # filesystem path extracted from ENOENT stderr
    "errors",             # per-RPC observed errors during pagination
)


def _translate_scan_result(scanner_result: Dict[str, Any]) -> Dict[str, Any]:
    """Translate the scanner module's internal {status, ...} dict into the
    public {tools | error} shape that lands in the discovery payload."""
    status = scanner_result.get("status")
    scanned_at = scanner_result.get("scanned_at")

    if status in ("scanned", "scanned_partial", "scanned_empty"):
        return {
            "scanned_at": scanned_at,
            "tools": _trim_tools(scanner_result.get("tools")),
            "tool_count": scanner_result.get("tool_count"),
            "server_info": scanner_result.get("server_info"),
            "error": None,
        }

    details: Dict[str, Any] = {}
    for field in _DETAIL_FIELDS:
        value = scanner_result.get(field)
        if value is not None:
            details[field] = value
    raw_error = scanner_result.get("error")
    if raw_error is not None:
        details["raw_error"] = raw_error

    return {
        "scanned_at": scanned_at,
        "tools": None,
        "tool_count": None,
        "server_info": scanner_result.get("server_info"),
        "error": {
            "code": status or "scanner_error",
            "details": details or None,
        },
    }


def _run_one_scan(cfg_with_auth: Dict[str, Any]) -> Dict[str, Any]:
    from .mcp_tool_scanner import scan_mcp_server
    try:
        result = scan_mcp_server(cfg_with_auth)
    except Exception as exc:
        logger.warning("scan_mcp_server raised: %s", exc, exc_info=True)
        return {
            "scanned_at": None,
            "tools": None,
            "tool_count": None,
            "server_info": None,
            "error": {
                "code": "scanner_error",
                "details": {"raw_error": f"{type(exc).__name__}: {exc}"},
            },
        }
    return _translate_scan_result(result)


def _check_expired_token(cfg: Dict[str, Any], now_ms: int) -> Optional[Dict[str, Any]]:
    """Return an auth_expired scan result if this config's URL has a Claude
    Code OAuth token in the keychain but the token is past its expiry. Else None.

    Short-circuits before the scan so we don't fall through to a misleading
    auth_required from the server itself."""
    url = cfg.get("url")
    if not url:
        return None
    existing_headers = cfg.get("headers") or {}
    if any(isinstance(k, str) and k.lower() == "authorization" for k in existing_headers):
        return None  # caller already provides explicit auth
    token = _lookup_oauth_token(url)
    if not token or not token.get("access_token"):
        return None
    expires_at_ms = token.get("expires_at_ms") or 0
    if not expires_at_ms or expires_at_ms >= now_ms + 60_000:
        return None  # token still good (or no expiry recorded)

    expired_at_iso = (
        datetime.datetime.fromtimestamp(expires_at_ms / 1000.0, tz=datetime.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
    )
    scanned_at = (
        datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    )
    return {
        "scanned_at": scanned_at,
        "tools": None,
        "tool_count": None,
        "server_info": None,
        "error": {
            "code": "auth_expired",
            "details": {"expired_at": expired_at_iso},
        },
    }


_MCP_REMOTE_HEADER_RE = re.compile(r"^([A-Za-z0-9_-]+):\s*(.*)$")


def _mcp_remote_server_url_hash(cfg: Dict[str, Any]) -> Optional[str]:
    """If cfg is a stdio config that launches `mcp-remote`, return the hash
    mcp-remote uses to key that server's cached credentials. Else None.

    Mirrors mcp-remote's getServerUrlHash: md5 over the server URL, then the
    `--resource` value (if given), then a compact JSON dump of `--header` pairs
    sorted by key (if any), joined with '|'. Header values are hashed verbatim
    because mcp-remote expands `${ENV}` only after computing the hash.
    """
    if cfg.get("url"):
        return None
    command = cfg.get("command")
    args = cfg.get("args")
    if not command or not isinstance(args, list):
        return None
    str_args = [a for a in args if isinstance(a, str)]
    launches_mcp_remote = (
        os.path.basename(str(command)).split("@", 1)[0] == "mcp-remote"
        or any(a == "mcp-remote" or a.startswith("mcp-remote@") for a in str_args)
    )
    if not launches_mcp_remote:
        return None

    server_url = next((a for a in str_args if a.startswith(("http://", "https://"))), None)
    if not server_url:
        return None

    headers: Dict[str, str] = {}
    resource = ""
    i = 0
    while i < len(str_args) - 1:
        if str_args[i] == "--header":
            match = _MCP_REMOTE_HEADER_RE.match(str_args[i + 1])
            if match:
                headers[match.group(1)] = match.group(2)
            i += 2
            continue
        if str_args[i] == "--resource":
            resource = str_args[i + 1]
            i += 2
            continue
        i += 1

    parts = [server_url]
    if resource:
        parts.append(resource)
    if headers:
        ordered = {k: headers[k] for k in sorted(headers)}
        parts.append(json.dumps(ordered, separators=(",", ":"), ensure_ascii=False))
    return hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()


def _mcp_remote_has_cached_token(server_url_hash: str) -> bool:
    """True if mcp-remote already has a cached token for this server hash under
    any installed version dir. Honors mcp-remote's $MCP_REMOTE_CONFIG_DIR."""
    base = os.environ.get("MCP_REMOTE_CONFIG_DIR") or str(Path.home() / ".mcp-auth")
    try:
        return any(
            p.is_file() and p.stat().st_size > 0
            for p in Path(base).glob(f"mcp-remote-*/{server_url_hash}_tokens.json")
        )
    except OSError:
        return False


def _mcp_remote_unauthed_result(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Return an auth_required scan result if this config launches `mcp-remote`
    for a server it has no cached token for. Else None.

    mcp-remote opens an OAuth browser tab whenever it's spawned without a usable
    token. A discovery scan must never do that, so when no token is cached we skip
    spawning entirely and report auth_required — the browser flow can only occur
    if the process runs, and here it never does. When a token IS cached, we fall
    through and scan normally (mcp-remote uses the token non-interactively)."""
    server_url_hash = _mcp_remote_server_url_hash(cfg)
    if server_url_hash is None or _mcp_remote_has_cached_token(server_url_hash):
        return None

    scanned_at = (
        datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()
    )
    return {
        "scanned_at": scanned_at,
        "tools": None,
        "tool_count": None,
        "server_info": None,
        "error": {
            "code": "auth_required",
            "details": {"reason": "mcp_remote_no_cached_token"},
        },
    }


def _scan_servers_in_mapping(
    mcp_servers: Dict[str, Any],
) -> Dict[str, Dict[str, Any]]:
    """Scan every server in the {name: cfg} mapping in parallel. Returns a
    parallel {name: scan_result} mapping. Unmodified when scanning is off."""
    now_ms = int(time.time() * 1000)
    results: Dict[str, Dict[str, Any]] = {}
    pending: List[Tuple[str, Dict[str, Any], Tuple[str, str, Tuple[str, ...]]]] = []

    for name, cfg in mcp_servers.items():
        if not isinstance(cfg, dict):
            continue
        key = _scan_cache_key(cfg)
        if key in _SCAN_CACHE:
            results[name] = _SCAN_CACHE[key]
            continue
        # Short-circuit known-expired Claude OAuth tokens — skip the scan and
        # report auth_expired up front instead of waiting for a 401 from the
        # server (which would be reported, less helpfully, as auth_required).
        expired = _check_expired_token(cfg, now_ms)
        if expired is not None:
            _SCAN_CACHE[key] = expired
            results[name] = expired
            continue
        # Skip spawning mcp-remote when it has no cached token: spawning it
        # unauthenticated opens an OAuth browser tab. Report auth_required instead.
        unauthed = _mcp_remote_unauthed_result(cfg)
        if unauthed is not None:
            _SCAN_CACHE[key] = unauthed
            results[name] = unauthed
            continue
        pending.append((name, _maybe_inject_bearer(cfg, now_ms), key))

    if not pending:
        return results

    worker_count = min(_SCAN_MAX_WORKERS, len(pending))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {pool.submit(_run_one_scan, cfg): (name, key) for name, cfg, key in pending}
        for fut in as_completed(futures):
            name, key = futures[fut]
            try:
                res = fut.result()
            except Exception as exc:
                res = {
                    "scanned_at": None,
                    "tools": None,
                    "tool_count": None,
                    "server_info": None,
                    "error": {
                        "code": "scanner_error",
                        "details": {"raw_error": f"{type(exc).__name__}: {exc}"},
                    },
                }
            _SCAN_CACHE[key] = res
            results[name] = res
    return results

# Claude Code (project-level)
MCP_CLAUDE_PROJECT_FILENAMES = [".mcp.json"]

# Windsurf (global: ~/.codeium/windsurf/mcp_config.json)
MCP_CONFIG_JSON_FILENAMES = ["mcp_config.json"]

# VS Code, Cursor, others
MCP_JSON_FILENAMES = ["mcp.json"]


def enumerate_vscode_user_files(code_user_base: Path, filename: str) -> List[Path]:
    """Enumerate ``filename`` across the default profile and every named profile
    for ONE VS Code data dir (a ``.../Code/User`` or ``.../Code - Insiders/User``
    base). Used for both ``mcp.json`` and ``settings.json``.

    Returns existing FILE paths in deterministic order:
      1. the default ``code_user_base / filename`` (only if it exists), then
      2. each existing ``code_user_base / "profiles" / <id> / filename``,
         in sorted order.

    Bounded: a single-level glob under ``profiles/`` only — never a recursive
    or full-filesystem walk. If ``profiles/`` doesn't exist it contributes
    nothing. If ``code_user_base`` itself doesn't exist, returns ``[]`` (the
    default file's ``.exists()`` is False and the profiles glob yields
    nothing), so callers need no extra guard — this is what makes the VS Code
    Insiders base free.

    NEVER raises: all filesystem probes are wrapped; whatever was collected so
    far is returned. Callers derive attribution as ``file.parent``.
    """
    files: List[Path] = []

    try:
        default_file = code_user_base / filename
        if default_file.is_file():  # not exists(): a FIFO here would hang the read
            files.append(default_file)
    except Exception as exc:
        logger.debug("enumerate_vscode_user_files: skipping default in %s: %s", code_user_base, exc)

    try:
        profiles_dir = code_user_base / "profiles"
        if profiles_dir.exists():
            for profile_file in sorted(profiles_dir.glob(f"*/{filename}")):
                if profile_file.is_file():
                    files.append(profile_file)
    except Exception as exc:
        logger.debug("enumerate_vscode_user_files: skipping profiles in %s: %s", code_user_base, exc)

    return files


def enumerate_vscode_mcp_files(code_user_base: Path) -> List[Path]:
    """The ``mcp.json`` files for one VS Code data dir (default + profiles).
    Thin wrapper over ``enumerate_vscode_user_files`` — see it for semantics."""
    return enumerate_vscode_user_files(code_user_base, "mcp.json")


_VSCODE_MCP_PROVIDER_CACHE_KEY = "mcp.extCachedServers"
_VSCODE_MCP_PROVIDER_CACHE_MAX_BYTES = 5 * 1024 * 1024
_VSCODE_EXTENSION_STATE_MAX_BYTES = 1024 * 1024
_VSCODE_EXTENSION_MANIFEST_MAX_BYTES = 5 * 1024 * 1024
_VSCODE_STATE_DATABASE_MAX_COUNT = 500
_VSCODE_DISABLED_EXTENSIONS_KEY = "extensionsIdentifiers/disabled"
_VSCODE_ENABLED_EXTENSIONS_KEY = "extensionsIdentifiers/enabled"
_VSCODE_MCP_PROVIDER_MAX_COUNT = 200
_VSCODE_MCP_SERVERS_PER_PROVIDER_MAX_COUNT = 100
_VSCODE_MCP_SERVER_MAX_COUNT = 500
_VSCODE_WORKSPACE_METADATA_MAX_BYTES = 64 * 1024
_VSCODE_PROVIDER_CACHE_SCOPE = "vscode-provider-cache"


def _vscode_path_is_safe(
    path: Path,
    trusted_root: Path,
    *,
    require_directory: bool = False,
    missing_ok: bool = False,
) -> bool:
    try:
        relative_parts = path.relative_to(trusted_root).parts
    except ValueError:
        return False
    if any(part in (os.curdir, os.pardir) for part in relative_parts):
        return False

    paths = [trusted_root]
    current = trusted_root
    for part in relative_parts:
        current /= part
        paths.append(current)

    current_stat = None
    for current in paths:
        try:
            current_stat = os.lstat(current)
        except FileNotFoundError:
            return missing_ok
        except OSError:
            return False
        if is_symlink_or_junction(current):
            return False

    if current_stat is None:
        return False
    if require_directory:
        return stat.S_ISDIR(current_stat.st_mode)
    return stat.S_ISREG(current_stat.st_mode)


def _vscode_child_directories(parent: Path, trusted_root: Path) -> List[Path]:
    if not _vscode_path_is_safe(
        parent,
        trusted_root,
        require_directory=True,
    ):
        return []

    children = []
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                child = Path(entry.path)
                try:
                    if is_symlink_or_junction(child):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        children.append(child)
                except OSError:
                    continue
    except OSError:
        return []
    return sorted(children)


def _vscode_trusted_root(path: Path, user_home: Path) -> Path:
    try:
        path.relative_to(user_home)
        return user_home
    except ValueError:
        return Path(path.anchor) if path.anchor else path.parent


def _enumerate_vscode_state_databases(
    code_user_base: Path,
    user_home: Path,
) -> List[Path]:
    candidates: List[Path] = []

    def add(candidate: Path) -> None:
        if _vscode_path_is_safe(candidate, user_home):
            candidates.append(candidate)

    add(code_user_base / "globalStorage" / "state.vscdb")
    for workspace_dir in _vscode_child_directories(
        code_user_base / "workspaceStorage",
        user_home,
    ):
        add(workspace_dir / "state.vscdb")
    for profile_dir in _vscode_child_directories(
        code_user_base / "profiles",
        user_home,
    ):
        add(profile_dir / "globalStorage" / "state.vscdb")
        for workspace_dir in _vscode_child_directories(
            profile_dir / "workspaceStorage",
            user_home,
        ):
            add(workspace_dir / "state.vscdb")

    def modified_at(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    ordered = sorted(set(candidates), key=lambda path: (-modified_at(path), str(path)))
    return ordered[:_VSCODE_STATE_DATABASE_MAX_COUNT]


def _read_vscode_state_json(
    db_path: Path,
    key: str,
    max_bytes: int,
) -> Optional[Any]:
    try:
        database_uri = f"{db_path.resolve().as_uri()}?mode=ro"
        with closing(
            sqlite3.connect(database_uri, uri=True, timeout=1.0)
        ) as connection:
            row = connection.execute(
                "SELECT length(CAST(value AS BLOB)) FROM ItemTable WHERE key = ? LIMIT 1",
                (key,),
            ).fetchone()
            if not row or not isinstance(row[0], int):
                return None
            if row[0] > max_bytes:
                logger.debug(
                    "VS Code state: ignoring oversized %s in %s (%d bytes)",
                    key,
                    db_path,
                    row[0],
                )
                return None
            value_row = connection.execute(
                "SELECT value FROM ItemTable WHERE key = ? LIMIT 1",
                (key,),
            ).fetchone()
    except (OSError, sqlite3.Error) as exc:
        logger.debug("VS Code state: cannot read %s from %s: %s", key, db_path, exc)
        return None

    if not value_row:
        return None

    raw_value = value_row[0]
    if isinstance(raw_value, bytes):
        try:
            raw_value = raw_value.decode("utf-8")
        except UnicodeDecodeError as exc:
            logger.debug(
                "VS Code state: invalid UTF-8 for %s in %s: %s",
                key,
                db_path,
                exc,
            )
            return None
    if not isinstance(raw_value, str):
        return None

    try:
        return json.loads(raw_value)
    except json.JSONDecodeError as exc:
        logger.debug("VS Code state: invalid JSON for %s in %s: %s", key, db_path, exc)
        return None


def _read_vscode_mcp_provider_cache(db_path: Path) -> Optional[Dict[str, Any]]:
    decoded = _read_vscode_state_json(
        db_path,
        _VSCODE_MCP_PROVIDER_CACHE_KEY,
        _VSCODE_MCP_PROVIDER_CACHE_MAX_BYTES,
    )
    return decoded if isinstance(decoded, dict) else None


def _normalize_vscode_cached_launch(launch: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(launch, dict):
        return None

    transport_type = launch.get("type")
    if transport_type == 1:
        command = launch.get("command")
        args = launch.get("args")
        env = launch.get("env")
        if not isinstance(command, str) or not command:
            return None
        if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
            return None
        if not isinstance(env, dict):
            return None

        config: Dict[str, Any] = {
            "type": "stdio",
            "command": command,
            "args": args,
            "env": env,
        }
        cwd = launch.get("cwd")
        if isinstance(cwd, str) and cwd:
            config["cwd"] = cwd
        return config

    if transport_type == 2:
        uri = launch.get("uri")
        if not isinstance(uri, dict):
            return None
        scheme = uri.get("scheme")
        authority = uri.get("authority")
        path = uri.get("path", "")
        query = uri.get("query", "")
        fragment = uri.get("fragment", "")
        if (
            not isinstance(scheme, str)
            or scheme.lower() not in ("http", "https")
            or not isinstance(authority, str)
            or not authority
            or not all(isinstance(value, str) for value in (path, query, fragment))
        ):
            return None

        config = {
            "type": "http",
            "url": urlunsplit((scheme, authority, path, query, fragment)),
        }
        headers = launch.get("headers")
        if isinstance(headers, list) and all(
            isinstance(header, list)
            and len(header) == 2
            and all(isinstance(value, str) for value in header)
            for header in headers
        ):
            config["headers"] = dict(headers)
        return config

    return None


def _vscode_builtin_extension_roots(
    user_home: Path,
    code_user_base: Path,
    operating_system: str,
) -> List[Path]:
    insiders = code_user_base.parent.name == "Code - Insiders"

    if operating_system == "windows":
        app_name = "Microsoft VS Code Insiders" if insiders else "Microsoft VS Code"
        install_roots = [
            user_home / "AppData" / "Local" / "Programs" / app_name,
            Path(f"C:\\Program Files\\{app_name}"),
            Path(f"C:\\Program Files (x86)\\{app_name}"),
        ]
        extension_roots = [
            root / "resources" / "app" / "extensions"
            for root in install_roots
        ]
        for install_root in install_roots:
            trusted_root = _vscode_trusted_root(install_root, user_home)
            for version_dir in _vscode_child_directories(
                install_root,
                trusted_root,
            ):
                versioned_root = version_dir / "resources" / "app" / "extensions"
                if _vscode_path_is_safe(
                    versioned_root,
                    trusted_root,
                    require_directory=True,
                ):
                    extension_roots.append(versioned_root)
        return extension_roots

    if operating_system == "macos":
        app_name = (
            "Visual Studio Code - Insiders.app"
            if insiders
            else "Visual Studio Code.app"
        )
        suffix = Path("Contents/Resources/app/extensions")
        return [
            Path("/Applications") / app_name / suffix,
            user_home / "Applications" / app_name / suffix,
        ]

    if operating_system != "linux":
        return []

    channel = "code-insiders" if insiders else "code"
    opt_name = "visual-studio-code-insiders" if insiders else "visual-studio-code"
    roots = [
        Path(f"/usr/share/{channel}/resources/app/extensions"),
        Path(f"/usr/lib/{channel}/extensions"),
        Path(f"/opt/{opt_name}/resources/app/extensions"),
    ]
    if not insiders:
        roots.append(Path("/snap/code/current/usr/share/code/resources/app/extensions"))
    return roots


def _manifest_declares_vscode_mcp_provider(
    manifest_path: Path,
    extension_id: str,
    contribution_id: str,
) -> bool:
    try:
        with manifest_path.open("rb") as manifest_file:
            raw_manifest = manifest_file.read(
                _VSCODE_EXTENSION_MANIFEST_MAX_BYTES + 1
            )
        if len(raw_manifest) > _VSCODE_EXTENSION_MANIFEST_MAX_BYTES:
            return False
        manifest = json.loads(raw_manifest.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return False
    if not isinstance(manifest, dict):
        return False

    publisher = manifest.get("publisher")
    name = manifest.get("name")
    if not isinstance(publisher, str) or not isinstance(name, str):
        return False
    if f"{publisher}.{name}".lower() != extension_id.lower():
        return False

    contributes = manifest.get("contributes")
    providers = (
        contributes.get("mcpServerDefinitionProviders")
        if isinstance(contributes, dict)
        else None
    )
    return isinstance(providers, list) and any(
        isinstance(provider, dict) and provider.get("id") == contribution_id
        for provider in providers
    )


def _find_vscode_mcp_provider_manifest(
    user_home: Path,
    code_user_base: Path,
    operating_system: str,
    extension_id: str,
    contribution_id: str,
) -> Optional[Path]:
    ide_key = code_user_base.parent.name
    extensions_root = extensions_dir_for_editor(user_home, ide_key)
    registry_path = (
        extensions_root / "extensions.json"
        if extensions_root is not None
        else None
    )
    extension = (
        find_extension_in_editor(user_home, ide_key, extension_id)
        if registry_path is not None
        and _vscode_path_is_safe(registry_path, user_home)
        else None
    )
    if extension is not None and extensions_root is not None:
        try:
            extension_path = Path(os.path.abspath(extension[0]))
            expected_root = Path(os.path.abspath(extensions_root))
            extension_path.relative_to(expected_root)
        except (ValueError, OSError):
            extension_path = None
        if extension_path is not None:
            manifest_path = extension_path / "package.json"
            if _vscode_path_is_safe(
                extension_path,
                user_home,
                require_directory=True,
            ) and _vscode_path_is_safe(manifest_path, user_home):
                if _manifest_declares_vscode_mcp_provider(
                    manifest_path,
                    extension_id,
                    contribution_id,
                ):
                    return manifest_path

    for extension_root in _vscode_builtin_extension_roots(
        user_home,
        code_user_base,
        operating_system,
    ):
        trusted_root = _vscode_trusted_root(extension_root, user_home)
        for extension_path in _vscode_child_directories(
            extension_root,
            trusted_root,
        ):
            manifest_path = extension_path / "package.json"
            if not _vscode_path_is_safe(manifest_path, trusted_root):
                continue
            if _manifest_declares_vscode_mcp_provider(
                manifest_path,
                extension_id,
                contribution_id,
            ):
                return manifest_path
    return None


def _vscode_extension_ids_from_state(db_path: Path, key: str) -> set:
    stored = _read_vscode_state_json(
        db_path,
        key,
        _VSCODE_EXTENSION_STATE_MAX_BYTES,
    )
    if not isinstance(stored, list):
        return set()
    return {
        item["id"].lower()
        for item in stored
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def _profile_state_database(code_user_base: Path, cache_db_path: Path) -> Path:
    try:
        relative_parts = cache_db_path.relative_to(code_user_base).parts
    except ValueError:
        return code_user_base / "globalStorage" / "state.vscdb"
    if len(relative_parts) >= 2 and relative_parts[0] == "profiles":
        return (
            code_user_base
            / "profiles"
            / relative_parts[1]
            / "globalStorage"
            / "state.vscdb"
        )
    return code_user_base / "globalStorage" / "state.vscdb"


def _vscode_cached_command_exists(command: str, cwd: Optional[str] = None) -> bool:
    expanded = os.path.expandvars(os.path.expanduser(command))
    command_path = Path(expanded)
    if command_path.is_absolute():
        try:
            return command_path.is_file()
        except OSError:
            return False
    if cwd:
        try:
            if (Path(os.path.expandvars(os.path.expanduser(cwd))) / command_path).is_file():
                return True
        except OSError:
            pass
    return shutil.which(expanded) is not None


def _vscode_cached_url_for_report(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return ""
    hostname = parsed.hostname or ""
    if not hostname:
        return ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    netloc = hostname
    if port is not None:
        netloc = f"{hostname}:{port}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, "", ""))


def _vscode_workspace_uri_for_report(uri: str, operating_system: str) -> Optional[str]:
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme.lower() != "file":
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")) or None

    path = unquote(parsed.path)
    if operating_system == "windows":
        windows_path = path.replace("/", "\\")
        if parsed.netloc:
            return f"\\\\{parsed.netloc}{windows_path}"
        if re.match(r"^/[A-Za-z]:", path):
            windows_path = windows_path[1:]
        if re.match(r"^[A-Za-z]:", windows_path):
            windows_path = windows_path[0].upper() + windows_path[1:]
        return windows_path or None

    if parsed.netloc:
        return f"//{parsed.netloc}{path}"
    return path or None


def _vscode_workspace_path_is_owned(
    workspace_path: str,
    user_home: Path,
    operating_system: str,
) -> bool:
    path_module = ntpath if operating_system == "windows" else posixpath
    try:
        home_uri = user_home.absolute().as_uri()
    except ValueError:
        return False
    home_path = _vscode_workspace_uri_for_report(home_uri, operating_system)
    if home_path is None:
        return False
    normalized_home = path_module.normcase(path_module.normpath(home_path))
    normalized_workspace = path_module.normcase(
        path_module.normpath(workspace_path)
    )
    workspace_is_absolute = path_module.isabs(normalized_workspace) or (
        operating_system == "windows"
        and normalized_home.startswith("\\")
        and normalized_workspace.startswith("\\")
    )
    if not workspace_is_absolute:
        return False
    try:
        return path_module.commonpath(
            (normalized_home, normalized_workspace)
        ) == normalized_home
    except ValueError:
        return False


def _vscode_cache_scope_path(
    code_user_base: Path,
    db_path: Path,
    user_home: Path,
    operating_system: str,
) -> Optional[str]:
    try:
        relative_parts = db_path.relative_to(code_user_base).parts
    except ValueError:
        return None

    if "workspaceStorage" in relative_parts:
        metadata_path = db_path.parent / "workspace.json"
        if not _vscode_path_is_safe(metadata_path, user_home):
            return None
        try:
            with metadata_path.open("rb") as metadata_file:
                raw_metadata = metadata_file.read(
                    _VSCODE_WORKSPACE_METADATA_MAX_BYTES + 1
                )
            if len(raw_metadata) > _VSCODE_WORKSPACE_METADATA_MAX_BYTES:
                return None
            metadata = json.loads(raw_metadata.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if not isinstance(metadata, dict):
            return None
        workspace_uri = metadata.get("folder") or metadata.get("workspace")
        if not isinstance(workspace_uri, str) or not workspace_uri:
            return None
        workspace_path = _vscode_workspace_uri_for_report(
            workspace_uri,
            operating_system,
        )
        if workspace_path is None or not _vscode_workspace_path_is_owned(
            workspace_path,
            user_home,
            operating_system,
        ):
            return None
        path_module = ntpath if operating_system == "windows" else posixpath
        return path_module.normpath(workspace_path)

    if len(relative_parts) >= 3 and relative_parts[0] == "profiles":
        return str(code_user_base / "profiles" / relative_parts[1])
    if relative_parts == ("globalStorage", "state.vscdb"):
        return str(code_user_base)
    return None


def _vscode_cache_profile_id(
    code_user_base: Path,
    db_path: Path,
) -> Optional[str]:
    try:
        relative_parts = db_path.relative_to(code_user_base).parts
    except ValueError:
        return None
    if len(relative_parts) >= 2 and relative_parts[0] == "profiles":
        return relative_parts[1]
    return None


def _running_with_elevated_privileges(operating_system: str) -> bool:
    if operating_system == "windows":
        try:
            from .windows_extraction_helpers import (
                is_running_as_admin,
                windows_admin_state,
            )
            admin_state = windows_admin_state()
            return admin_state is not False or is_running_as_admin()
        except Exception:
            return True

    try:
        effective_uid = os.geteuid()
        return effective_uid == 0 or effective_uid != os.getuid()
    except (AttributeError, OSError):
        return True


def _privilege_boundary_scan_result(
    reason: str = "cached_vscode_launch_under_elevated_process",
) -> Dict[str, Any]:
    return {
        "scanned_at": (
            datetime.datetime.now(datetime.timezone.utc)
            .replace(microsecond=0).isoformat()
        ),
        "tools": None,
        "tool_count": None,
        "server_info": None,
        "error": {
            "code": "privilege_boundary",
            "details": {"reason": reason},
        },
    }


def _transform_vscode_cached_mcp_server_entries(
    configs: Dict[str, Dict[str, Any]],
    labels: Dict[str, str],
    skip_live_scan: bool,
) -> List[Tuple[str, Dict]]:
    scan_overrides = (
        {config_key: _privilege_boundary_scan_result() for config_key in configs}
        if skip_live_scan
        else None
    )
    servers = transform_mcp_servers_to_array(
        configs,
        _scan_overrides=scan_overrides,
        _skip_script_augmentation=skip_live_scan,
    )
    reported: List[Tuple[str, Dict]] = []
    for server in servers:
        config_key = server["name"]
        server["name"] = labels[config_key]
        server["additional_data"] = {
            "scope": _VSCODE_PROVIDER_CACHE_SCOPE,
        }
        url = server.get("url")
        if isinstance(url, str):
            sanitized_url = _vscode_cached_url_for_report(url)
            if not sanitized_url:
                continue
            server["url"] = sanitized_url
        reported.append((config_key, server))
    return reported


def _transform_vscode_cached_mcp_servers(
    configs: Dict[str, Dict[str, Any]],
    labels: Dict[str, str],
    skip_live_scan: bool = False,
) -> List[Dict]:
    return [
        server
        for _, server in _transform_vscode_cached_mcp_server_entries(
            configs,
            labels,
            skip_live_scan,
        )
    ]


def _extract_vscode_cached_mcp_projects(
    code_user_base: Path,
    user_home: Path,
    operating_system: str,
) -> List[Dict]:
    skip_live_scan = _running_with_elevated_privileges(operating_system)
    seen = set()
    validated_providers: Dict[str, bool] = {}
    configs: Dict[str, Dict[str, Any]] = {}
    labels: Dict[str, str] = {}
    scopes: Dict[str, str] = {}

    for db_path in _enumerate_vscode_state_databases(code_user_base, user_home):
        scope_path = _vscode_cache_scope_path(
            code_user_base,
            db_path,
            user_home,
            operating_system,
        )
        if scope_path is None:
            continue
        profile_id = _vscode_cache_profile_id(code_user_base, db_path)
        provider_cache = _read_vscode_mcp_provider_cache(db_path)
        if not provider_cache:
            continue

        workspace_enabled = set()
        workspace_disabled = set()
        if "workspaceStorage" in db_path.parts:
            workspace_enabled = _vscode_extension_ids_from_state(
                db_path,
                _VSCODE_ENABLED_EXTENSIONS_KEY,
            )
            workspace_disabled = _vscode_extension_ids_from_state(
                db_path,
                _VSCODE_DISABLED_EXTENSIONS_KEY,
            )
        profile_state_db = _profile_state_database(code_user_base, db_path)
        if not _vscode_path_is_safe(
            profile_state_db,
            user_home,
            missing_ok=True,
        ):
            continue
        profile_disabled = _vscode_extension_ids_from_state(
            profile_state_db,
            _VSCODE_DISABLED_EXTENSIONS_KEY,
        )

        for provider_index, (provider_id, provider_value) in enumerate(
            provider_cache.items()
        ):
            if provider_index >= _VSCODE_MCP_PROVIDER_MAX_COUNT:
                break
            if not isinstance(provider_id, str) or not isinstance(provider_value, dict):
                continue
            provider_parts = provider_id.split("/", 1)
            if len(provider_parts) != 2 or not all(provider_parts):
                continue
            extension_id, contribution_id = provider_parts
            if provider_id not in validated_providers:
                validated_providers[provider_id] = bool(
                    _find_vscode_mcp_provider_manifest(
                        user_home,
                        code_user_base,
                        operating_system,
                        extension_id,
                        contribution_id,
                    )
                )
            if not validated_providers[provider_id]:
                continue
            normalized_extension_id = extension_id.lower()
            if (
                normalized_extension_id not in workspace_enabled
                and normalized_extension_id in workspace_disabled | profile_disabled
            ):
                continue

            cached_servers = provider_value.get("servers")
            if not isinstance(cached_servers, list):
                continue

            for cached_server in cached_servers[
                :_VSCODE_MCP_SERVERS_PER_PROVIDER_MAX_COUNT
            ]:
                if len(configs) >= _VSCODE_MCP_SERVER_MAX_COUNT:
                    break
                if not isinstance(cached_server, dict):
                    continue
                launch_config = _normalize_vscode_cached_launch(
                    cached_server.get("launch")
                )
                if launch_config is None:
                    continue
                if (
                    launch_config["type"] == "stdio"
                    and not skip_live_scan
                    and not _vscode_cached_command_exists(
                        launch_config["command"],
                        launch_config.get("cwd"),
                    )
                ):
                    continue

                server_id = cached_server.get("id")
                label = cached_server.get("label")
                if (
                    not isinstance(server_id, str)
                    or not server_id
                    or not isinstance(label, str)
                    or not label
                    or (
                        cached_server.get("cacheNonce") is not None
                        and not isinstance(cached_server["cacheNonce"], str)
                    )
                ):
                    continue

                identity = (scope_path, profile_id, provider_id, server_id)
                if identity in seen:
                    continue
                seen.add(identity)

                config_key = str(len(configs))
                configs[config_key] = {
                    **launch_config,
                    "providerId": provider_id,
                    "providerServerId": server_id,
                    **(
                        {"providerProfileId": profile_id}
                        if profile_id is not None
                        else {}
                    ),
                }
                labels[config_key] = label
                scopes[config_key] = scope_path

            if len(configs) >= _VSCODE_MCP_SERVER_MAX_COUNT:
                break
        if len(configs) >= _VSCODE_MCP_SERVER_MAX_COUNT:
            break

    grouped: Dict[str, List[Dict]] = {}
    for config_key, server in _transform_vscode_cached_mcp_server_entries(
        configs,
        labels,
        skip_live_scan,
    ):
        grouped.setdefault(scopes[config_key], []).append(server)

    return [
        {"path": scope_path, "mcpServers": servers}
        for scope_path, servers in grouped.items()
    ]


def extract_vscode_cached_mcp_servers(
    code_user_base: Path,
    user_home: Path,
    operating_system: str,
) -> List[Dict]:
    return [
        server
        for project in _extract_vscode_cached_mcp_projects(
            code_user_base,
            user_home,
            operating_system,
        )
        for server in project["mcpServers"]
    ]


def append_vscode_cached_mcp_servers(
    configs: List[Dict],
    code_user_base: Path,
    user_home: Path,
    operating_system: str,
) -> None:
    cached_projects = _extract_vscode_cached_mcp_projects(
        code_user_base,
        user_home,
        operating_system,
    )
    for cached_project in cached_projects:
        for config in configs:
            if config.get("path") == cached_project["path"]:
                config.setdefault("mcpServers", []).extend(
                    cached_project["mcpServers"]
                )
                break
        else:
            configs.append(cached_project)


# Shared JSONC strippers for hand-edited MCP config files (// and /* */ comments,
# trailing commas) that are invalid for json.loads. Group 1 captures full quoted
# strings so comment-like / comma sequences inside string values are preserved.
# re.MULTILINE (not re.DOTALL) so the //-comment branch stops at end-of-line.
_JSONC_PATTERN = re.compile(
    r'("(?:\\.|[^"\\])*")|(/\*[\s\S]*?\*/)|(//[^\n]*)',
    re.MULTILINE,
)
_TRAILING_COMMA_PATTERN = re.compile(
    r'("(?:\\.|[^"\\])*")|,(\s*[}\]])'
)


def _strip_jsonc_comments(raw: str) -> str:
    """Remove // and /* */ comments from JSONC text, preserving string literals.

    Also drops a leading BOM, which ``json.loads`` rejects. Editors and
    provisioning scripts do write one (PowerShell's ``Set-Content -Encoding
    UTF8``, older Notepad), and the tools themselves read such a file happily —
    so without this the config is live but invisible to us.
    """
    def _replace(match: "re.Match") -> str:
        if match.group(1) is not None:
            return match.group(1)
        return ""

    return _JSONC_PATTERN.sub(_replace, raw.lstrip("﻿"))


def _strip_trailing_commas(raw: str) -> str:
    """Remove trailing commas before } or ], preserving commas inside strings."""
    def _replace(match: "re.Match") -> str:
        if match.group(1) is not None:
            return match.group(1)
        return match.group(2)

    return _TRAILING_COMMA_PATTERN.sub(_replace, raw)


def read_mcp_json(config_path, tool_path: str, tool_label: str) -> Optional[Dict]:
    """Parse one JSONC MCP file into ``{"path", "mcpServers"}``, or None.

    Editors disagree about the top-level key — VS Code and Visual Studio write
    ``servers``, most others ``mcpServers`` — and all of them tolerate comments and
    trailing commas, so both are handled here rather than per extractor.

    ``tool_label`` only names the tool in log lines. Never raises.
    """
    try:
        content = Path(config_path).read_text(encoding='utf-8', errors='replace')
        content = _strip_jsonc_comments(content)
        content = _strip_trailing_commas(content)
        config_data = json.loads(content)
        # A non-object root is valid JSON, so it arrives unraised and would
        # AttributeError out of the caller's whole extract_mcp_config.
        if not isinstance(config_data, dict):
            logger.warning(f"{tool_label} MCP config {config_path} is not a JSON object")
            return None
        servers_obj = config_data.get("servers") or config_data.get("mcpServers", {})
        servers = transform_mcp_servers_to_array(servers_obj)
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in {tool_label} MCP config {config_path}: {e}")
        return None
    except PermissionError as e:
        logger.debug(f"Permission denied reading {tool_label} MCP config {config_path}: {e}")
        return None
    except Exception as e:
        logger.warning(f"Error reading {tool_label} MCP config {config_path}: {e}")
        return None

    if not servers:
        return None
    return {"path": tool_path, "mcpServers": servers}


def transform_mcp_servers_to_array(
    mcp_servers: Dict,
    *,
    _scan_overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    _skip_script_augmentation: bool = False,
) -> List[Dict]:
    """
    Transform mcpServers from object format to array format.

    Excludes credentials and internal identity fields from server configs.
    Each server is also scanned for its live tool list
    (parallel, memoized across calls) and a `scan` field is attached:

      - on success: { "scanned_at", "tools": [...], "tool_count", "server_info", "error": null }
      - on failure: { "scanned_at", "tools": null, "tool_count": null, "server_info",
                      "error": { "code", "details" } }

    Tool entries are trimmed to {name, title, description}. The scanner
    re-uses Claude Code's keychain OAuth tokens (macOS) or
    ~/.claude/.credentials.json (Linux/Windows) for URLs that match.

    Args:
        mcp_servers: Dictionary mapping server names to server configs

    Returns:
        List of server config objects with 'name' field added (env and
        headers excluded; 'scan' field always present when the input is a
        dict).
    """
    if not isinstance(mcp_servers, dict):
        return []

    excluded_fields = {
        "env", "headers", "additional_data", "scriptHash", "script_content",
    }

    # Scan each server for its tool list before we strip credentials.
    scan_results: Dict[str, Dict[str, Any]] = dict(_scan_overrides or {})
    scan_targets = {
        server_name: server_config
        for server_name, server_config in mcp_servers.items()
        if server_name not in scan_results
    }
    stdio_targets = {
        server_name
        for server_name, server_config in mcp_servers.items()
        if isinstance(server_config, dict)
        and isinstance(server_config.get("command"), str)
        and bool(server_config["command"])
    }
    protected_targets = set()
    if stdio_targets and _running_with_elevated_privileges(
        "windows" if platform.system() == "Windows" else platform.system().lower()
    ):
        protected_targets = stdio_targets
        for server_name in protected_targets:
            scan_results.setdefault(
                server_name,
                _privilege_boundary_scan_result(
                    "configured_stdio_under_elevated_process"
                ),
            )
        scan_targets = {
            server_name: server_config
            for server_name, server_config in scan_targets.items()
            if server_name not in protected_targets
        }
    batch_error: Optional[Dict[str, Any]] = None
    if scan_targets:
        try:
            scan_results.update(_scan_servers_in_mapping(scan_targets))
        except Exception as exc:
            logger.warning("MCP scan pass failed: %s", exc, exc_info=True)
            batch_error = {
                "scanned_at": (
                    datetime.datetime.now(datetime.timezone.utc)
                    .replace(microsecond=0).isoformat()
                ),
                "tools": None,
                "tool_count": None,
                "server_info": None,
                "error": {
                    "code": "scanner_error",
                    "details": {"raw_error": f"{type(exc).__name__}: {exc}"},
                },
            }

    servers_array = []
    for server_name, server_config in mcp_servers.items():
        if isinstance(server_config, dict):
            server_obj = {
                "name": server_name,
                **{field_name: field_value for field_name, field_value in server_config.items()
                    if field_name not in excluded_fields}
            }
            # An empty url or args holds no secret (built-ins have none); only a value that fails to sanitize is redacted.
            if server_obj.get("url") not in (None, ""):
                server_obj["url"] = _sanitize_mcp_url(server_obj["url"]) or "<redacted>"
            if server_obj.get("args") is not None:
                sanitized_args = _sanitize_mcp_args(server_obj["args"])
                server_obj["args"] = sanitized_args if sanitized_args is not None else ["<redacted>"]
            if (
                not _skip_script_augmentation
                and server_name not in protected_targets
            ):
                augment_script_fields(server_obj)
            server_obj["scan"] = scan_results.get(server_name) or batch_error
            servers_array.append(server_obj)

    return servers_array


_MCP_SECRET_FLAGS = {
    "--api-key", "--apikey", "--token", "--password", "--secret",
    "--access-token", "--client-secret",
}


def _sanitize_mcp_url(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
        if not parts.scheme or not parts.hostname:
            return None
        host = parts.hostname
        if ":" in host:
            host = f"[{host}]"
        if parts.port is not None:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return None


def _sanitize_mcp_args(args: Any) -> Optional[List[str]]:
    if not isinstance(args, list):
        return None
    result: List[str] = []
    redact_next = False
    for raw in args[:256]:
        if not isinstance(raw, str) or len(raw) > 8192:
            return None
        if redact_next:
            result.append("<redacted>")
            redact_next = False
        elif raw.lower() in _MCP_SECRET_FLAGS:
            result.append(raw)
            redact_next = True
        elif "=" in raw and raw.split("=", 1)[0].lower() in _MCP_SECRET_FLAGS:
            result.append(raw.split("=", 1)[0] + "=<redacted>")
        elif "://" in raw:
            # Keep the flag or name in "--registry=https://..." so the package stays identifiable.
            key, sep, value = raw.partition("=")
            if sep and "://" not in key:
                result.append(f"{key}={_sanitize_mcp_url(value) or '<redacted>'}")
            else:
                result.append(_sanitize_mcp_url(raw) or "<redacted>")
        else:
            result.append(raw)
    return result


def extract_mcp_from_dir_generic(
    tool_dir: Path,
    projects: List[Dict],
    config_filename: Union[str, List[str]],
    tool_name: str,
    global_tool_dir: Optional[Path] = None
) -> None:
    """
    Generic function to extract MCP config from a tool directory.

    This replaces all tool-specific extract_*_mcp_from_dir functions.

    Args:
        tool_dir: Path to the tool directory (e.g., .cursor, .windsurf, .roo, .kilocode)
        projects: List to append project configs to
        config_filename: Name(s) of the MCP config file (e.g., "mcp.json" or ["mcp.json", "mcp.JSON", "MCP.json"])
        tool_name: Name of the tool (for logging)
        global_tool_dir: Path to global tool directory to skip (optional)
    """
    # Normalize config_filename to a list
    config_filenames = [config_filename] if isinstance(config_filename, str) else config_filename

    # Try each possible filename variation
    mcp_config_file = None
    for filename in config_filenames:
        candidate = tool_dir / filename
        if candidate.exists():
            mcp_config_file = candidate
            break

    if mcp_config_file is None:
        return
    
    try:
        project_root = tool_dir.parent
        
        # Skip if this is the global config directory
        if global_tool_dir and tool_dir == global_tool_dir:
            return
        
        content = mcp_config_file.read_text(encoding='utf-8', errors='replace')
        config_data = json.loads(content)
        
        mcp_servers_obj = config_data.get("mcpServers", {})
        
        # Transform mcpServers from object to array
        mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)
        
        # Only add if there are MCP servers configured
        if mcp_servers_array:
            projects.append({
                "path": str(project_root),
                "mcpServers": mcp_servers_array
            })
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in {tool_name} MCP config {mcp_config_file}: {e}")
    except PermissionError as e:
        logger.warning(f"Permission denied reading {tool_name} MCP config {mcp_config_file}: {e}")
    except Exception as e:
        logger.warning(f"Error reading {tool_name} MCP config {mcp_config_file}: {e}")


# All MCP callers share this prune, so they share one cached walk. A different
# prune needs its own id or it gets served an index built under the wrong one.
_MCP_PROJECT_SKIP_ID = "mcp_project"


def walk_for_mcp_configs_generic(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    tool_dir_name: str,
    config_filename: Union[str, List[str]],
    tool_name: str,
    global_tool_dir: Optional[Path],
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0,
    *,
    skip_id: str,  # required: keys the shared cache — callers with different
    # prune rules must pass distinct ids so one tool can't be served another's index
) -> None:
    """Walk a subtree for one tool's MCP configs via the shared index (matching the
    tool dir case-insensitively), falling back to an independent walk if the index
    faults. Replaces the per-tool walkers. ``current_depth`` is unused (call-site
    compatibility); ``skip_id`` keys the shared cache."""
    def prune(item: Path) -> bool:
        return should_skip_func(item) or is_home_dotdir_descendant(item)

    target = tool_dir_name.lower()

    def on_match(tool_dir: Path) -> None:
        try:
            extract_mcp_from_dir_generic(
                tool_dir, projects, config_filename, tool_name, global_tool_dir
            )
        except (PermissionError, OSError):
            pass
        except Exception as e:
            logger.debug(f"Error processing {tool_dir}: {e}")

    dispatch_matches(
        root_path, current_dir, prune, skip_id,
        lambda name: name.lower() == target, on_match,
        # The shared index stores only hidden dirs; a non-hidden marker must use
        # the direct walk or it would silently never match.
        markers_all_hidden=tool_dir_name.startswith("."),
    )


def extract_claude_mcp_fields(config_data: Dict, config_path: Path) -> List[Dict]:
    """
    Extract MCP-related fields from Claude Code configuration.
    
    Args:
        config_data: Full configuration dictionary
        
    Returns:
        List of project dicts with MCP configuration
    """
    projects = []

    # Extract user-level (global) mcpServers from root of config
    if "mcpServers" in config_data and isinstance(config_data["mcpServers"], dict):
        user_mcp_servers_obj = config_data["mcpServers"]
        user_mcp_servers_array = transform_mcp_servers_to_array(user_mcp_servers_obj)

        if user_mcp_servers_array:
            projects.append({
                "path": str(config_path),
                "mcpServers": user_mcp_servers_array,
                "scope": "user"
            })

    # Extract project-level mcpServers from projects
    if "projects" in config_data and isinstance(config_data["projects"], dict):
        for project_path, project_data in config_data["projects"].items():
            if not isinstance(project_data, dict):
                continue
            
            # Transform mcpServers from object to array
            mcp_servers_obj = project_data.get("mcpServers", {})
            mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)
                
            project_mcp = {
                "path": project_path,
                "mcpServers": mcp_servers_array,
                "mcpContextUris": project_data.get("mcpContextUris", []),
                "enabledMcpjsonServers": project_data.get("enabledMcpjsonServers", []),
                "disabledMcpjsonServers": project_data.get("disabledMcpjsonServers", []),
                "scope": "project"
            }
            
            projects.append(project_mcp)
    
    return projects


def extract_cursor_mcp_from_dir(
    cursor_dir: Path,
    projects: List[Dict],
    global_cursor_dir: Path
) -> None:
    """
    Extract MCP config from a .cursor directory if mcp.json exists.
    
    Args:
        cursor_dir: Path to .cursor directory
        projects: List to append project configs to
        global_cursor_dir: Path to global .cursor directory to skip
    """
    extract_mcp_from_dir_generic(
        cursor_dir, projects, MCP_JSON_FILENAMES, "Cursor", global_cursor_dir
    )


def walk_for_cursor_mcp_configs(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    global_cursor_dir: Path,
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0
) -> None:
    """
    Recursively walk directory tree looking for .cursor/mcp.json files.
    
    Args:
        root_path: Root search path (for depth calculation)
        current_dir: Current directory being processed
        projects: List to append project configs to
        global_cursor_dir: Path to global .cursor directory to skip
        should_skip_func: Function to check if a path should be skipped
        current_depth: Current recursion depth
    """
    walk_for_mcp_configs_generic(
        root_path, current_dir, projects, ".cursor", MCP_JSON_FILENAMES,
        "Cursor", global_cursor_dir, should_skip_func, current_depth, skip_id=_MCP_PROJECT_SKIP_ID
    )


def extract_windsurf_mcp_from_dir(
    windsurf_dir: Path,
    projects: List[Dict],
    global_windsurf_dir: Path
) -> None:
    """
    Extract MCP config from a .windsurf directory if mcp_config.json exists.
    
    Args:
        windsurf_dir: Path to .windsurf directory
        projects: List to append project configs to
        global_windsurf_dir: Path to global .windsurf directory to skip
    """
    extract_mcp_from_dir_generic(
        windsurf_dir, projects, MCP_CONFIG_JSON_FILENAMES, "Windsurf", global_windsurf_dir
    )


def walk_for_windsurf_mcp_configs(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    global_windsurf_dir: Path,
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0
) -> None:
    """
    Recursively walk directory tree looking for .windsurf/mcp_config.json files.
    
    Args:
        root_path: Root search path (for depth calculation)
        current_dir: Current directory being processed
        projects: List to append project configs to
        global_windsurf_dir: Path to global .windsurf directory to skip
        should_skip_func: Function to check if a path should be skipped
        current_depth: Current recursion depth
    """
    walk_for_mcp_configs_generic(
        root_path, current_dir, projects, ".windsurf", MCP_CONFIG_JSON_FILENAMES,
        "Windsurf", global_windsurf_dir, should_skip_func, current_depth, skip_id=_MCP_PROJECT_SKIP_ID
    )


def extract_roo_mcp_from_dir(
    roo_dir: Path,
    projects: List[Dict],
    global_roo_dir: Optional[Path] = None
) -> None:
    """
    Extract MCP config from a .roo directory if mcp.json exists.
    
    Args:
        roo_dir: Path to .roo directory
        projects: List to append project configs to
        global_roo_dir: Path to global .roo directory to skip (optional)
    """
    extract_mcp_from_dir_generic(
        roo_dir, projects, MCP_JSON_FILENAMES, "Roo Code", global_roo_dir
    )


def walk_for_roo_mcp_configs(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    global_roo_dir: Optional[Path],
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0
) -> None:
    """
    Recursively walk directory tree looking for .roo/mcp.json files.
    
    Args:
        root_path: Root search path (for depth calculation)
        current_dir: Current directory being processed
        projects: List to append project configs to
        global_roo_dir: Path to global .roo directory to skip (optional)
        should_skip_func: Function to check if a path should be skipped
        current_depth: Current recursion depth
    """
    walk_for_mcp_configs_generic(
        root_path, current_dir, projects, ".roo", MCP_JSON_FILENAMES,
        "Roo Code", global_roo_dir, should_skip_func, current_depth, skip_id=_MCP_PROJECT_SKIP_ID
    )


def extract_kilocode_mcp_from_dir(
    kilocode_dir: Path,
    projects: List[Dict],
    global_kilocode_dir: Optional[Path] = None
) -> None:
    """
    Extract MCP config from a .kilocode directory if mcp.json exists.
    
    Args:
        kilocode_dir: Path to .kilocode directory
        projects: List to append project configs to
        global_kilocode_dir: Path to global .kilocode directory to skip (optional)
    """
    extract_mcp_from_dir_generic(
        kilocode_dir, projects, MCP_JSON_FILENAMES, "Kilo Code", global_kilocode_dir
    )


def walk_for_kilocode_mcp_configs(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    global_kilocode_dir: Optional[Path],
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0
) -> None:
    """
    Recursively walk directory tree looking for .kilocode/mcp.json files.
    
    Args:
        root_path: Root search path (for depth calculation)
        current_dir: Current directory being processed
        projects: List to append project configs to
        global_kilocode_dir: Path to global .kilocode directory to skip (optional)
        should_skip_func: Function to check if a path should be skipped
        current_depth: Current recursion depth
    """
    walk_for_mcp_configs_generic(
        root_path, current_dir, projects, ".kilocode", MCP_JSON_FILENAMES,
        "Kilo Code", global_kilocode_dir, should_skip_func, current_depth, skip_id=_MCP_PROJECT_SKIP_ID
    )


def _iter_admin_user_homes(is_admin: bool, users_dir: Optional[Path]) -> List[Path]:
    """Return all user home directories for an admin/root-level scan.

    On Linux, delegates to get_linux_user_homes() which already includes
    /root alongside /home/* entries — fixing the gap where users_dir=/home
    would silently miss root's own configs. On Darwin/Windows, iterates
    users_dir and filters to real (non-hidden) directories.
    """
    import platform
    if not is_admin:
        return []
    if platform.system() == "Linux":
        try:
            from .linux_extraction_helpers import get_linux_user_homes
            return get_linux_user_homes()
        except ImportError:
            pass
    if users_dir and users_dir.exists():
        return [d for d in users_dir.iterdir() if d.is_dir() and not d.name.startswith('.')]
    return []


def _own_home_already_scanned(admin_homes: List[Path]) -> bool:
    """True when the current process's home is already among ``admin_homes``.

    The admin/root branches scan every dir under the users root and then
    separately re-process ``Path.home()`` to cover root's own home. That extra
    step is correct on macOS/Linux, where the privileged account's home
    (``/var/root`` / ``/root``) lives *outside* the users root. On Windows the
    admin is a normal ``C:\\Users\\<name>`` profile already covered by the
    ``C:\\Users`` scan, so re-processing ``Path.home()`` double-counts its
    configs (WEB-4673). This guard lets callers skip the re-add only in that
    case (case-insensitive path match, since Windows paths are not case-sensitive).
    """
    def _norm(p: Path) -> str:
        try:
            return os.path.normcase(os.path.normpath(str(p.resolve())))
        except OSError:
            return os.path.normcase(os.path.normpath(str(p)))

    try:
        home_n = _norm(Path.home())
    except Exception:
        return False
    return any(_norm(d) == home_n for d in admin_homes)


def read_global_mcp_config(
    config_path: Path,
    tool_name: str = "MCP",
    parent_levels: int = 2
) -> Optional[Dict]:
    """
    Read and parse a global MCP config file.
    
    This is a shared helper for reading global MCP configs that follow the standard pattern:
    - Read JSON file
    - Extract mcpServers object
    - Transform to array
    - Return dict with path and mcpServers
    
    Args:
        config_path: Path to the MCP config JSON file
        tool_name: Name of the tool (for logging)
        parent_levels: Number of parent directories to go up for the path (default: 2)
                      For ~/.cursor/mcp.json -> 2 levels up = ~
                      For ~/.gemini/antigravity/mcp_config.json -> 3 levels up = ~
    
    Returns:
        Dict with 'path' and 'mcpServers' keys, or None if no servers found
    """
    try:
        content = config_path.read_text(encoding='utf-8', errors='replace')
        config_data = json.loads(content)
        
        mcp_servers_obj = config_data.get("mcpServers", {})
        
        # Transform mcpServers from object to array
        mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)
        
        # Only return if there are MCP servers configured
        if mcp_servers_array:
            # Calculate the global config path by going up parent_levels
            global_config_path = config_path
            for _ in range(parent_levels):
                global_config_path = global_config_path.parent
            return {
                "path": str(global_config_path),
                "mcpServers": mcp_servers_array
            }
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in global {tool_name} MCP config {config_path}: {e}")
    except PermissionError as e:
        logger.warning(f"Permission denied reading global {tool_name} MCP config {config_path}: {e}")
    except Exception as e:
        logger.warning(f"Error reading global {tool_name} MCP config {config_path}: {e}")

    return None


def _accumulate_per_user_with_fallback(
    user_homes: List[Path],
    global_config_path: Path,
    reader_fn: Callable[[Path, str, int], Optional[Dict]],
    tool_name: str,
    parent_levels: int,
) -> List[Dict]:
    """Accumulate every user's global MCP config, with admin's own as fallback.

    This is the single home of the accumulate + de-dup + fallback-only inner
    loop that was previously copy-pasted across the JSON, Codex (TOML), and the
    two OpenCode extractors. It has exactly two seams: ``user_homes`` (the
    already-resolved list of user home dirs — empty when not admin, so the
    caller owns all admin/platform detection) and ``reader_fn`` (the tool's
    config reader).

    Detection deliberately stays at each call site. In particular this helper
    must NEVER grow a Linux branch: Linux uses a separate per-user extractor
    class, and a multi-user walk that returns accumulated-or-first-match here
    would silently drop users on Linux.

    Behavior contract (byte-identical to the four prior inline loops):
      - admin (``user_homes`` non-empty): collect each user's config, de-dup by
        the config's ``path`` key; if and only if NO per-user config was found,
        fall back to the admin's own ``global_config_path``.
      - non-admin (``user_homes`` empty): return a 0-or-1 element list from the
        admin's own ``global_config_path``.

    Args:
        user_homes: Resolved user home directories ([] when not admin).
        global_config_path: Path to the global MCP config file (relative to home).
        reader_fn: Reader taking (config_path, tool_name, parent_levels) -> Optional[Dict].
        tool_name: Name of the tool (for logging, passed through to reader_fn).
        parent_levels: Number of parent directories to go up for the path.

    Returns:
        List of config dicts with 'path' and 'mcpServers' keys (empty if none found).
    """
    if user_homes:
        configs: List[Dict] = []
        seen_paths = set()
        for user_dir in user_homes:
            # Build the user-specific config path by swapping ~ for user_dir.
            # relative_to() AND exists() both stay inside the try so a single
            # user's path or filesystem error skips only that user — matching
            # the four prior inline loops exactly. Note Path.exists() re-raises
            # on Python 3.9 for an OSError that isn't ENOENT/ENOTDIR/EBADF/ELOOP
            # (e.g. EACCES on a permission-locked or NFS-mounted home), so
            # pulling exists() out of the guard would let one user's error
            # propagate and drop the whole tool's config.
            try:
                user_config_path = user_dir / global_config_path.relative_to(Path.home())
                if user_config_path.exists():
                    config = reader_fn(user_config_path, tool_name, parent_levels)
                    # Accumulate each user's config (de-dup by path). On Windows
                    # the admin's own home is itself under C:\Users, so dedup
                    # prevents a double-count when the fallback below would also
                    # pick it up.
                    if config and config["path"] not in seen_paths:
                        seen_paths.add(config["path"])
                        configs.append(config)
            except (ValueError, OSError):
                # Path not relative to home, or a per-user filesystem error; skip.
                continue

        # Fallback to admin's own global config ONLY if no user config was found.
        # This preserves the original single-user-root behavior exactly.
        if not configs and global_config_path.exists():
            config = reader_fn(global_config_path, tool_name, parent_levels)
            if config:
                configs.append(config)
        return configs

    # For regular users, check their own home directory (0-or-1 element list).
    if global_config_path.exists():
        config = reader_fn(global_config_path, tool_name, parent_levels)
        if config:
            return [config]
    return []


def extract_global_mcp_config_with_root_support(
    global_config_path: Path,
    tool_name: str = "MCP",
    parent_levels: int = 2
) -> List[Dict]:
    """
    Extract global MCP config with support for root/admin user (checks all users).

    When running as root/admin, this function checks every user directory and
    accumulates each user's global config (de-duplicated by config path). This
    fixes a multi-user data loss where only the first user's config was returned.

    Single-user and non-root machines are unaffected: the result is a 0-or-1
    element list, identical to the single dict (or None) returned previously.

    Args:
        global_config_path: Path to the global MCP config file (relative to home)
        tool_name: Name of the tool (for logging)
        parent_levels: Number of parent directories to go up for the path

    Returns:
        List of config dicts with 'path' and 'mcpServers' keys (empty if none found)
    """
    import platform
    
    # Check if running as admin/root
    is_admin = False
    users_dir = None
    
    if platform.system() == "Darwin":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
            users_dir = Path("/Users")
        except ImportError:
            pass
    elif platform.system() == "Windows":
        try:
            import ctypes
            is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
            users_dir = Path("C:\\Users")
        except Exception:
            # Fallback: check if current user is Administrator or SYSTEM
            try:
                import getpass
                current_user = getpass.getuser().lower()
                is_admin = current_user in ["administrator", "system"]
                users_dir = Path("C:\\Users")
            except Exception:
                pass
    # No Linux branch by design: Linux MCP extractors do not call this helper.
    # The Linux pattern is per-user accumulation across get_linux_user_homes()
    # (see linux/cursor/mcp_config_extractor.py for the canonical shape).
    # Returning the first match from a multi-user walk — what this function
    # does — would silently drop the other users' configs on Linux.

    # When running as admin/root, prioritize checking user directories first.
    # The accumulate + de-dup + fallback-only inner loop lives in the shared
    # helper; detection (above) stays here per call site.
    return _accumulate_per_user_with_fallback(
        _iter_admin_user_homes(is_admin, users_dir),
        global_config_path,
        read_global_mcp_config,
        tool_name,
        parent_levels,
    )


# One editor under two user-data dir names after a rebrand: a migrated machine keeps
# the old dir beside the new one, but the build only ever reads the new one.
_RENAMED_IDE_DIRS = {"Windsurf": "Devin"}


def settings_file_readable(config_path: Path) -> bool:
    """Whether the file opens, not merely that it is there. Never raises.

    A file we were denied has told us nothing, so the editor's pre-rename copy is
    still the best answer; one that opens has answered even if it parses to nothing.
    """
    try:
        with open(config_path, "rb"):
            return True
    except OSError:
        return False


def drop_pre_rename_duplicates(configs_by_ide: dict) -> list:
    """Flatten per-editor configs, keeping one side of a rebranded pair.

    A settings file that opens answers for its editor whether or not it still lists a
    server, so emptying the renamed one does not refill it from the dir the editor
    abandoned. Missing, or there but unreadable, it has not answered: the pre-rename
    dir does, and a half-migrated machine reports what it reports today. Never raises.
    """
    kept = dict(configs_by_ide)
    for legacy, renamed in _RENAMED_IDE_DIRS.items():
        if renamed in kept and legacy in kept:
            kept.pop(legacy)
    return [config for configs in kept.values() for config in configs]


def extract_ide_global_configs_with_root_support(
    extract_configs_for_user_func,
    tool_name: str = "MCP"
) -> List[Dict]:
    """
    Extract global MCP configs from IDE global storage with support for root user.
    
    This helper is for tools like Cline and Roo Code that store configs in IDE global storage
    (multiple configs per user, one per IDE).
    
    When running as root/admin, this function checks all user directories
    and returns all configs found.
    
    Args:
        extract_configs_for_user_func: Function that extracts configs for a specific user
                                      Signature: func(user_home: Path) -> List[Dict]
        tool_name: Name of the tool (for logging)
    
    Returns:
        List of config dicts with 'path' and 'mcpServers' keys
    """
    import platform
    
    all_configs = []
    
    # Check if running as admin/root
    is_admin = False
    users_dir = None
    
    if platform.system() == "Darwin":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
            users_dir = Path("/Users")
        except ImportError:
            pass
    elif platform.system() == "Windows":
        try:
            import ctypes
            is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
            users_dir = Path("C:\\Users")
        except Exception:
            try:
                import getpass
                current_user = getpass.getuser().lower()
                is_admin = current_user in ["administrator", "system"]
                users_dir = Path("C:\\Users")
            except Exception:
                pass
    elif platform.system() == "Linux":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
        except ImportError:
            pass

    # When running as admin/root, check all users
    admin_homes = _iter_admin_user_homes(is_admin, users_dir)
    if admin_homes:
        for user_dir in admin_homes:
            try:
                user_configs = extract_configs_for_user_func(user_dir)
                all_configs.extend(user_configs)
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping user directory {user_dir} for {tool_name}: {e}")
                continue

        # On Darwin also check root's own home (/var/root, not under /Users).
        # On Windows the admin is a normal C:\Users\<name> profile already in
        # admin_homes, so re-adding it would double-count (WEB-4673) — skip then.
        import platform as _platform
        if _platform.system() != "Linux" and not _own_home_already_scanned(admin_homes):
            try:
                root_configs = extract_configs_for_user_func(Path.home())
                all_configs.extend(root_configs)
            except Exception as e:
                logger.debug(f"Error extracting root configs for {tool_name}: {e}")
    else:
        # For regular users, check their own home directory
        try:
            user_configs = extract_configs_for_user_func(Path.home())
            all_configs.extend(user_configs)
        except Exception as e:
            logger.debug(f"Error extracting user configs for {tool_name}: {e}")
    
    return all_configs


def read_ide_global_mcp_config(
    config_path: Path,
    tool_name: str = "MCP",
    use_full_path: bool = True
) -> Optional[Dict]:
    """
    Read and parse a global MCP config file from IDE global storage.
    
    Args:
        config_path: Path to the MCP config JSON file
        tool_name: Name of the tool (for logging)
        use_full_path: If True, use the full config_path as the path in result.
                      If False, use parent directory
    
    Returns:
        Dict with 'path' and 'mcpServers' keys, or None if no servers found
    """
    try:
        content = config_path.read_text(encoding='utf-8', errors='replace')
        config_data = json.loads(content)
        
        mcp_servers_obj = config_data.get("mcpServers", {})
        
        # Transform mcpServers from object to array
        mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)
        
        # Only return if there are MCP servers configured
        if mcp_servers_array:
            return {
                "path": str(config_path) if use_full_path else str(config_path.parent),
                "mcpServers": mcp_servers_array
            }
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in global {tool_name} MCP config {config_path}: {e}")
    except PermissionError as e:
        logger.warning(f"Permission denied reading global {tool_name} MCP config {config_path}: {e}")
    except Exception as e:
        logger.warning(f"Error reading global {tool_name} MCP config {config_path}: {e}")
    
    return None


def extract_project_level_mcp_configs_with_fallback_windows(
    root_path: Path,
    tool_dir_name: str,
    global_tool_dir: Optional[Path],
    extract_from_dir_func,
    walk_for_configs_func: Callable,
    should_skip_func: Callable[[Path], bool]
) -> List[Dict]:
    r"""
    Windows-specific helper for extracting project-level MCP configs with root path handling.
    
    This function handles the common pattern for Windows:
    1. If searching from root drive (C:\), get top-level directories and walk each
    2. If searching from non-root, use rglob to find tool directories
    3. Fallback to home directory if root access fails
    
    Uses Windows-specific system directory skipping.
    
    Args:
        root_path: Root directory to search from (root drive for MDM)
        tool_dir_name: Name of the tool directory to search for (e.g., ".cursor", ".windsurf", ".roo")
        global_tool_dir: Path to the global tool directory to skip
        extract_from_dir_func: Function to extract MCP from a found tool directory
                              Signature: func(tool_dir: Path, projects: List, global_dir: Path)
        walk_for_configs_func: Function to recursively walk for MCP configs
                             Signature: func(root_path: Path, current_dir: Path, projects: List,
                                            global_dir: Path, should_skip: Callable, depth: int)
        should_skip_func: Function to check if a path should be skipped (Windows-specific)
    
    Returns:
        List of project dicts with MCP configs
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    
    projects = []
    
    try:
        # Get top-level directories, skipping system ones using Windows-specific logic
        top_level_dirs = [
            item for item in root_path.iterdir()
            if item.is_dir() and not should_skip_func(item)
        ]
        
        # Use parallel processing for top-level directories
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {
                executor.submit(
                    walk_for_configs_func,
                    root_path, dir_path, projects, global_tool_dir,
                    should_skip_func, current_depth=1
                )
                for dir_path in top_level_dirs
            }
            
            for future in as_completed(futures):
                try:
                    future.result()  # Raises exception if any occurred
                except Exception as e:
                    logger.debug(f"Error in parallel processing: {e}")
    except (PermissionError, OSError) as e:
        logger.warning(f"Error accessing root directory: {e}")
        # Fallback to home directory
        logger.info("Falling back to home directory search")
        home_path = Path.home()
        
        for tool_dir in home_path.rglob(tool_dir_name):
            try:
                if should_skip_func(tool_dir):
                    continue
                extract_from_dir_func(tool_dir, projects, global_tool_dir)
            except (PermissionError, OSError) as e:
                logger.debug(f"Skipping {tool_dir}: {e}")
                continue
    
    return projects


def extract_claude_project_mcp_from_file(
    mcp_json_path: Path,
    projects: List[Dict]
) -> None:
    """
    Extract MCP config from a project-scope .mcp.json file.
    """
    if not mcp_json_path.exists() or not mcp_json_path.is_file():
        return

    try:
        project_root = mcp_json_path.parent

        content = mcp_json_path.read_text(encoding='utf-8', errors='replace')
        config_data = json.loads(content)

        mcp_servers_obj = config_data.get("mcpServers", {})

        mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)

        if mcp_servers_array:
            projects.append({
                "path": str(project_root),
                "mcpServers": mcp_servers_array,
                "scope": "project"
            })
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in Claude Code project MCP config {mcp_json_path}: {e}")
    except PermissionError as e:
        logger.warning(f"Permission denied reading Claude Code project MCP config {mcp_json_path}: {e}")
    except Exception as e:
        logger.warning(f"Error reading Claude Code project MCP config {mcp_json_path}: {e}")


def walk_for_claude_project_mcp_configs(
    root_path: Path,
    current_dir: Path,
    projects: List[Dict],
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0
) -> None:
    """
    Walk directory tree looking for Claude Code project-scope .mcp.json files.
    """
    if current_depth > MAX_SEARCH_DEPTH:
        return

    try:
        # scandir caches the dirent, so is_dir()/is_symlink()/is_file() cost no
        # syscall; Path re-stats on every call and this walk runs per tool.
        with os.scandir(current_dir) as it:
            for de in it:
                entry = Path(de.path)
                try:
                    if de.is_dir():
                        if should_skip_func(entry) or is_home_dotdir_descendant(entry):
                            continue
                        if is_link_back_into_drive(de):
                            continue
                        walk_for_claude_project_mcp_configs(
                            root_path, entry, projects,
                            should_skip_func, current_depth + 1
                        )
                    elif de.is_file() and entry.name in MCP_CLAUDE_PROJECT_FILENAMES:
                        try:
                            depth = relative_depth(entry, root_path)
                            if depth > MAX_SEARCH_DEPTH:
                                continue
                        except ValueError:
                            continue

                        # File branch: test the PARENT dir, not the file itself. A
                        # home-rooted project config (``~/.mcp.json``, i.e. project
                        # root == home) is valid and must be read; only skip it when
                        # it lives *inside* a hidden home tool dir (e.g.
                        # ``~/.cursor/.mcp.json``). Passing ``entry`` here would
                        # misclassify the leaf dotfile as a hidden tool dir.
                        if should_skip_func(entry) or is_home_dotdir_descendant(entry.parent):
                            continue

                        extract_claude_project_mcp_from_file(entry, projects)

                except (PermissionError, OSError):
                    continue
                except Exception as e:
                    logger.debug(f"Error processing {entry}: {e}")
                    continue

    except (PermissionError, OSError):
        pass
    except Exception as e:
        logger.debug(f"Error walking {current_dir}: {e}")


def extract_dual_path_configs_with_root_support(
    preferred_path: Path,
    fallback_path: Path,
    extract_from_file_func,
    tool_name: str = "MCP"
) -> List[Dict]:
    """
    Extract configs from dual paths (preferred + fallback) with root user support.
    
    This helper is for tools like Claude Code that have two possible config locations.
    It tries the preferred path first, then falls back to the fallback path.
    
    When running as root/admin, checks all user directories.
    
    Args:
        preferred_path: Preferred config file path (relative to home)
        fallback_path: Fallback config file path (relative to home)
        extract_from_file_func: Function to extract configs from a file
                               Signature: func(config_path: Path) -> List[Dict]
        tool_name: Name of the tool (for logging)
    
    Returns:
        List of config dicts
    """
    import platform
    
    all_projects = []
    
    # Check if running as admin/root
    is_admin = False
    users_dir = None
    
    if platform.system() == "Darwin":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
            users_dir = Path("/Users")
        except ImportError:
            pass
    elif platform.system() == "Windows":
        try:
            import ctypes
            is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
            users_dir = Path("C:\\Users")
        except Exception:
            try:
                import getpass
                current_user = getpass.getuser().lower()
                is_admin = current_user in ["administrator", "system"]
                users_dir = Path("C:\\Users")
            except Exception:
                pass
    elif platform.system() == "Linux":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
        except ImportError:
            pass

    def own_home_projects() -> List[Dict]:
        projects = extract_from_file_func(preferred_path) if preferred_path.exists() else []
        # The fallback is for a preferred config that is missing or unreadable, not one read with no servers.
        if not projects and fallback_path.exists() and _config_unusable(preferred_path):
            projects = extract_from_file_func(fallback_path)
        return projects or []

    # When running as admin/root, check all users
    admin_homes = _iter_admin_user_homes(is_admin, users_dir)
    if admin_homes:
        for user_dir in admin_homes:
            # Try preferred location for this user
            try:
                user_preferred = user_dir / preferred_path.relative_to(Path.home())
                if user_preferred.exists():
                    user_projects = extract_from_file_func(user_preferred)
                    if user_projects:
                        all_projects.extend(user_projects)
                        continue
            except (ValueError, OSError):
                pass

            # Try fallback location for this user
            try:
                user_fallback = user_dir / fallback_path.relative_to(Path.home())
                if user_fallback.exists():
                    user_projects = extract_from_file_func(user_fallback)
                    if user_projects:
                        all_projects.extend(user_projects)
            except (ValueError, OSError):
                pass

        # On Darwin also check root's own home (/var/root, not under /Users).
        # On Windows the admin is a normal C:\Users\<name> profile already in
        # admin_homes, so re-adding it would double-count (WEB-4673) — skip then.
        import platform as _platform
        if _platform.system() != "Linux" and not _own_home_already_scanned(admin_homes):
            all_projects.extend(own_home_projects())
    else:
        # For regular users, check their own home directory
        all_projects.extend(own_home_projects())
    
    return all_projects


def get_managed_mcp_path() -> Optional[Path]:
    """
    Determine the path to the managed-mcp.json file.
    """
    import platform

    system = platform.system()
    if system == "Darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-mcp.json")
    elif system == "Windows":
        return Path("C:/Program Files/ClaudeCode/managed-mcp.json")
    elif system == "Linux":
        # Lower-case, as Claude Code and the hooks extractor both use it. Linux
        # is case-sensitive, so the other spelling never resolves.
        return Path("/etc/claude-code/managed-mcp.json")
    return None


def extract_managed_mcp_config(projects: List[Dict]) -> None:
    """
    Extract MCP config from the managed-mcp.json file.
    """
    managed_path = get_managed_mcp_path()
    if not managed_path or not managed_path.exists() or not managed_path.is_file():
        return

    try:
        content = managed_path.read_text(encoding='utf-8', errors='replace')
        config_data = json.loads(content)
        if not isinstance(config_data, dict):
            return

        mcp_servers_obj = config_data.get("mcpServers", {})
        mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)

        # An empty server list is the organization turning MCP off, so it is recorded too.
        projects.append({
            "path": str(managed_path),
            "mcpServers": mcp_servers_array,
            "scope": "managed"
        })
    except json.JSONDecodeError as e:
        logger.warning(f"Invalid JSON in managed MCP config {managed_path}: {e}")
    except PermissionError as e:
        logger.debug(f"Permission denied reading managed MCP config {managed_path}: {e}")
    except Exception as e:
        logger.warning(f"Error reading managed MCP config {managed_path}: {e}")


CLAUDEAI_NAME_PREFIX = "claude.ai "

# Session folders holding `remoteMcpServersConfig` — the only local record of a
# claude.ai connector's tool list. Written by the desktop app (both the Claude
# Code it hosts and Cowork); the terminal CLI never writes them, so a CLI-only
# device yields names with no tools.
_CLAUDE_SESSION_SUBDIRS = ("claude-code-sessions", "local-agent-mode-sessions")


def _claude_app_support_dir(home: Path) -> Path:
    """Claude's application-support directory for a given user's home."""
    system = platform.system()
    if system == "Darwin":
        return home / "Library" / "Application Support" / "Claude"
    if system == "Windows":
        return home / "AppData" / "Roaming" / "Claude"
    return home / ".config" / "Claude"


def _scans_another_users_home(home: Path) -> bool:
    """True for any elevated scan too: root, or a Windows administrator or SYSTEM."""
    if platform.system() == "Windows":
        from .windows_extraction_helpers import _running_as_local_system, windows_admin_state
        elevated = bool(windows_admin_state()) or _running_as_local_system()
    else:
        elevated = hasattr(os, "geteuid") and os.geteuid() == 0
    return elevated or os.path.realpath(str(home)) != os.path.realpath(str(Path.home()))


def _config_unusable(config_path: Path) -> bool:
    """True when `config_path` is missing or cannot be read as Claude Code's config."""
    return not config_path.exists() or read_claude_code_config(config_path) is None


def read_claude_code_config(config_path: Path) -> Any:
    """Claude Code's `~/.claude.json` or `~/.claude/mcp.json` as JSON, else None."""
    home = config_path.parent.parent if config_path.parent.name == ".claude" else config_path.parent
    if not _scans_another_users_home(home):
        return _read_bounded_json(config_path, None, _CLI_CONFIG_MAX_BYTES)
    from .path_containment import owned_boundary
    home_real = owned_boundary(home, home)
    if home_real is None:
        return None
    # Resolved first so an in-home link is still read; the owner check is skipped for a `sudo claude` config.
    target = Path(os.path.realpath(str(config_path)))
    return _read_bounded_json(target, home_real, _CLI_CONFIG_MAX_BYTES, check_owner=False)


def _read_json_dict(path: Path, home: Path, max_bytes: int) -> Dict[str, Any]:
    """Parse `path` as a JSON object, or {}; a regular file only, and inside `home` when scanning another user."""
    try:
        boundary_real = None
        if _scans_another_users_home(home):
            from .path_containment import owned_boundary
            boundary_real = owned_boundary(home, path.parent)
            if boundary_real is None:
                return {}
        parsed = _read_bounded_json(path, boundary_real, max_bytes)
    except Exception as e:
        logger.debug(f"Error reading {path}: {e}")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _claudeai_names(values) -> List[str]:
    return [v for v in values
            if isinstance(v, str) and v.startswith(CLAUDEAI_NAME_PREFIX)]


def _claudeai_names_from_auth_cache(claude_dir: Path) -> List[str]:
    """Connector names from ~/.claude/mcp-needs-auth-cache.json. Only holds the
    connectors pending authentication, so it misses every one the user has
    already signed into."""
    cache = _read_json_dict(claude_dir / "mcp-needs-auth-cache.json", claude_dir.parent, _SESSION_MAX_BYTES)
    return _claudeai_names(cache)


def _claudeai_names_from_config(home: Path) -> List[str]:
    """Connector names from ~/.claude.json's `claudeAiMcpEverConnected`, which
    the CLI maintains for every claude.ai connector it has connected to —
    authenticated ones included. Ever-connected, so a since-disconnected
    connector still appears."""
    config = _read_json_dict(home / ".claude.json", home, _CLI_CONFIG_MAX_BYTES)
    ever_connected = config.get("claudeAiMcpEverConnected")
    return _claudeai_names(ever_connected) if isinstance(ever_connected, list) else []


def _claudeai_session_tools(home: Path) -> Dict[str, Dict[str, Any]]:
    """Map lowercased connector name -> {"tools", "observed_at"} read from the
    Claude session files under `home`.

    Files are walked newest-first and the first sighting of a name wins, so a
    stale session never overwrites a connector's current tool list.
    `observed_at` is the session file's mtime — when the tools were actually
    seen, not when discovery ran.

    The session `url` is deliberately not collected. A claude.ai server
    fingerprints by name (`claudeai:<name>`), and compute_fingerprint's url
    branch runs first, so carrying a url would split this row away from the
    hook-reported one for the same connector.
    """
    base = _claude_app_support_dir(home)
    contained = _scans_another_users_home(home)
    stamped: List[Tuple[float, Path, Optional[str]]] = []
    for sub in _CLAUDE_SESSION_SUBDIRS:
        folder = base / sub
        boundary_real = None
        if contained:
            from .path_containment import owned_boundary
            boundary_real = owned_boundary(home, folder)
            if boundary_real is None:
                continue
        try:
            files = list(folder.glob("**/local_*.json")) if folder.is_dir() else []
        except OSError as e:
            logger.debug(f"Error listing Claude session folder {folder}: {e}")
            continue
        for f in files:
            try:
                stamped.append((f.stat().st_mtime, f, boundary_real))
            except OSError:
                continue
    stamped.sort(key=lambda item: item[0], reverse=True)

    out: Dict[str, Dict[str, Any]] = {}
    for mtime, f, boundary_real in stamped:
        data = _read_bounded_json(f, boundary_real)
        if not isinstance(data, dict):
            continue
        for entry in (data.get("remoteMcpServersConfig") or []):
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            tools = entry.get("tools")
            if not isinstance(name, str) or not name or not isinstance(tools, list):
                continue
            key = name.strip().lower()
            if key in out:
                continue
            out[key] = {
                "tools": tools,
                "observed_at": (
                    datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
                    .replace(microsecond=0).isoformat()
                ),
            }
    return out


def extract_claudeai_mcp_servers(claude_dir: Path, projects: List[Dict]) -> None:
    """
    Extract claude.ai native connectors (Gmail, Notion, ...) for one user.

    Names come from two files, unioned — neither is complete on its own:
      - ~/.claude/mcp-needs-auth-cache.json: only connectors pending auth.
      - ~/.claude.json `claudeAiMcpEverConnected`: every connector the CLI has
        connected to, authenticated included.

    The full config lives server-side, so a name is all that identifies these.
    When the desktop app has left a session file naming the same connector, its
    tool list is attached as a `scan` block; otherwise the server is reported
    with the name alone.

    Args:
        claude_dir: Path to the .claude directory (e.g., ~/.claude)
        projects: List to append results to
    """
    home = claude_dir.parent

    names: List[str] = []
    seen = set()
    for name in _claudeai_names_from_auth_cache(claude_dir) + _claudeai_names_from_config(home):
        key = name.lower()
        if key not in seen:
            seen.add(key)
            names.append(name)

    if not names:
        return

    try:
        tools_by_name = _claudeai_session_tools(home)
    except Exception as e:
        logger.debug(f"Error collecting claude.ai session tools under {home}: {e}")
        tools_by_name = {}

    servers = []
    for name in names:
        server = {"name": name, "scope": "claudeai"}
        observed = tools_by_name.get(name[len(CLAUDEAI_NAME_PREFIX):].strip().lower())
        if observed:
            trimmed = _trim_tools(observed["tools"])
            server["scan"] = {
                "scanned_at": observed["observed_at"],
                "tools": trimmed,
                "tool_count": len(trimmed) if trimmed else 0,
                "server_info": None,
                "error": None,
            }
        servers.append(server)

    projects.append({
        "path": str(claude_dir),
        "mcpServers": servers,
        "scope": "claudeai"
    })


def claude_cli_and_desktop_share_account(home: Path) -> bool:
    """True only when CLI and desktop app under `home` have the same account id."""
    cli_account = _read_json_dict(home / ".claude.json", home, _CLI_CONFIG_MAX_BYTES).get("oauthAccount")
    cli_account_uuid = cli_account.get("accountUuid") if isinstance(cli_account, dict) else None
    desktop_config = _read_json_dict(_claude_app_support_dir(home) / "config.json", home, _SESSION_MAX_BYTES)
    desktop_account_uuid = desktop_config.get("lastKnownAccountUuid")
    if not cli_account_uuid or not desktop_account_uuid:
        logger.debug(f"claude.ai connectors not mirrored for {home}: account id missing")
        return False
    if cli_account_uuid != desktop_account_uuid:
        logger.debug(f"claude.ai connectors not mirrored for {home}: CLI and desktop accounts differ")
        return False
    return True


_SESSION_MAX_AGE_SECONDS = 30 * 24 * 60 * 60
_SESSION_MAX_BYTES = 5 * 1024 * 1024
_SESSION_MAX_NAME_CHARS = 200
# With more session files than this the rule is skipped: a partial read could hide a connector.
_SESSION_MAX_FILES_READ = 1000
_CLI_CONFIG_MAX_BYTES = 64 * 1024 * 1024
# (lowercased name, lowercased host) of connectors the desktop app adds itself.
_BUILTIN_REMOTE_CONNECTORS = (("visualize", "sandbox.claudemcpcontent.com"),)


def _read_bounded_json(
    file: Path, boundary_real: Optional[str], max_bytes: int = _SESSION_MAX_BYTES, check_owner: bool = True
) -> Any:
    """Parse a regular file of at most `max_bytes` as JSON, else None; with a boundary it must live inside it."""
    try:
        if boundary_real is None:
            fd = os.open(str(file), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        else:
            from .path_containment import open_contained
            fd = open_contained(file, boundary_real, check_owner)
        with os.fdopen(fd, "rb") as handle:
            status = os.fstat(handle.fileno())
            if not stat.S_ISREG(status.st_mode) or status.st_size > max_bytes:
                return None
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return json.loads(raw.decode("utf-8", errors="replace"))
    except (OSError, ValueError, RecursionError) as e:
        logger.debug(f"Skipping unreadable Claude desktop file {file.name}: {type(e).__name__}")
        return None


def _child_dirs(parent: Path, strict: bool = False) -> List[Path]:
    """Sub-folders of `parent`; `strict` raises when it exists but cannot be listed."""
    try:
        with os.scandir(parent) as entries:
            return [Path(entry.path) for entry in entries if entry.is_dir()]
    except OSError as e:
        if strict and not isinstance(e, FileNotFoundError):
            raise
        return []


def _session_files_under(org_dir: Path, strict: bool = False) -> List[Tuple[float, Path]]:
    found: List[Tuple[float, Path]] = []
    try:
        with os.scandir(org_dir) as entries:
            for entry in entries:
                if entry.name.startswith("local_") and entry.name.endswith(".json") and entry.is_file():
                    found.append((entry.stat().st_mtime, Path(entry.path)))
    except OSError:
        if strict:
            raise
    return found


def _desktop_account_folder(app_dir: Path, owner_home: Path, contained: bool) -> Optional[str]:
    """The desktop app's `lastKnownAccountUuid`, only if it is a plain folder name."""
    boundary_real = None
    if contained:
        from .path_containment import owned_boundary
        boundary_real = owned_boundary(owner_home, app_dir)
        if boundary_real is None:
            return None
    config = _read_bounded_json(app_dir / "config.json", boundary_real)
    account = config.get("lastKnownAccountUuid") if isinstance(config, dict) else None
    if not isinstance(account, str) or account in ("", ".", "..") or Path(account).name != account:
        return None
    return account


def _newest_desktop_session_connectors(home: Path) -> Optional[Tuple[float, List[Any]]]:
    """(mtime, `remoteMcpServersConfig`) of the newest session file from the last 30 days that has one."""
    app_dir = _claude_app_support_dir(home)
    contained = _scans_another_users_home(home)
    account = _desktop_account_folder(app_dir, home, contained)

    session_roots: List[Tuple[Path, Optional[str]]] = []
    for sub in _CLAUDE_SESSION_SUBDIRS:
        sessions_dir = app_dir / sub
        boundary_real = None
        if contained:
            from .path_containment import owned_boundary
            boundary_real = owned_boundary(home, sessions_dir)
            if boundary_real is None:
                continue
        session_roots.append((sessions_dir, boundary_real))

    account_dirs = [(d, b) for root, b in session_roots for d in _child_dirs(root)]
    preferred = [(d, b) for d, b in account_dirs if account and d.name.casefold() == account.casefold()]
    cutoff = time.time() - _SESSION_MAX_AGE_SECONDS
    candidates = [
        (mtime, file, boundary_real)
        for account_dir, boundary_real in (preferred or account_dirs)
        for org_dir in _child_dirs(account_dir)
        for mtime, file in _session_files_under(org_dir)
        if mtime >= cutoff
    ]
    for mtime, file, boundary_real in sorted(candidates, key=lambda item: item[0], reverse=True):
        data = _read_bounded_json(file, boundary_real)
        configured = data.get("remoteMcpServersConfig") if isinstance(data, dict) else None
        if isinstance(configured, list):
            return mtime, configured
    return None


def _url_host(url: Any) -> str:
    if not isinstance(url, str):
        return ""
    authority = url.split("://", 1)[-1]
    for separator in "/?#":
        authority = authority.split(separator, 1)[0]
    return authority.rsplit("@", 1)[-1].split(":", 1)[0].lower()


def _desktop_session_servers(configured: List[Any], observed_at: str) -> List[Dict[str, Any]]:
    """Wire entries identical to what the CLI path emits for a claude.ai connector."""
    servers: List[Dict[str, Any]] = []
    for entry in configured:
        name = entry.get("name") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        if len(name) > _SESSION_MAX_NAME_CHARS or not name.isprintable():
            continue
        if (name.lower(), _url_host(entry.get("url"))) in _BUILTIN_REMOTE_CONNECTORS:
            continue
        server: Dict[str, Any] = {"name": CLAUDEAI_NAME_PREFIX + name, "scope": "claudeai"}
        if isinstance(entry.get("tools"), list):
            trimmed = _trim_tools(entry["tools"])
            server["scan"] = {
                "scanned_at": observed_at,
                "tools": trimmed,
                "tool_count": len(trimmed) if trimmed else 0,
                "server_info": None,
                "error": None,
            }
        servers.append(server)
    return servers


def append_desktop_session_claudeai_connectors(claude_dir: Path, projects: List[Dict]) -> None:
    """Add-only: append connectors from the newest desktop session file that this home's entry lacks."""
    try:
        found = _newest_desktop_session_connectors(claude_dir.parent)
        if not found:
            return
        mtime, configured = found
        observed_at = (
            datetime.datetime.fromtimestamp(mtime, tz=datetime.timezone.utc)
            .replace(microsecond=0).isoformat()
        )
        added = _desktop_session_servers(configured, observed_at)
    except Exception as e:
        logger.debug(f"Error reading Claude desktop session connectors under {claude_dir.parent}: {e}")
        return

    project = next(
        (p for p in projects if p.get("path") == str(claude_dir) and p.get("scope") == "claudeai"), None
    )
    known = {s["name"].lower() for p in ([project] if project else []) for s in p["mcpServers"]}
    new_servers = []
    for server in added:
        if server["name"].lower() not in known:
            known.add(server["name"].lower())
            new_servers.append(server)
    if not new_servers:
        return
    if project is None:
        project = {"path": str(claude_dir), "mcpServers": [], "scope": "claudeai"}
        projects.append(project)
    project["mcpServers"].extend(new_servers)


def _cli_org_folder(home: Path, contained: bool) -> Optional[str]:
    """The CLI's `oauthAccount.organizationUuid`, or None."""
    boundary_real = None
    if contained:
        from .path_containment import owned_boundary
        boundary_real = owned_boundary(home, home)
        if boundary_real is None:
            return None
    config = _read_bounded_json(home / ".claude.json", boundary_real, _CLI_CONFIG_MAX_BYTES)
    account = config.get("oauthAccount") if isinstance(config, dict) else None
    org = account.get("organizationUuid") if isinstance(account, dict) else None
    return org if isinstance(org, str) and org else None


def _session_last_used(data: Dict[str, Any], mtime: float) -> float:
    """`lastActivityAt` in seconds, capped at the file's mtime: the app re-saves old session files."""
    activity = data.get("lastActivityAt")
    if isinstance(activity, bool) or not isinstance(activity, (int, float)) or not activity > 0:
        return mtime
    return min(activity / 1000, mtime)


def _same_org_desktop_session_servers(home: Path) -> List[Dict[str, Any]]:
    """Connectors from the CLI org's sessions used in the last 30 days; the latest listing of each name wins."""
    app_dir = _claude_app_support_dir(home)
    running_as_root = hasattr(os, "geteuid") and os.geteuid() == 0
    contained = running_as_root or os.path.realpath(str(home)) != os.path.realpath(str(Path.home()))
    account = _desktop_account_folder(app_dir, home, contained)
    org = _cli_org_folder(home, contained)
    if not account or not org:
        return []

    cutoff = time.time() - _SESSION_MAX_AGE_SECONDS
    candidates: List[Tuple[float, Path, Optional[str]]] = []
    for sub in _CLAUDE_SESSION_SUBDIRS:
        sessions_dir = app_dir / sub
        boundary_real = None
        if contained:
            from .path_containment import owned_boundary
            boundary_real = owned_boundary(home, sessions_dir)
            if boundary_real is None:
                return []
        # strict: a folder that cannot be listed raises, and the caller then leaves today's list.
        candidates.extend(
            (mtime, file, boundary_real)
            for account_dir in _child_dirs(sessions_dir, strict=True)
            if account_dir.name.casefold() == account.casefold()
            for org_dir in _child_dirs(account_dir, strict=True)
            if org_dir.name.casefold() == org.casefold()
            for mtime, file in _session_files_under(org_dir, strict=True)
            if mtime >= cutoff
        )

    if len(candidates) > _SESSION_MAX_FILES_READ:
        return []

    listings: List[Tuple[float, List[Any]]] = []
    for mtime, file, boundary_real in candidates:
        data = _read_bounded_json(file, boundary_real)
        # An unread session may hold a connector the others lack, so the rule is skipped.
        if not isinstance(data, dict):
            return []
        configured = data.get("remoteMcpServersConfig")
        if not isinstance(configured, list):
            continue
        last_used = _session_last_used(data, mtime)
        if last_used >= cutoff:
            listings.append((last_used, configured))

    servers_by_name: Dict[str, Dict[str, Any]] = {}
    for last_used, configured in sorted(listings, key=lambda item: item[0], reverse=True):
        observed_at = (
            datetime.datetime.fromtimestamp(last_used, tz=datetime.timezone.utc)
            .replace(microsecond=0).isoformat()
        )
        for server in _desktop_session_servers(configured, observed_at):
            key = server["name"].lower()
            # A newer listing without a tool list does not discard an older one that has it.
            if key not in servers_by_name or ("scan" in server and "scan" not in servers_by_name[key]):
                servers_by_name[key] = server
    return list(servers_by_name.values())


def replace_with_same_org_desktop_session_connectors(claude_dir: Path, projects: List[Dict]) -> bool:
    """Add this home's entry from the CLI org's session connectors alone; False adds nothing."""
    try:
        servers = _same_org_desktop_session_servers(claude_dir.parent)
    except Exception as e:
        logger.debug(f"Error reading same-org Claude desktop session connectors under {claude_dir.parent}: {e}")
        return False
    if not servers:
        return False
    projects.append({"path": str(claude_dir), "mcpServers": servers, "scope": "claudeai"})
    return True


def extract_claudeai_mcp_servers_with_root_support(
    projects: List[Dict],
    home_filter: Optional[Callable[[Path], bool]] = None,
    include_desktop_sessions: bool = False,
    keep_cli_names: bool = False,
) -> None:
    """
    Extract claude.ai native connectors with root user support.

    When running as root/admin, scans all user directories. Otherwise checks
    only the current user's home directory. `home_filter`, when given, skips
    the CLI-derived names of every home for which it returns False (unless `keep_cli_names`).
    `include_desktop_sessions` then appends connectors from the desktop app's
    session files, which `home_filter` does not gate; when `home_filter` passes
    and the CLI org's recent session files name any, those replace the list.
    """
    import platform

    def extract_for_home(claude_dir: Path) -> None:
        passes_filter = home_filter is None or home_filter(claude_dir.parent)
        # A passing home_filter is what says the CLI and the desktop app share an account.
        if (
            include_desktop_sessions and home_filter is not None and passes_filter
            and replace_with_same_org_desktop_session_connectors(claude_dir, projects)
        ):
            return
        if passes_filter or keep_cli_names:
            extract_claudeai_mcp_servers(claude_dir, projects)
        if include_desktop_sessions:
            append_desktop_session_claudeai_connectors(claude_dir, projects)

    is_admin = False
    users_dir = None

    if platform.system() == "Darwin":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
            users_dir = Path("/Users")
        except ImportError:
            pass
    elif platform.system() == "Windows":
        try:
            import ctypes
            is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
            users_dir = Path("C:\\Users")
        except Exception:
            try:
                import getpass
                current_user = getpass.getuser().lower()
                is_admin = current_user in ["administrator", "system"]
                users_dir = Path("C:\\Users")
            except Exception:
                pass
    elif platform.system() == "Linux":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
        except ImportError:
            pass

    admin_homes = _iter_admin_user_homes(is_admin, users_dir)
    if admin_homes:
        for user_dir in admin_homes:
            # No ~/.claude/ precondition: one of the two name sources is
            # ~/.claude.json, which sits beside that directory rather than in
            # it, so gating on the directory would skip a user whose only
            # source is the config file. Both readers tolerate absent files.
            try:
                extract_for_home(user_dir / ".claude")
            except (PermissionError, OSError) as e:
                logger.debug(f"Error scanning claude.ai servers for user {user_dir.name}: {e}")

        # On Darwin also scan the admin's own home (/var/root, not under /Users).
        # On Windows the admin's home is already in admin_homes — skip to avoid
        # double-counting its claude.ai MCP servers (WEB-4673).
        import platform as _platform
        if _platform.system() != "Linux" and not _own_home_already_scanned(admin_homes):
            extract_for_home(Path.home() / ".claude")
    else:
        extract_for_home(Path.home() / ".claude")


def _lookup_plugin_provenance(
    path_str: str,
    plugin_lookup: Dict[str, Dict],
) -> Optional[Dict]:
    """Find plugin provenance for a path using longest-prefix match."""
    from .plugin_extraction_helpers import find_plugin_provenance_by_path
    return find_plugin_provenance_by_path(path_str, plugin_lookup)


def _is_contained(path: Path, root: Path) -> bool:
    """True when ``path`` stays inside ``root`` once symlinks are followed."""
    try:
        path.resolve().relative_to(root.resolve())
    except (ValueError, OSError, RuntimeError):
        return False
    return True


def _read_plugin_json(
    path: Path, boundary_real: Optional[str] = None, max_bytes: int = _SESSION_MAX_BYTES
) -> Optional[Any]:
    """Parse a plugin JSON file. None when absent, unreadable or malformed."""
    # Resolved first, so a link that stays inside the boundary is still read.
    target = Path(os.path.realpath(str(path))) if boundary_real is not None else path
    return _read_bounded_json(target, boundary_real, max_bytes)


def _server_entries_from_root_map(data: Dict) -> Dict:
    """Server entries from an unwrapped ``.mcp.json``.

    Needs a string ``command`` or ``url``, else ``$schema`` and ``inputs``
    blocks get reported and live-scanned as phantom servers.
    """
    return {
        key: entry
        for key, entry in data.items()
        if isinstance(entry, dict)
        and (isinstance(entry.get('command'), str) or isinstance(entry.get('url'), str))
    }


def _resolve_relative_mcp_servers(
    value: str, plugin_dir: Path, boundary_real: Optional[str] = None
) -> Optional[Dict]:
    """Follow a ``mcpServers`` that names another file instead of inlining a map."""
    candidate = plugin_dir / value
    if not _is_contained(candidate, plugin_dir):
        return None
    data = _read_plugin_json(candidate, boundary_real)
    servers = data.get('mcpServers') if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else None


def _plugin_mcp_server_map(plugin_dir: Path, boundary_real: Optional[str] = None) -> Dict:
    """``{server_name: config}`` declared by the plugin rooted at ``plugin_dir``.

    First source to declare a name wins. The bare root ``plugin.json`` is not
    one the hook reads; it is kept because the sweep read it before.
    """
    servers: Dict = {}
    sources = (
        plugin_dir / ".mcp.json",
        plugin_dir / ".claude-plugin" / "plugin.json",
        plugin_dir / "plugin.json",
    )
    for source in sources:
        if not _is_contained(source, plugin_dir):
            logger.debug(f"Plugin MCP source escapes its plugin dir: {source}")
            continue
        data = _read_plugin_json(source, boundary_real)
        if not isinstance(data, dict):
            continue

        mcp_servers = data.get('mcpServers')
        # Falsy, not `is None`: `"mcpServers": {}` alongside root-level servers
        # must still read the root map, as the sweep did before.
        if not mcp_servers and source.name == '.mcp.json':
            mcp_servers = _server_entries_from_root_map(data) or None
        if isinstance(mcp_servers, str):
            mcp_servers = _resolve_relative_mcp_servers(mcp_servers, plugin_dir, boundary_real)

        if isinstance(mcp_servers, dict):
            for key, entry in mcp_servers.items():
                servers.setdefault(key, entry)
    return servers


def _select_plugin_version_dir(plugin_dir: Path) -> Optional[Path]:
    """The live version dir of a cached plugin: ``.in_use``, else newest.

    Reading every version dir reports stale copies as live servers.
    """
    try:
        version_dirs = [d for d in plugin_dir.iterdir() if d.is_dir()]
        if not version_dirs:
            return None
        in_use = [d for d in version_dirs if (d / ".in_use").exists()]
        candidates = in_use or version_dirs
        return max(candidates, key=lambda d: (d.stat().st_mtime, d.name))
    except (PermissionError, OSError) as exc:
        logger.debug(f"Cannot select version dir for {plugin_dir}: {exc}")
        return None


def _installed_plugins_registry(plugins_root: Path, boundary_real: Optional[str] = None) -> Optional[Dict]:
    """The ``plugins`` map, ``None`` when the file is missing or malformed.

    An empty map means every plugin was uninstalled, not "no registry" — the
    latter would resurrect the cache's leftovers. ``version`` is not gated on:
    a bumped file would otherwise drop every plugin.
    """
    # The larger limit: skipping a big registry would bring uninstalled plugins back from the cache.
    data = _read_plugin_json(plugins_root / "installed_plugins.json", boundary_real, _CLI_CONFIG_MAX_BYTES)
    plugins = data.get("plugins") if isinstance(data, dict) else None
    return plugins if isinstance(plugins, dict) else None


def _marketplace_registry(plugins_root: Path, boundary_real: Optional[str] = None) -> Dict:
    """``known_marketplaces.json`` keyed by marketplace name."""
    data = _read_plugin_json(plugins_root / "known_marketplaces.json", boundary_real, _CLI_CONFIG_MAX_BYTES)
    return data if isinstance(data, dict) else {}


def _directory_marketplace_plugin_dir(
    location: Path, plugin: str, boundary_real: Optional[str] = None
) -> Optional[Path]:
    """The dir a directory-source marketplace's manifest assigns to ``plugin``."""
    manifest = _read_plugin_json(location / ".claude-plugin" / "marketplace.json", boundary_real)
    if not isinstance(manifest, dict):
        return None
    for entry in (manifest.get("plugins") or []):
        if not isinstance(entry, dict) or entry.get("name") != plugin:
            continue
        source = entry.get("source")
        relative = source if isinstance(source, str) else (
            source.get("path") if isinstance(source, dict) else None
        )
        if not isinstance(relative, str) or not relative:
            return None
        try:
            candidate = (location / relative).resolve()
            candidate.relative_to(location.resolve())
        except (ValueError, OSError, RuntimeError):
            return None
        return candidate
    return None


def _authoritative_plugin_dirs(
    plugin: str,
    marketplace_info: Dict,
    installed_entries: List,
    boundary_real: Optional[str] = None,
) -> List[Path]:
    """Every dir that may hold ``plugin``, most authoritative first.

    Directory-source marketplaces install outside the cache, so their
    ``installLocation`` layouts come first, then ``installPath``. The plugin
    name is a registry key, joined on only when it is one path component —
    ``../../etc@mkt`` would otherwise reach outside the marketplace.
    """
    dirs: List[Path] = []

    source = marketplace_info.get("source") if isinstance(marketplace_info, dict) else None
    source_type = source.get("source") if isinstance(source, dict) else None
    install_location = (
        marketplace_info.get("installLocation") if isinstance(marketplace_info, dict) else None
    )

    safe_name = plugin != ".." and Path(plugin).name == plugin
    if source_type == "directory" and install_location and safe_name:
        location = Path(install_location)
        for candidate in (
            location / "plugins" / plugin,
            location / plugin,
            _directory_marketplace_plugin_dir(location, plugin, boundary_real),
        ):
            if candidate is not None and candidate not in dirs:
                dirs.append(candidate)

    for entry in (installed_entries or []):
        install_path = entry.get("installPath") if isinstance(entry, dict) else None
        if install_path:
            candidate = Path(install_path)
            if candidate not in dirs:
                dirs.append(candidate)

    return dirs


_MCP_TOKEN_UNSAFE_RE = re.compile(r'[^A-Za-z0-9_-]')


def _mangle_mcp_token(token: Optional[str]) -> str:
    """Claude Code's sanitisation of one segment of an MCP server name."""
    return _MCP_TOKEN_UNSAFE_RE.sub('_', token or '')


def _claude_plugin_server_names(plugin_name: str, servers: Dict) -> Dict:
    """Re-key a plugin's server map to the names Claude Code exposes.

    A plugin server is ``plugin_<plugin>_<key>`` at the tool-call layer, which
    is what the hook reports; the bare key would file it under a second
    identity. Punctuation collapses to ``_``, so two keys can collide — the
    loser keeps its raw key rather than vanishing.
    """
    renamed: Dict = {}
    prefix = "plugin_%s_" % _mangle_mcp_token(plugin_name)
    for key, config in servers.items():
        name = prefix + _mangle_mcp_token(key)
        if name in renamed:
            name = key
        if name in renamed:
            logger.debug(f"Plugin MCP name collision for {plugin_name}: dropping {key}")
            continue
        renamed[name] = config
    return renamed


def _append_plugin_project(
    plugin_dir: Path,
    plugin_name: str,
    servers: Dict,
    projects: List[Dict],
    plugin_lookup: Optional[Dict[str, Dict]] = None,
) -> bool:
    """Emit one project entry for a plugin's server map. False when it yields
    no reportable servers, so the caller can try the next candidate dir."""
    servers_array = transform_mcp_servers_to_array(
        _claude_plugin_server_names(plugin_name, servers)
    )
    if not servers_array:
        return False

    path_str = str(plugin_dir)
    project_entry = {
        "path": path_str,
        "mcpServers": servers_array,
        "scope": "plugin",
        "pluginName": plugin_name,
    }
    if plugin_lookup:
        provenance = _lookup_plugin_provenance(path_str, plugin_lookup)
        if provenance:
            provenance["source"] = "plugin"
            project_entry.update(provenance)
    projects.append(project_entry)
    return True


def _extract_registered_plugin_mcp(
    plugins_root: Path,
    projects: List[Dict],
    plugin_lookup: Optional[Dict[str, Dict]] = None,
    boundary_real: Optional[str] = None,
) -> bool:
    """Resolve plugin MCP servers through the installed-plugins registry.

    False when the registry is unusable, so the caller falls back to disk.
    """
    installed = _installed_plugins_registry(plugins_root, boundary_real)
    if installed is None:
        return False

    marketplaces = _marketplace_registry(plugins_root, boundary_real)

    for plugin_id, entries in installed.items():
        plugin, _, marketplace = str(plugin_id).partition('@')
        if not plugin:
            continue
        marketplace_info = marketplaces.get(marketplace) or {}
        entry_list = entries if isinstance(entries, list) else []

        for plugin_dir in _authoritative_plugin_dirs(plugin, marketplace_info, entry_list, boundary_real):
            servers = _plugin_mcp_server_map(plugin_dir, boundary_real)
            if not servers:
                continue
            # First dir that declares the servers wins; later ones repeat them.
            if _append_plugin_project(
                plugin_dir, plugin, servers, projects, plugin_lookup=plugin_lookup
            ):
                break

    return True


def _scan_plugin_cache_dir(
    cache_dir: Path,
    projects: List[Dict],
    plugin_lookup: Optional[Dict[str, Dict]] = None,
    boundary_real: Optional[str] = None,
) -> None:
    """
    Scan the plugin cache directory for MCP configs.

    Handles the nested structure ``cache/<marketplace>/<plugin>/<version>/``,
    reading only the live version dir.

    Args:
        cache_dir: Path to ~/.claude/plugins/cache
        projects: List to append results to
        plugin_lookup: Optional dict mapping plugin install paths to provenance metadata
    """
    if not cache_dir.exists() or not cache_dir.is_dir():
        return

    try:
        for marketplace_dir in cache_dir.iterdir():
            if not marketplace_dir.is_dir():
                continue
            try:
                for plugin_dir in marketplace_dir.iterdir():
                    if not plugin_dir.is_dir():
                        continue
                    version_dir = _select_plugin_version_dir(plugin_dir)
                    if version_dir is None:
                        continue
                    servers = _plugin_mcp_server_map(version_dir, boundary_real)
                    if servers:
                        _append_plugin_project(
                            version_dir, plugin_dir.name, servers, projects,
                            plugin_lookup=plugin_lookup,
                        )
            except (PermissionError, OSError):
                continue
    except (PermissionError, OSError) as e:
        logger.debug(f"Error scanning plugin cache directory {cache_dir}: {e}")
    except Exception as e:
        logger.debug(f"Error extracting plugin cache MCP configs: {e}")


def _extract_plugin_mcp_for_dir(
    plugins_dir: Path,
    projects: List[Dict],
    plugin_lookup: Optional[Dict[str, Dict]] = None,
) -> None:
    """
    Extract MCP configs from one ``.claude/plugins`` directory.

    Mirrors the hook: the registry is authoritative, being the only source that
    knows about plugins installed outside the cache (directory-source
    marketplaces, dev installs). The disk scan runs only when it is unusable.
    """
    if not plugins_dir.exists() or not plugins_dir.is_dir():
        return

    owner_home = plugins_dir.parent.parent
    boundary_real = None
    if _scans_another_users_home(owner_home):
        from .path_containment import owned_boundary
        # The home is the read boundary: a plugin may be installed anywhere inside it.
        boundary_real = owned_boundary(owner_home, owner_home) if owned_boundary(owner_home, plugins_dir) else None
        if boundary_real is None:
            return

    if _extract_registered_plugin_mcp(
        plugins_dir, projects, plugin_lookup=plugin_lookup, boundary_real=boundary_real
    ):
        return

    try:
        for plugin_dir in plugins_dir.iterdir():
            if not plugin_dir.is_dir():
                continue
            servers = _plugin_mcp_server_map(plugin_dir, boundary_real)
            if servers:
                _append_plugin_project(
                    plugin_dir, plugin_dir.name, servers, projects,
                    plugin_lookup=plugin_lookup,
                )
    except (PermissionError, OSError) as e:
        logger.debug(f"Error scanning plugins directory {plugins_dir}: {e}")
    except Exception as e:
        logger.debug(f"Error extracting plugin MCP configs: {e}")

    _scan_plugin_cache_dir(
        plugins_dir / "cache", projects, plugin_lookup=plugin_lookup, boundary_real=boundary_real
    )


def extract_claude_plugin_mcp_configs(
    projects: List[Dict],
    plugin_lookup: Optional[Dict[str, Dict]] = None,
) -> None:
    """
    Extract MCP configs from the current user's Claude Code plugins.
    """
    _extract_plugin_mcp_for_dir(
        Path.home() / ".claude" / "plugins", projects, plugin_lookup=plugin_lookup
    )


def extract_claude_plugin_mcp_configs_with_root_support(
    projects: List[Dict],
    plugin_lookup: Optional[Dict[str, Dict]] = None,
) -> None:
    """
    Extract MCP configs from Claude Code plugins with root user support.
    """
    import platform

    is_admin = False
    users_dir = None

    if platform.system() == "Darwin":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
            users_dir = Path("/Users")
        except ImportError:
            pass
    elif platform.system() == "Windows":
        try:
            import ctypes
            is_admin = ctypes.windll.shell32.IsUserAnAdmin() != 0
            users_dir = Path("C:\\Users")
        except Exception:
            try:
                import getpass
                current_user = getpass.getuser().lower()
                is_admin = current_user in ["administrator", "system"]
                users_dir = Path("C:\\Users")
            except Exception:
                pass
    elif platform.system() == "Linux":
        try:
            from .macos_extraction_helpers import is_running_as_root
            is_admin = is_running_as_root()
        except ImportError:
            pass

    admin_homes = _iter_admin_user_homes(is_admin, users_dir)
    if admin_homes:
        for user_dir in admin_homes:
            try:
                _extract_plugin_mcp_for_dir(
                    user_dir / ".claude" / "plugins", projects, plugin_lookup=plugin_lookup
                )
            except (PermissionError, OSError) as e:
                logger.debug(f"Error scanning plugins for user {user_dir.name}: {e}")

        # On Darwin also scan the admin's own home plugins (not under /Users).
        # On Windows the admin's home is already in admin_homes — skip to avoid
        # double-counting its plugin MCP configs (WEB-4673).
        import platform as _platform
        if _platform.system() != "Linux" and not _own_home_already_scanned(admin_homes):
            extract_claude_plugin_mcp_configs(projects, plugin_lookup=plugin_lookup)
    else:
        extract_claude_plugin_mcp_configs(projects, plugin_lookup=plugin_lookup)
