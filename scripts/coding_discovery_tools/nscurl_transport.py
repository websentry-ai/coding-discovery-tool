"""Sends a report with macOS's nscurl, which negotiates post-quantum key exchange; the system curl does not.

Callers try `send` once and run their own curl command whenever it returns None, so any Mac or
request it does not suit keeps today's behaviour. nscurl trusts the system keychain, so a customer's
own root CA (Zscaler) works as it does with curl.

nscurl takes headers only as arguments, which every local user can read. The reports sent here pass
the API key to curl that way too; a request that keeps it out of curl's arguments must stay on curl."""
import glob
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from typing import Dict, Optional

NSCURL_PATH = "/usr/bin/nscurl"
# Settings curl follows and nscurl does not.
CURL_ENV_NAMES = ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY",
                  "CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR")
CURLRC_PLACES = (("CURL_HOME", ".curlrc"), ("CURL_HOME", ".config/curlrc"), ("XDG_CONFIG_HOME", ".curlrc"),
                 ("XDG_CONFIG_HOME", "curlrc"), ("HOME", ".curlrc"), ("HOME", ".config/curlrc"))

# NSURLError codes for a request that never left: DNS, refused, offline and TLS failures.
_NEVER_SENT = {"-1003", "-1004", "-1006", "-1009", "-1022"} | {str(code) for code in range(-1206, -1199)}
# --fast-connect-timeout giving up after about 10 seconds, like curl's --connect-timeout here.
_CONNECT_TIMED_OUT = "_kCFStreamErrorCodeKey=-2106"
_BODY_PREFIX = "ai-discovery-nscurl-"
_LEFTOVER_SECONDS = 3600
_EMPTY_REPLY_CODES = ("201", "202", "204")

# curl's exit codes for the same outcomes, which callers already act on.
_CURL_CUT_OFF, _CURL_NO_REPLY = 18, 52

# Set by the first failure or ineligible check, so a Mac pays for either once per run.
_failed = False
# The org's switch, the one its hooks follow. Off until the backend's reply to this scan's start says otherwise.
_enabled = False


def reset() -> None:
    global _failed, _enabled
    _failed = _enabled = False


def follow_switch(scan_start_response: Dict) -> None:
    global _enabled
    try:
        _enabled = json.loads(scan_start_response.get("body") or "").get("nscurl_enabled") is True
    except Exception:
        _enabled = False


def _curl_configured() -> bool:
    if any(os.environ.get(name) for name in CURL_ENV_NAMES):
        return True
    places = [os.path.join(os.environ[key], name) for key, name in CURLRC_PLACES if os.environ.get(key)]
    # curl also looks in the account's own home, which a managed run's HOME can differ from.
    import pwd  # not on Windows
    home = pwd.getpwuid(os.geteuid()).pw_dir
    places += [os.path.join(home, ".curlrc"), os.path.join(home, ".config/curlrc")]
    return any(os.path.isfile(place) for place in places)


def _system_proxy_configured() -> bool:
    """Whether macOS settings name a proxy, which nscurl follows and curl does not; True when unknown."""
    try:
        result = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, timeout=2)
    except Exception:
        return True
    return result.returncode != 0 or bool(re.search(
        rb"\b(HTTPEnable|HTTPSEnable|SOCKSEnable|ProxyAutoConfigEnable|ProxyAutoDiscoveryEnable) : 1\b",
        result.stdout))


def usable(url: str) -> bool:
    try:
        return (sys.platform == "darwin" and int(os.uname().release.split(".")[0]) >= 25
                and url.startswith("https://") and os.access(NSCURL_PATH, os.X_OK)
                and not _curl_configured() and not _system_proxy_configured())
    except Exception:
        return False


def send(method: str, url: str, headers: Dict[str, str], body: str, max_time: int, timeout: int,
         connects: bool = False, body_path: Optional[str] = None,
         deadline: Optional[float] = None, doubt_403: bool = False) -> Optional[subprocess.CompletedProcess]:
    """The reply as curl prints it with `-w "\\n%{http_code}"` (`"\\n%{num_connects} %{http_code}"` with
    `connects`), or None when nothing was sent and the caller should use curl for `time_left`.
    `body_path` is a file that already holds `body`. nscurl neither starts nor runs past `deadline`.
    With `doubt_403`, a 403 that is not the backend's own is None too: a firewall may refuse only nscurl.

    A request that may have been delivered is never None: it comes back with curl's own exit code,
    so the caller's rules for an uncertain send apply. Raises TimeoutExpired as subprocess.run does."""
    global _failed
    if _failed or not _enabled:
        return None
    _failed = True
    started = time.monotonic()
    if not usable(url):
        return None
    if deadline is not None:
        max_time, timeout = min(max_time, deadline - started), min(timeout, deadline - started)
    timed_out = False
    try:
        result = _send(method, url, headers, body, max_time, timeout, started, connects, body_path)
    except subprocess.TimeoutExpired:
        timed_out = True
    except Exception:
        return None
    if timed_out:
        # A new one, raised out here: the original carries the command, and so the API key, into logs.
        raise subprocess.TimeoutExpired([NSCURL_PATH], timeout)
    _failed = result is None or failed_reply(result)
    return None if doubt_403 and result is not None and _is_foreign_403(result) else result


def failed_reply(result: subprocess.CompletedProcess) -> bool:
    """Lost, 5xx or a firewall's 403."""
    return (result.returncode != 0 or _is_foreign_403(result)
            or bool(re.search(r"[\n ]5\d\d\Z", result.stdout)))


def retryable_reply(result: subprocess.CompletedProcess) -> bool:
    """A failure curl may get past."""
    return failed_reply(result) and not (result.returncode == 0 and _is_own_answer(result))


def _is_own_answer(result: subprocess.CompletedProcess) -> bool:
    """The backend's JSON error or S3's own XML error."""
    body = result.stdout.rpartition("\n")[0]
    try:
        reply = json.loads(body)
    except ValueError:
        return bool(re.search(r"<Error>\s*<Code>", body))
    return isinstance(reply, dict) and "error" in reply


def _is_foreign_403(result: subprocess.CompletedProcess) -> bool:
    """Whether a 403 lacks the `{"error": ...}` that the backend refuses with."""
    body, _, status = result.stdout.rpartition("\n")
    if result.returncode != 0 or not status.endswith("403"):
        return False
    try:
        refusal = json.loads(body)
    except ValueError:
        return True
    return not isinstance(refusal, dict) or "error" not in refusal


def time_left(seconds: float, started: float) -> int:
    """Whole seconds left of a request's `seconds`, begun at `started`; at 0 nothing more may be sent.
    A tenth of a second is forgiven, so a check that took no time leaves curl its usual limit."""
    return max(0, int(seconds - (time.monotonic() - started) + 0.1))


def _remove_leftover_bodies() -> None:
    """Old bodies this account left behind."""
    for path in glob.glob(os.path.join(tempfile.gettempdir(), _BODY_PREFIX + "*")):
        try:
            info = os.lstat(path)
            if (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                    and time.time() - info.st_mtime > _LEFTOVER_SECONDS):
                os.unlink(path)
        except OSError:
            continue


def _send(method: str, url: str, headers: Dict[str, str], body: str, max_time: float, timeout: float,
          started: float, connects: bool, body_path: Optional[str] = None) -> Optional[subprocess.CompletedProcess]:
    own_path = None
    try:
        if body_path is None:
            # From a file: nscurl cuts a body on stdin at 64 KB.
            _remove_leftover_bodies()
            fd, own_path = tempfile.mkstemp(prefix=_BODY_PREFIX, suffix=".json")
            with os.fdopen(fd, "wb") as handle:
                handle.write(body.encode("utf-8"))
        # The proxy check and writing the body can take seconds, which count against the caller's limits.
        left = time_left(max_time, started)
        if not left:
            return None
        args = [NSCURL_PATH, "-i", "--ignore-location", "--fast-connect-timeout",
                "-m", str(left), "-M", method, "-T", body_path or own_path,
                # As curl asks. nscurl can print nothing at all of a compressed reply that was cut off.
                "-H", "Accept-Encoding: identity"]
        for name, value in headers.items():
            args += ["-H", f"{name}: {value}"]
        result = subprocess.run(args + [url], capture_output=True, timeout=timeout - (time.monotonic() - started))
    except OSError:
        return None
    finally:
        if own_path:
            try:
                os.unlink(own_path)
            except OSError:
                pass

    def outcome(code: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess([NSCURL_PATH], code, stdout, stderr)

    # nscurl exits 0 whatever happened, so its output decides.
    reply = re.sub(rb"\A(?:HTTP/\S+ 1\d\d.*?\r?\n\r?\n)+", b"", result.stdout, flags=re.DOTALL)
    status = re.match(rb"HTTP/\S+ (\d{3})", reply)
    if not status:
        error = result.stderr.decode("utf-8", "replace")
        code = re.search(r"Domain=NSURLErrorDomain Code=(-\d+)", error)
        # No error at all proves nothing: nscurl can be killed right after the backend took the request.
        if code and (code.group(1) in _NEVER_SENT or _CONNECT_TIMED_OUT in error):
            return None
        return outcome(_CURL_NO_REPLY, "\n1 000" if connects else "\n000",
                       f"nscurl: no reply ({code.group(1) if code else 'no error given'})")

    code = status.group(1).decode()
    head, *rest = re.split(rb"\r?\n\r?\n", reply, maxsplit=1)
    text = b"".join(rest).decode("utf-8", "replace")
    # nscurl still prints the status of a reply it lost part or all of, and says so only for some 2xx.
    length = re.search(rb"(?im)^content-length:[ \t]*(\d+)", head)
    cut_off = False
    if length and not re.search(rb"(?im)^content-encoding:", head):
        cut_off = len(b"".join(rest)) < int(length.group(1))
    elif (text.strip() or code not in _EMPTY_REPLY_CODES) and re.search(rb"(?im)^content-type:[ \t]*application/json", head):
        # Nor does it say so for a chunked reply cut between chunks, which only its JSON can show.
        try:
            json.loads(text)
        except ValueError:
            cut_off = True
    elif not text.strip():
        cut_off = bool(text) or b"content-encoding:" in head.lower()
    if cut_off or b"Load failed with error" in result.stderr:
        return outcome(_CURL_CUT_OFF, stderr="nscurl: incomplete reply")
    return outcome(0, f"{text}\n{'1 ' if connects else ''}{code}")
