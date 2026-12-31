"""Sends a report with macOS's nscurl, which negotiates post-quantum key exchange; the system curl does not.

Callers try `send` once and run their own curl command whenever it returns None, so any Mac or
request it does not suit keeps today's behaviour. nscurl trusts the system keychain, so a customer's
own root CA (Zscaler) works as it does with curl.

nscurl takes headers as arguments, which every local user can read. The reports sent here pass the API key
to curl that way too; a request that keeps it out of curl's arguments must use `send_hiding_key`."""
import glob
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional
from urllib.parse import urlsplit

NSCURL_PATH = "/usr/bin/nscurl"
# Settings curl follows and nscurl does not.
CURL_ENV_NAMES = ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")
# Apple's curl only adds these to what macOS trusts; another curl may trust nothing else.
CERT_ENV_NAMES = ("CURL_CA_BUNDLE", "SSL_CERT_FILE", "SSL_CERT_DIR")
CURLRC_PLACES = (("CURL_HOME", ".curlrc"), ("CURL_HOME", ".config/curlrc"), ("XDG_CONFIG_HOME", ".curlrc"),
                 ("XDG_CONFIG_HOME", "curlrc"), ("HOME", ".curlrc"), ("HOME", ".config/curlrc"))

# NSURLError codes for a request that never left: DNS, refused, offline and TLS failures.
_NEVER_SENT = {"-1003", "-1004", "-1006", "-1009", "-1022"} | {str(code) for code in range(-1206, -1199)}
# --fast-connect-timeout giving up after about 10 seconds, like curl's --connect-timeout here.
_CONNECT_TIMED_OUT = "_kCFStreamErrorCodeKey=-2106"
_BODY_PREFIX = "ai-discovery-nscurl-"
_LEFTOVER_SECONDS = 3600

# curl's exit codes for the same outcomes, which callers already act on.
_CURL_CUT_OFF, _CURL_NO_REPLY = 18, 52

# Set by the first failure or ineligible check, so a Mac pays for either once per run.
_failed = False
# Why curl took over, as said by whichever failure or check came first. None on a Mac too old for nscurl.
failure_reason: Optional[str] = None
# What the last check found that keeps a new enough Mac on curl.
_unsuitable: Optional[str] = None
# One entry per request being sent.
_under_way = set()
# The org's switch, the one its hooks follow. A scan starts with the last scan's answer, on before the first,
# and follows the backend's reply to its own start from then on.
_enabled = False
# Sentry's hosts it failed for: they are not the backend's, so neither failure stops it for the other.
_failed_error_hosts = set()


class _NotAccepted(Exception):
    """Nothing was sent, or it was refused, so curl may send it; the text says why."""


def start_with(enabled: bool) -> None:
    global _enabled
    _enabled = enabled


def is_enabled() -> bool:
    return _enabled


def follow_switch(scan_start_response: Dict) -> None:
    global _enabled
    try:
        _enabled = json.loads(scan_start_response.get("body") or "").get("nscurl_enabled") is True
    except Exception:
        _enabled = False


def _curl_settings() -> List[str]:
    """Names only: a proxy's value can hold a password."""
    blocking = CURL_ENV_NAMES + (() if shutil.which("curl") == "/usr/bin/curl" else CERT_ENV_NAMES)
    names = [name for name in blocking if os.environ.get(name)]
    places = [os.path.join(os.environ[key], name) for key, name in CURLRC_PLACES if os.environ.get(key)]
    # curl also looks in the account's own home, which a managed run's HOME can differ from.
    import pwd  # not on Windows
    home = pwd.getpwuid(os.geteuid()).pw_dir
    places += [os.path.join(home, ".curlrc"), os.path.join(home, ".config/curlrc")]
    return names + [".curlrc"] if any(os.path.isfile(place) for place in places) else names


def _system_proxy_configured() -> bool:
    """Whether macOS settings name a proxy, which nscurl follows and curl does not. Raises when unknown."""
    result = subprocess.run(["/usr/sbin/scutil", "--proxy"], capture_output=True, timeout=2, check=True)
    return bool(re.search(
        rb"\b(HTTPEnable|HTTPSEnable|SOCKSEnable|ProxyAutoConfigEnable|ProxyAutoDiscoveryEnable) : 1\b",
        result.stdout))


def usable(url: str) -> bool:
    global _unsuitable
    try:
        if not (sys.platform == "darwin" and int(os.uname().release.split(".")[0]) >= 25
                and url.startswith("https://")):
            return False
        settings = _curl_settings()
        _unsuitable = ("nscurl is missing" if not os.access(NSCURL_PATH, os.X_OK)
                       else f"curl has its own settings ({', '.join(settings)})" if settings
                       else "a system proxy is set" if _system_proxy_configured() else None)
    except Exception as error:
        _unsuitable = f"the check failed ({type(error).__name__})"
    return _unsuitable is None


def leave_the_rest_to_curl_if_busy() -> None:
    """For a run being stopped: what is still being sent may be hung, and its last message cannot wait to find out."""
    global _failed
    if _under_way:
        _failed = True


def send(method: str, url: str, headers: Dict[str, str], body: Optional[str], max_time: int, timeout: int,
         connects: bool = False, body_path: Optional[str] = None, deadline: Optional[float] = None,
         key_in_file: bool = False) -> Optional[subprocess.CompletedProcess]:
    """The reply as curl prints it with `-w "\\n%{http_code}"` (`"\\n%{num_connects} %{http_code}"` with
    `connects`), or None when nothing was sent, or it was refused, and the caller should use curl for `time_left`.
    `body_path` is a file that already holds `body`. nscurl neither starts nor runs past `deadline`.

    A request that may have been delivered is never None: it comes back with curl's own exit code,
    so the caller's rules for an uncertain send apply. Raises TimeoutExpired as subprocess.run does."""
    global _failed, failure_reason
    if _failed or not _enabled:
        return None
    started = time.monotonic()
    if not usable(url):
        _failed, failure_reason = True, failure_reason or _unsuitable
        return None
    if deadline is not None:
        max_time, timeout = min(max_time, deadline - started), min(timeout, deadline - started)
    result, timed_out, request = None, False, object()
    _under_way.add(request)
    try:
        result = _send(method, url, headers, body, max_time, timeout, started, connects, body_path, key_in_file)
        reason = result.stderr if result.returncode else None
    except subprocess.TimeoutExpired:
        timed_out, reason = True, "no answer in time"
    except _NotAccepted as error:
        reason = str(error)
    except Exception as error:
        reason = type(error).__name__
    if reason:
        # Only a failure sets these: requests can overlap, and one that worked must not undo it.
        _failed, failure_reason = True, failure_reason or reason
    # After the failure is marked, so a run being stopped sees one or the other.
    _under_way.discard(request)
    if timed_out:
        # A new one, raised out here: the original carries the command, and so the API key, into logs.
        raise subprocess.TimeoutExpired([NSCURL_PATH], timeout)
    return result


def send_hiding_key(method: str, url: str, headers: Dict[str, str], body: Optional[str], max_time: int,
                    timeout: int, deadline: Optional[float] = None) -> Optional[subprocess.CompletedProcess]:
    """`send` with the API key off the arguments, for a request that is safe to repeat: None after any failure."""
    try:
        result = send(method, url, headers, body, max_time, timeout, deadline=deadline, key_in_file=True)
    except subprocess.TimeoutExpired:
        return None
    return result if result is not None and result.returncode == 0 else None


def send_error_report(url: str, headers: Dict[str, str], body_path: str, max_time: int) -> bool:
    """Whether Sentry answered. If not, curl may send it again: the event's id shows it is the same one."""
    host, started = urlsplit(url).netloc, time.monotonic()
    if not _enabled or host in _failed_error_hosts or max_time < 1:
        return False
    try:
        result = usable(url) and _send("POST", url, headers, None, max_time, max_time, started, False, body_path,
                                       busy_is_an_answer=True)
    except Exception:
        result = None
    if result and result.returncode == 0:
        return True
    _failed_error_hosts.add(host)
    return False


def time_left(seconds: float, started: float) -> int:
    """Whole seconds left of a request's `seconds`, begun at `started`; at 0 nothing more may be sent.
    A tenth of a second is forgiven, so a check that took no time leaves curl its usual limit."""
    return max(0, int(seconds - (time.monotonic() - started) + 0.1))


def _remove_leftover_bodies() -> None:
    """Bodies left by a run that was killed mid-send; no send lasts this long."""
    for path in glob.glob(os.path.join(tempfile.gettempdir(), _BODY_PREFIX + "*")):
        try:
            if time.time() - os.lstat(path).st_mtime > _LEFTOVER_SECONDS:
                os.unlink(path)
        except OSError:
            continue


def _key_config(authorization: str) -> bytes:
    """An nscurl configuration that adds the auth header. The other settings are nscurl's own defaults,
    which a configuration without them would turn off."""
    uid = plistlib.UID
    return plistlib.dumps({
        "$version": 100000, "$archiver": "NSKeyedArchiver", "$top": {"root": uid(1)},
        "$objects": [
            "$null",
            {"$class": uid(6), "HTTPAdditionalHeaders": uid(2), "TLSMinimumSupportedProtocol": 8,
             "HTTPMaximumConnectionsPerHost": 6, "timeoutIntervalForRequest": 60.0,
             "allowsCellularAccess": True, "allowsConstrainedNetworkAccess": True, "_allowsVirtualInterfaces": True,
             "_allowsTLSSessionResumption": True, "_allowsTLSFallback": True, "usesClassicLoadingMode": True},
            {"$class": uid(5), "NS.keys": [uid(3)], "NS.objects": [uid(4)]},
            "Authorization", authorization,
            {"$classname": "NSDictionary", "$classes": ["NSDictionary", "NSObject"]},
            {"$classname": "NSURLSessionConfiguration", "$classes": ["NSURLSessionConfiguration", "NSObject"]},
        ]}, fmt=plistlib.FMT_BINARY)


def _send(method: str, url: str, headers: Dict[str, str], body: Optional[str], max_time: float, timeout: float,
          started: float, connects: bool, body_path: Optional[str] = None,
          key_in_file: bool = False, busy_is_an_answer: bool = False) -> subprocess.CompletedProcess:
    own_paths = []

    def private_file(data: bytes) -> str:
        fd, path = tempfile.mkstemp(prefix=_BODY_PREFIX, suffix=".json")
        own_paths.append(path)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        return path

    try:
        if body_path is None:
            _remove_leftover_bodies()
            # From a file: nscurl cuts a body on stdin at 64 KB.
            body_path = private_file(body.encode("utf-8")) if body is not None else None
        config = []
        if key_in_file:
            headers = dict(headers)
            config = ["--effective-configuration-read", private_file(_key_config(headers.pop("Authorization")))]
        # The proxy check and writing the body can take seconds, which count against the caller's limits.
        left = time_left(max_time, started)
        if not left:
            raise _NotAccepted("no time left")
        args = [NSCURL_PATH, "-i", "--ignore-location", "--fast-connect-timeout",
                "-m", str(left), "-M", method, *(("-T", body_path) if body_path else ()), *config,
                # As curl asks. nscurl can print nothing at all of a compressed reply that was cut off.
                "-H", "Accept-Encoding: identity"]
        for name, value in headers.items():
            # Named so the server's logs tell nscurl's reports from curl's.
            args += ["-H", f"{name}: {value} nscurl" if name == "User-Agent" else f"{name}: {value}"]
        result = subprocess.run(args + [url], capture_output=True, timeout=timeout - (time.monotonic() - started))
    finally:
        for path in own_paths:
            try:
                os.unlink(path)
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
            raise _NotAccepted(f"not sent ({code.group(1)})")
        return outcome(_CURL_NO_REPLY, "\n1 000" if connects else "\n000",
                       f"nscurl: no reply ({code.group(1) if code else 'no error given'})")

    code = status.group(1).decode()
    if busy_is_an_answer and code == "429":
        return outcome(0, code)
    if code[0] != "2":
        # Not accepted, even if the reply is cut off. Something may be refusing nscurl alone, so curl asks again.
        raise _NotAccepted(f"HTTP {code}")
    head, *rest = re.split(rb"\r?\n\r?\n", reply, maxsplit=1)
    text = b"".join(rest).decode("utf-8", "replace")
    # nscurl still prints the status of a reply it lost part or all of, and says so only for some 2xx.
    length = re.search(rb"(?im)^content-length:[ \t]*(\d+)", head)
    cut_off = False
    if length and not re.search(rb"(?im)^content-encoding:", head):
        cut_off = len(b"".join(rest)) < int(length.group(1))
    elif re.search(rb"(?im)^content-type:[ \t]*application/json", head):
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
