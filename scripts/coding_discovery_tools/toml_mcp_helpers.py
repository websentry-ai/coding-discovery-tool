"""
Shared TOML MCP config parsing helpers.

Used by the Codex extractors on every platform, and by the Grok CLI ones: both
tools keep their MCP servers in a ``config.toml`` under a hidden home directory,
in the same ``[mcp_servers.*]`` shape, so one parser serves both.
"""

import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Set, Tuple, Union

from .agent_host_identity import GROK_CLI_TOOL_NAME, grok_config_dir
from .mcp_extraction_helpers import (
    _MCP_PROJECT_SKIP_ID,
    _accumulate_per_user_with_fallback,
    is_home_dotdir_descendant,
    transform_mcp_servers_to_array,
)
from .constants import MAX_CONFIG_FILE_SIZE
from .path_containment import NotContainedError, open_contained
from .utils import _is_scanning_users_own_home
# The boundary must carry the same normalisation open_contained compares
# against, or on a case-insensitive filesystem nothing ever matches.
from .path_containment import _real as _real_dir
from .project_dir_index import dispatch_matches

try:
    import tomllib as _toml
except ImportError:  # Python < 3.11: tomli, the same parser, bundled with discovery
    try:
        from ._vendor import tomli as _toml
    except ImportError:  # pragma: no cover - direct-script execution fallback
        from _vendor import tomli as _toml

logger = logging.getLogger(__name__)

# Public constants — part of this module's API, imported by platform extractors.
TOOL_NAME = "Codex"
PARENT_LEVELS = 1  # ~/.codex/config.toml -> 1 level up = ~/.codex

# Pattern matches both camelCase [mcpServers.*] and snake_case [mcp_servers.*] formats
# ``[^\S\n]*(?:#[^\n]*)?`` is the trailing comment a header may carry: without
# it the fallback matched a bare header only, losing the whole table on the
# versions with no tomllib while 3.11 and later read it.
_SECTION_HEADER_TAIL = r'[^\S\n]*(?:#[^\n]*)?\n'
_MCP_SERVERS_SECTION_PATTERN = re.compile(
    r'\[mcp_?[Ss]ervers\.([^\]]+)\]' + _SECTION_HEADER_TAIL + r'(.*?)(?=\n\s*\[|\Z)',
    re.MULTILINE | re.DOTALL
)
_KEY_VALUE_PATTERN = re.compile(
    r'^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*(.+?)(?=\n\s*[a-zA-Z_][a-zA-Z0-9_]*\s*=|$)',
    re.MULTILINE | re.DOTALL
)
_ARRAY_ELEMENT_PATTERN = re.compile(r'["\']([^"\']+)["\']|([^,\]]+)')
_INLINE_TABLE_PATTERN = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*["\']?([^"\',}]+)["\']?')
_COMMENT_MARKER = '#'
_QUOTE_CHARS = '"\''
_BOOLEAN_TRUE = 'true'
_BOOLEAN_FALSE = 'false'


def _parse_toml_value(value: str) -> Union[str, bool, List[str], Dict[str, str], None]:
    """Parse a TOML value string into the appropriate Python type."""
    value = value.strip()

    if value.lower() == _BOOLEAN_TRUE:
        return True
    if value.lower() == _BOOLEAN_FALSE:
        return False

    if value.startswith('[') and value.endswith(']'):
        return _parse_array(value)

    if value.startswith('{') and value.endswith('}'):
        return _parse_inline_table(value)

    return _parse_string(value)


def _parse_array(value: str) -> List[str]:
    """Parse a TOML array value."""
    array_content = value[1:-1].strip()
    if not array_content:
        return []

    elements: List[str] = []
    for elem_match in _ARRAY_ELEMENT_PATTERN.finditer(array_content):
        elem = elem_match.group(1) or elem_match.group(2)
        if elem:
            elem = elem.strip()
            if len(elem) >= 2 and elem[0] == elem[-1] and elem[0] in _QUOTE_CHARS:
                elem = elem[1:-1]
            elements.append(elem)
    return elements


def _parse_inline_table(value: str) -> Dict[str, str]:
    """Parse a TOML inline table value."""
    table_content = value[1:-1].strip()
    table: Dict[str, str] = {}

    for match in _INLINE_TABLE_PATTERN.finditer(table_content):
        key = match.group(1).strip()
        table_value = match.group(2).strip()
        if len(table_value) >= 2 and table_value[0] == table_value[-1] and table_value[0] in _QUOTE_CHARS:
            table_value = table_value[1:-1]
        table[key] = table_value

    return table


def _parse_string(value: str) -> str:
    """Parse a TOML string value (quoted or unquoted)."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in _QUOTE_CHARS:
        return value[1:-1]
    return value


def _strip_inline_comment(value: str) -> str:
    """Strip inline comments from a TOML value."""
    if _COMMENT_MARKER in value:
        return value.split(_COMMENT_MARKER)[0].strip()
    return value


def _parse_server_section(section_content: str) -> Dict[str, Any]:
    """Parse key-value pairs from a TOML server section."""
    server_config: Dict[str, Any] = {}

    for match in _KEY_VALUE_PATTERN.finditer(section_content):
        key = match.group(1).strip()
        raw_value = match.group(2).strip()
        value = _strip_inline_comment(raw_value)
        parsed_value = _parse_toml_value(value)
        if parsed_value is not None:
            server_config[key] = parsed_value

    return server_config


def _without_bom(content: str) -> str:
    """TOML content with a leading byte order mark removed.

    An editor on Windows writes one, ``tomllib`` then rejects the whole document
    and the 3.9 regex fallback does not -- so a file read fine on one Python
    version and came back empty on another. Stripped at every entry point that
    takes raw content, because the callers decode in different places.
    """
    return content.lstrip("\ufeff")


def parse_toml_mcp_servers(content: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """
    Parse MCP servers from TOML content. Returns a dict keyed by server name.

    Supports both [mcpServers.<name>] and [mcp_servers.<name>] section styles.
    Nested sub-tables (e.g. [mcp_servers.foo.http_headers]) are dropped so they
    don't surface as spurious top-level entries or leak secrets outward.
    """
    content = _without_bom(content)
    try:
        import tomllib
    except ImportError:
        return _parse_toml_mcp_servers_regex(content)

    try:
        data = tomllib.loads(content)
    except tomllib.TOMLDecodeError as e:
        logger.warning("Failed to parse TOML config: %s", e)
        return None

    servers = data['mcp_servers'] if 'mcp_servers' in data else data.get('mcpServers')
    if not isinstance(servers, dict):
        return None

    result: Dict[str, Dict[str, Any]] = {}
    for name, config in servers.items():
        if not isinstance(config, dict):
            continue
        flat = {
            k: v for k, v in config.items()
            if not isinstance(v, dict)
            and not (isinstance(v, list) and any(isinstance(e, dict) for e in v))
        }
        if flat:
            result[name] = flat
    return result if result else None


def _parse_toml_mcp_servers_regex(content: str) -> Optional[Dict[str, Dict[str, Any]]]:
    """Fallback parser for Python <3.11. Skips nested sub-tables and dict/list-of-dict fields."""
    mcp_servers: Dict[str, Dict[str, Any]] = {}

    for match in _MCP_SERVERS_SECTION_PATTERN.finditer(content):
        raw_name = match.group(1).strip()
        is_quoted = (
            len(raw_name) >= 2
            and raw_name[0] == raw_name[-1]
            and raw_name[0] in _QUOTE_CHARS
        )
        server_name = raw_name[1:-1] if is_quoted else raw_name
        if not is_quoted and '.' in server_name:
            continue

        server_config = _parse_server_section(match.group(2))
        if not server_config:
            continue
        flat = {
            k: v for k, v in server_config.items()
            if not isinstance(v, dict)
            and not (isinstance(v, list) and any(isinstance(e, dict) for e in v))
        }
        if flat:
            mcp_servers[server_name] = flat

    return mcp_servers if mcp_servers else None


def _calculate_config_path(config_path: Path, parent_levels: int) -> Path:
    """Calculate the parent path by traversing up the specified number of levels."""
    result_path = config_path
    for _ in range(parent_levels):
        result_path = result_path.parent
    return result_path


def _toml_mcp_config_from_content(
    content: str,
    config_path: Path,
    parent_levels: int
) -> Optional[Dict[str, Union[str, List[Dict[str, Any]]]]]:
    """The MCP servers in already-read TOML content, keyed by the path above it."""
    mcp_servers_obj = parse_toml_mcp_servers(content)
    if not mcp_servers_obj:
        return None
    mcp_servers_array = transform_mcp_servers_to_array(mcp_servers_obj)
    if not mcp_servers_array:
        return None
    return {
        "path": str(_calculate_config_path(config_path, parent_levels)),
        "mcpServers": mcp_servers_array,
    }


def read_codex_toml_mcp_config(
    config_path: Path,
    tool_name: str = TOOL_NAME,
    parent_levels: int = PARENT_LEVELS
) -> Optional[Dict[str, Union[str, List[Dict[str, Any]]]]]:
    """
    Read and parse a Codex TOML config file to extract MCP servers.

    Args:
        config_path: Path to the config.toml file
        tool_name: Name of the tool (for logging)
        parent_levels: Number of parent directories to traverse for the path key

    Returns:
        Dict with 'path' and 'mcpServers' keys, or None if no servers found
    """
    try:
        content = config_path.read_text(encoding='utf-8', errors='replace')
        return _toml_mcp_config_from_content(content, config_path, parent_levels)
    except PermissionError as e:
        logger.warning(
            f"Permission denied reading global {tool_name} MCP config {config_path}: {e}"
        )
    except Exception as e:
        logger.warning(
            f"Error reading global {tool_name} MCP config {config_path}: {e}"
        )

    return None


def extract_codex_global_mcp_config_with_admin_support(
    global_config_path: Path,
    is_admin_fn: Callable[[], Tuple[bool, Optional[Path]]],
    tool_name: str = TOOL_NAME,
    parent_levels: int = PARENT_LEVELS
) -> List[Dict[str, Union[str, List[Dict[str, Any]]]]]:
    """
    Extract global Codex MCP config with support for admin/root users.

    Accepts a platform-specific callable returning (is_admin, users_dir).
    When admin, searches every user directory and accumulates each user's
    global config (de-duplicated by the config's ``path`` key). This fixes a
    multi-user data loss where only the FIRST user's config was returned.

    The admin's own ``global_config_path`` is kept as a FALLBACK ONLY (used only
    when no per-user config was found), preserving the original single-user-root
    semantics exactly.

    Single-user and non-admin machines are unaffected: the result is a 0-or-1
    element list, identical in content to the single dict (or None) returned
    previously.

    Returns:
        List of config dicts with 'path' and 'mcpServers' keys (empty if none found)
    """
    is_admin, users_dir = is_admin_fn()

    # Resolve this tool's own admin user-home list (the codex filter), then defer
    # the accumulate + de-dup + fallback-only inner loop to the shared helper.
    # Codex filters the raw users_dir directly here (it does not use
    # _iter_admin_user_homes), so reproduce that filter EXACTLY at this call site.
    if is_admin and users_dir and users_dir.exists():
        user_homes = [
            d for d in users_dir.iterdir()
            if d.is_dir() and not d.name.startswith('.')
        ]
    else:
        user_homes = []

    return _accumulate_per_user_with_fallback(
        user_homes,
        global_config_path,
        read_codex_toml_mcp_config,
        tool_name,
        parent_levels,
    )


# The Grok CLI reads two config roots at once. This is its own, in the same TOML
# shape as Codex, so the parser above is reused rather than copied; Cursor's
# files are the other root, collected by the Cursor CLI extractors. The file is
# absent whenever no default was ever overridden, which the vendor's reference
# documents as the normal state, so nothing here treats that as a failure.

GROK_DIR_NAME = ".grok"
GROK_CONFIG_FILENAME = "config.toml"
_READ_CHUNK = 64 * 1024
# <grok home>/config.toml -> 1 level up = <grok home>, matching Codex's global key.
GROK_PARENT_LEVELS = 1
# <project>/.grok/config.toml -> 2 levels up = <project>
GROK_PROJECT_PARENT_LEVELS = 2


def read_grok_toml_mcp_config(
    config_path: Path,
    boundary_real: str,
    parent_levels: int = GROK_PARENT_LEVELS,
    check_owner: bool = True
) -> Optional[Dict[str, Union[str, List[Dict[str, Any]]]]]:
    """The MCP servers in one Grok CLI ``config.toml``, or None.

    Checked and opened in one step, and read from that descriptor, so a
    ``config.toml`` replaced by a link to another user's file is refused rather
    than reported against whoever planted it.

    ``check_owner`` requires the file's owner to match the boundary's. That holds
    for a home-rooted boundary, where a foreign owner is a real signal. It does
    not hold against a project directory: a repo deployed under root carries its
    user's config legitimately, and requiring a match would drop it while
    stopping nothing, since writing that directory already allows a plain
    ``.cursor/mcp.json`` the sibling reader takes unchecked.
    """
    content = _read_grok_config_text(config_path, boundary_real, check_owner)
    if content is None:
        return None
    try:
        return _toml_mcp_config_from_content(content, config_path, parent_levels)
    except Exception as e:
        logger.warning(f"Could not parse {GROK_CLI_TOOL_NAME} config {config_path}: {e}")
        return None


def _read_grok_config_text(
    config_path: Path,
    boundary_real: str,
    check_owner: bool = True
) -> Optional[str]:
    """One Grok ``config.toml``, read inside ``boundary_real``, or None.

    Both readers of this file go through here, so the containment rules cannot
    drift apart between them.
    """
    try:
        fd = open_contained(config_path, boundary_real, check_owner=check_owner)
    except NotContainedError as e:
        # The error says which rule refused it -- resolving outside the boundary,
        # a link, or an owner other than the boundary's. "Outside" alone sent the
        # last reader looking for the wrong cause.
        logger.warning(f"Refusing {GROK_CLI_TOOL_NAME} config: {e}")
        return None
    except FileNotFoundError:
        return None  # the usual case: no default was ever overridden
    except (PermissionError, OSError) as e:
        logger.debug(f"Could not open {GROK_CLI_TOOL_NAME} config {config_path}: {e}")
        return None
    try:
        raw = _read_all(fd, MAX_CONFIG_FILE_SIZE + 1)
    except (PermissionError, OSError) as e:
        logger.warning(f"Could not read {GROK_CLI_TOOL_NAME} config {config_path}: {e}")
        return None
    finally:
        os.close(fd)
    if len(raw) > MAX_CONFIG_FILE_SIZE:
        # Half a TOML table parses into a truncated command, which would be
        # reported as the real one. Skip the file instead.
        logger.warning(
            f"Skipping {GROK_CLI_TOOL_NAME} config {config_path}: over the "
            f"{MAX_CONFIG_FILE_SIZE} byte limit"
        )
        return None
    return raw.decode("utf-8", errors="replace")


def _read_all(fd: int, limit: int) -> bytes:
    """Up to ``limit`` bytes from ``fd``; a short read is continued, not taken as EOF."""
    chunks: List[bytes] = []
    got = 0
    while got < limit:
        chunk = os.read(fd, min(_READ_CHUNK, limit - got))
        if not chunk:
            break
        chunks.append(chunk)
        got += len(chunk)
    return b"".join(chunks)


def collect_grok_global_mcp_configs(user_homes: Iterable[Path]) -> List[Dict]:
    """Each given user's own ``config.toml``, de-duplicated by path.

    A root scan reads every home and its own: root runs the tool like any other
    user, and nothing else would report its config.
    """
    configs: List[Dict] = []
    seen = set()
    for user_home in user_homes:
        config_dir = grok_config_dir(user_home)
        if config_dir is None:
            continue
        boundary = _real_dir(config_dir)
        if boundary in seen:
            continue
        seen.add(boundary)
        try:
            config = read_grok_toml_mcp_config(config_dir / GROK_CONFIG_FILENAME, boundary)
        except Exception as e:  # one unreadable home must not cost the others theirs
            logger.warning(f"Skipping {GROK_CLI_TOOL_NAME} config under {user_home}: {e}")
            continue
        if config:
            configs.append(config)
    return configs


def extract_grok_mcp_from_dir(
    grok_dir: Path,
    configs: List[Dict],
    global_grok_dir: Optional[Path] = None
) -> None:
    """Append the MCP servers in one ``.grok`` directory's ``config.toml``.

    ``global_grok_dir`` is the user's own Grok home, skipped here because the
    global pass already read it.
    """
    if global_grok_dir is not None and _real_dir(grok_dir) == _real_dir(global_grok_dir):
        return
    # The boundary comes from the project the walk found, never from the
    # ``.grok`` inside it: a linked ``.grok`` resolves to its target, so a
    # boundary taken from it would always contain itself, and a link planted in
    # one user's tree would pull another user's servers onto their row.
    config = read_grok_toml_mcp_config(
        grok_dir / GROK_CONFIG_FILENAME,
        _real_dir(grok_dir.parent),
        GROK_PROJECT_PARENT_LEVELS,
        check_owner=False,
    )
    if config:
        configs.append(config)


def _compat_cursor_cells(content: str) -> Dict[str, Any]:
    """The ``[compat.cursor]`` table in TOML content, or empty when there is none.

    Read with the strict parser on every version -- ``tomllib``, or the ``tomli``
    bundled with discovery below 3.11 -- because a cell can only ever withhold a
    source, and only a parser that rejects what the CLI itself rejects can tell a
    disabled cell from a broken file. The regex reader the MCP tables fall back to
    cannot: it took ``False`` and a malformed tail for a disabled cell, hiding
    files the CLI was still reading.
    """
    try:
        data = _toml.loads(_without_bom(content))
    except _toml.TOMLDecodeError:
        return {}
    compat = data.get("compat")
    cells = compat.get("cursor") if isinstance(compat, dict) else None
    return cells if isinstance(cells, dict) else {}


def grok_disabled_cursor_cells(
    user_home,
    environ: Optional[Mapping[str, str]] = None,
) -> Set[str]:
    """Which ``[compat.cursor]`` cells this user has switched off.

    Every cell defaults on, so only an explicit ``false`` disables one: an
    absent, unreadable or malformed config leaves them all on, as does any
    config on a Python without ``tomllib``. That direction is deliberate --
    reporting a source the CLI ignores overstates a posture, while withholding
    one it reads hides an artifact that is really in use.

    Read from the config file only. The ``GROK_CURSOR_*_ENABLED`` variables
    outrank it for the CLI, but in whichever shell the developer runs the CLI
    from -- not in this scan's environment, which is a different process and
    often a service. Honouring ours would let a variable set for one scan drop
    hooks the CLI really runs, and ``environ`` still locates the config because
    ``$GROK_HOME`` is the account's own.
    """
    cells: Dict[str, Any] = {}
    try:
        config_dir = grok_config_dir(user_home, environ)
        if config_dir is not None:
            content = _read_grok_config_text(
                config_dir / GROK_CONFIG_FILENAME, _real_dir(config_dir)
            )
            if content:
                cells = _compat_cursor_cells(content)
    except Exception as e:
        logger.debug(f"Could not read {GROK_CLI_TOOL_NAME} compat settings: {e}")

    return {cell for cell, value in cells.items() if value is False}


def grok_cursor_cells_off_for_this_scan() -> Set[str]:
    """The ``[compat.cursor]`` cells this scan can prove are off -- none unless
    it is the scanning user's own unprivileged scan.

    The cells are read per home, but applied to artifacts collected machine-wide,
    so one home's table cannot speak for the others a privileged scan walks.
    Until each source is attributed to the home it came from, only the scanning
    user's own scan can withhold anything, and every other scan fails open --
    over-reporting an inactive source beats hiding a live one.
    """
    try:
        home = Path.home()
        if not _is_scanning_users_own_home(home):
            return set()
        return grok_disabled_cursor_cells(home)
    except Exception as e:
        # Failing open: a source we cannot prove is off stays reported.
        logger.debug(f"Could not read {GROK_CLI_TOOL_NAME} compat cells: {e}")
        return set()


def walk_for_grok_toml_mcp_configs(
    root_path: Path,
    current_dir: Path,
    configs: List[Dict],
    global_grok_dir: Optional[Path],
    should_skip_func: Callable[[Path], bool],
    current_depth: int = 0,
) -> None:
    """Walk a subtree for ``<project>/.grok/config.toml`` via the shared index.

    The prune and the skip id are deliberately the same ones every other
    project-level MCP walk uses, so this tool is served the index those walks
    already built instead of adding another pass over the disk.

    ``current_depth`` is unused and exists for call-site compatibility with the
    shared project-level helpers, which pass it positionally.
    """
    def prune(item: Path) -> bool:
        return should_skip_func(item) or is_home_dotdir_descendant(item)

    dispatch_matches(
        root_path, current_dir, prune, _MCP_PROJECT_SKIP_ID,
        lambda name: name.lower() == GROK_DIR_NAME,
        lambda grok_dir: extract_grok_mcp_from_dir(grok_dir, configs, global_grok_dir),
    )
