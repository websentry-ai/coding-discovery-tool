"""
3-step S3 upload flow for the coding discovery payload.

Step 1: POST /api/v1/ai-tools/report/upload-url/  → presigned PUT URL + object_key
Step 2: PUT  <presigned_url>                       → S3 stores the JSON
Step 3: POST /api/v1/ai-tools/report/from-s3/      → backend creates inbox row + queues Celery

Any failure in any step returns (False, retryable=True) so the caller
(``send_report_to_backend``) falls back to the legacy /api/v1/ai-tools/report/
endpoint, which has its own 3-attempt curl retry. We deliberately do NOT
retry the S3 path itself: keeping it single-attempt is simpler and the legacy
fallback already covers transient failures.

curl or macOS's nscurl is used exclusively (per ``CLAUDE.md``: never urllib — Zscaler
intercepts HTTPS with a custom CA that urllib can't see).
"""
import copy
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from typing import Dict, Optional, Tuple

from . import nscurl_transport
from .utils import _report_headers, clip_to_deadline, curl_kill_grace, normalize_url

logger = logging.getLogger(__name__)

UPLOAD_URL_PATH = "/api/v1/ai-tools/report/upload-url/"
FROM_S3_PATH = "/api/v1/ai-tools/report/from-s3/"

# Per-step curl timeouts. Step 2 (the actual upload) gets the longest budget
# because the body can reach 15 MB on slow connections.
META_TIMEOUT_SECONDS = 30
UPLOAD_TIMEOUT_SECONDS = 180

# Aggressive connect timeout so a customer firewall silently dropping S3 traffic
# fails fast (~10s) instead of stalling the whole user-facing scan for the full
# --max-time budget. Falls back to the legacy endpoint immediately on connect failure.
CONNECT_TIMEOUT_SECONDS = 10


def _sorted_by(seq, key):
    """Sort a list of dicts by a per-item key fn, treating non-dicts as empty key."""
    return sorted(seq, key=lambda x: key(x) if isinstance(x, dict) else "")


def _strip_ephemeral(tool: Dict) -> Dict:
    """Canonicalise a tool dict for hashing so cosmetic re-scans dedup correctly.

    Two classes of noise we kill here:

    1. Per-scan ephemera (timestamps, error bodies, dynamic OAuth IDs) — values
       that differ between scans of an unchanged install.
    2. List order — ``json.dumps(sort_keys=True)`` sorts dict keys recursively
       but never reorders list elements. Filesystem walk order, plugin cache
       order, and MCP server tool order can all flip between scans without any
       content change, busting the hash."""
    cleaned = copy.deepcopy(tool)
    # Memories carry their own hash, so a memory edit leaves the tool hash alone.
    cleaned.pop("memories", None)

    for plugin in (cleaned.get("plugins") or []):
        if isinstance(plugin, dict):
            plugin.pop("installed_at", None)

    for project in (cleaned.get("projects") or []):
        for items_key in ("rules", "skills"):
            for item in (project.get(items_key) or []):
                if isinstance(item, dict):
                    item.pop("last_modified", None)
        for mcp in (project.get("mcpServers") or []):
            if not isinstance(mcp, dict):
                continue
            scan = mcp.get("scan")
            if isinstance(scan, dict):
                scan.pop("scanned_at", None)
                scan.pop("error", None)
                if isinstance(scan.get("tools"), list):
                    scan["tools"] = _sorted_by(scan["tools"], lambda t: t.get("name", ""))
            oauth = mcp.get("oauth")
            if isinstance(oauth, dict):
                # Dynamic OAuth client registration produces a fresh clientId/port
                # per scan even when the server config itself hasn't changed.
                oauth.pop("clientId", None)
                oauth.pop("callbackPort", None)

    perms = cleaned.get("permissions")
    if isinstance(perms, dict):
        for rule_key in ("allow_rules", "deny_rules", "ask_rules"):
            if isinstance(perms.get(rule_key), list):
                perms[rule_key] = sorted(perms[rule_key])
        raw = perms.get("raw_settings")
        if isinstance(raw, dict):
            rs_perms = raw.get("permissions")
            if isinstance(rs_perms, dict):
                for k in ("allow", "deny", "ask"):
                    if isinstance(rs_perms.get(k), list):
                        rs_perms[k] = sorted(rs_perms[k])

    if isinstance(cleaned.get("plugins"), list):
        cleaned["plugins"] = _sorted_by(cleaned["plugins"], lambda p: p.get("name", ""))
    if isinstance(cleaned.get("projects"), list):
        cleaned["projects"] = _sorted_by(cleaned["projects"], lambda p: p.get("path", ""))
    for project in (cleaned.get("projects") or []):
        if isinstance(project.get("rules"), list):
            project["rules"] = _sorted_by(project["rules"], lambda r: r.get("file_path", ""))
        if isinstance(project.get("skills"), list):
            project["skills"] = _sorted_by(project["skills"], lambda s: s.get("file_path", s.get("file_name", "")))
        if isinstance(project.get("mcpServers"), list):
            project["mcpServers"] = _sorted_by(project["mcpServers"], lambda m: m.get("name", ""))
        if isinstance(project.get("hooks"), list):
            project["hooks"] = _sorted_by(project["hooks"], lambda h: (h.get("file_path", ""), h.get("event", ""), h.get("command", "")))

    return cleaned


def compute_payload_hash(tool: Dict) -> str:
    """SHA-256 hex of canonical JSON of the content-stripped tool dict."""
    canonical = _strip_ephemeral(tool)
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def should_use_s3(payload: Dict) -> bool:
    """
    Only data reports (payload with a non-empty ``tools`` array) should go
    through S3. Scan-lifecycle events (in_progress/completed/failed) and
    metrics-only calls are tiny and stay on the legacy endpoint.
    """
    if payload.get("scan_event"):
        return False
    tools = payload.get("tools")
    return isinstance(tools, list) and len(tools) > 0


def try_s3_upload(
    backend_url: str,
    api_key: str,
    payload: Dict,
    sentry_context: Optional[Dict] = None,
    deadline: Optional[float] = None,
    failure: Optional[Dict] = None,
) -> Tuple[bool, bool]:
    """
    Run the 3-step flow. Returns (success, retryable).

    `payload` is the full report dict and is expected to already carry any
    optional fields (``app_name``, ``sentry_metrics``) — the caller in
    ``utils.send_report_to_backend`` adds them before invoking us.

    On any failure, returns (False, True) — the caller treats this as
    "fall back to legacy endpoint and let the legacy retry/queue logic handle it".
    """
    base = normalize_url(backend_url)
    ctx = sentry_context or {}

    # ─── Step 1: get presigned URL ──────────────────────────────────────
    meta_body = {"device_discovery_id": payload.get("device_discovery_id") or payload.get("device_id")}
    if payload.get("run_id"):
        meta_body["run_id"] = payload["run_id"]

    meta_timeout = clip_to_deadline(META_TIMEOUT_SECONDS, deadline)
    if meta_timeout is None:
        return False, True
    ok, status, body, err = _curl_post_json(
        f"{base}{UPLOAD_URL_PATH}", api_key, meta_body, meta_timeout,
        kill_grace=curl_kill_grace(deadline), retry_with_curl=True, deadline=deadline,
    )
    if not ok:
        _report_step_failure("upload_url_request", status, body, err, ctx)
        return False, True
    if status != 200:
        # 503 means S3 not configured on the backend; quietly fall back.
        # Anything else is logged.
        if status != 503:
            _report_step_failure("upload_url_request", status, body, None, ctx)
        return False, True

    try:
        url_response = json.loads(body or "{}")
        upload_url = url_response["upload_url"]
        object_key = url_response["object_key"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.warning(f"S3 step 1: malformed upload-url response: {e}; body={body[:200] if body else ''}")
        return False, True

    # ─── Step 2: PUT to S3 ──────────────────────────────────────────────
    try:
        s3_payload_json = json.dumps(payload)
    except (TypeError, ValueError) as e:
        logger.warning(f"S3 step 2: failed to serialize payload: {e}")
        return False, True

    upload_timeout = clip_to_deadline(UPLOAD_TIMEOUT_SECONDS, deadline)
    if upload_timeout is None:
        return False, True
    ok, status, body, err = _curl_put_to_s3(
        upload_url, s3_payload_json, upload_timeout,
        kill_grace=curl_kill_grace(deadline), deadline=deadline,
    )
    if not ok or status is None or not (200 <= status < 300):
        _report_step_failure("s3_put", status, body, err, ctx)
        return False, True

    # ─── Step 3: notify backend ─────────────────────────────────────────
    # Mirror exactly what the legacy POST sends as top-level metadata so the
    # backend's /from-s3/ handler receives the same context (including
    # `app_name` for MDM-tagged scans like JumpCloud).
    notify_body = {
        "device_discovery_id": payload.get("device_discovery_id") or payload.get("device_id"),
        "object_key": object_key,
        "system_user": payload.get("system_user"),
        "home_user": payload.get("home_user"),
        "run_id": payload.get("run_id"),
        "app_name": payload.get("app_name"),
        "sentry_metrics": payload.get("sentry_metrics"),
        "tool_name": payload.get("tool_name"),
        "payload_hash": payload.get("payload_hash"),
        "memories_hash": payload.get("memories_hash"),
    }
    # Strip None values to avoid sending bogus keys.
    notify_body = {k: v for k, v in notify_body.items() if v is not None}

    notify_timeout = clip_to_deadline(META_TIMEOUT_SECONDS, deadline)
    if notify_timeout is None:
        return False, True
    ok, status, body, err = _curl_post_json(
        f"{base}{FROM_S3_PATH}", api_key, notify_body, notify_timeout,
        kill_grace=curl_kill_grace(deadline), deadline=deadline,
    )
    if not ok:
        if failure is not None:
            failure["kind"] = "uncertain"
        _report_step_failure("from_s3_request", status, body, err, ctx)
        return False, True
    if not (200 <= status < 300):
        # A server error after the object is already in S3 may mean the backend
        # ingested it and then failed to answer. A 4xx means it refused outright.
        if failure is not None and status and status >= 500:
            failure["kind"] = "uncertain"
        _report_step_failure("from_s3_request", status, body, None, ctx)
        return False, True

    return True, False


# ───────────────────────────────────────────────────────────────────────
# Internal helpers
# ───────────────────────────────────────────────────────────────────────

def _nscurl_first(method: str, url: str, headers: Dict[str, str], body: str, timeout: int, kill_grace: int,
                  retry_with_curl: bool, deadline: Optional[float], body_path: Optional[str] = None):
    """Returns (nscurl's reply, 0), or (None, the seconds curl may use). Raises TimeoutExpired when neither
    is left. With `retry_with_curl`, for a request that is safe to repeat, curl gets its own full timeout after
    nscurl hung or lost the reply; a body too big for the legacy endpoint has no other way to the backend.
    Neither starts past the deadline, however long the caller took to get here."""
    started = time.monotonic()
    try:
        result = nscurl_transport.send(method, url, headers, body, timeout, timeout + kill_grace,
                                       body_path=body_path, deadline=deadline)
    except subprocess.TimeoutExpired:
        if not retry_with_curl:
            raise
        lost = True
    else:
        if result is not None and not (retry_with_curl and nscurl_transport.retryable_reply(result)):
            return result, 0
        lost = result is not None
    left = clip_to_deadline(timeout if lost else nscurl_transport.time_left(timeout, started), deadline)
    if not left:
        raise subprocess.TimeoutExpired([nscurl_transport.NSCURL_PATH], timeout)
    return None, left


def _curl_post_json(url: str, api_key: str, body: Dict, timeout: int,
                    kill_grace: int = 5, body_on_stdin: bool = False,
                    retry_with_curl: bool = False, deadline: Optional[float] = None):
    """
    Returns (ok, status_code_or_None, response_body, stderr_or_None).
    `ok` is False when curl itself errored (DNS, connection, SSL).
    """
    try:
        body_json = json.dumps(body)
    except (TypeError, ValueError) as e:
        return False, None, "", f"serialize: {e}"

    try:
        result = None
        if body_on_stdin:
            timeout = clip_to_deadline(timeout, deadline)
            if timeout is None:
                return False, None, "", "timeout"
        else:
            result, timeout = _nscurl_first("POST", url, _report_headers(api_key), body_json, timeout, kill_grace,
                                            retry_with_curl, deadline)
        if result is None:
            result = subprocess.run(
                [
                    "curl", "-s",
                    "-X", "POST",
                    "-H", f"Authorization: Bearer {api_key}",
                    "-H", "Content-Type: application/json",
                    "-H", "User-Agent: AI-Tools-Discovery/1.0",
                    # On stdin the body stays out of the process list, which every local user can read.
                    *(("--data-binary", "@-") if body_on_stdin else ("-d", body_json)),
                    "--connect-timeout", str(CONNECT_TIMEOUT_SECONDS),
                    "--max-time", str(timeout),
                    "-w", "\n%{http_code}",
                    url,
                ],
                input=body_json if body_on_stdin else None,
                capture_output=True,
                text=True,
                timeout=timeout + kill_grace,
            )
    except subprocess.TimeoutExpired:
        return False, None, "", "timeout"
    except Exception as e:
        return False, None, "", str(e)

    return _parse_curl(result)


def _curl_put_to_s3(upload_url: str, body_json: str,
                    timeout: int = UPLOAD_TIMEOUT_SECONDS,
                    kill_grace: int = 5,
                    deadline: Optional[float] = None):
    """
    PUT the JSON body to a presigned S3 URL.
    Writes to a temp file first to avoid ARG_MAX exhaustion on large payloads.
    """
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="ai-discovery-s3-", suffix=".json")
    except OSError as e:
        return False, None, "", f"tmpfile: {e}"

    try:
        try:
            os.write(fd, body_json.encode("utf-8"))
        finally:
            os.close(fd)

        try:
            # Safe to repeat: the presigned URL always writes the same object.
            result, timeout = _nscurl_first("PUT", upload_url, {"Content-Type": "application/json"}, body_json,
                                            timeout, kill_grace, True, deadline, body_path=tmp_path)
            if result is None:
                result = subprocess.run(
                    [
                        "curl", "-s",
                        "-X", "PUT",
                        "-H", "Content-Type: application/json",
                        "--data-binary", f"@{tmp_path}",
                        "--connect-timeout", str(CONNECT_TIMEOUT_SECONDS),
                        "--max-time", str(timeout),
                        "-w", "\n%{http_code}",
                        upload_url,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=timeout + kill_grace,
                )
        except subprocess.TimeoutExpired:
            return False, None, "", "timeout"
        except Exception as e:
            return False, None, "", str(e)

        return _parse_curl(result)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass


def _parse_curl(result):
    """Split curl's stdout into (ok, status_code_or_None, body, stderr)."""
    if result.returncode != 0:
        return False, None, result.stdout or "", (result.stderr or "").strip()

    stdout = result.stdout or ""
    parts = stdout.rsplit("\n", 1)
    status_str = parts[-1].strip() if parts else ""
    body = parts[0] if len(parts) > 1 else ""

    if not status_str.isdigit():
        return False, None, body, f"unparseable status: {status_str!r}"

    return True, int(status_str), body, None


def _report_step_failure(phase, status, body, err, ctx):
    """Log-only. Fallback to the legacy endpoint handles recovery; Sentry would just be noise."""
    logger.warning(
        f"S3 upload step '{phase}' failed: status={status}, err={err}, body={(body or '')[:200]}"
    )
