"""Sends a report with macOS's nscurl, which negotiates post-quantum key exchange; the system curl does not.

Callers try `send` once and run their own curl command whenever it returns None, so any Mac or
request it does not suit keeps today's behaviour. nscurl trusts the system keychain, so a customer's
own root CA (Zscaler) works as it does with curl."""
import json
import math
import os
import re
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
# An exit with no reply or error this soon means nscurl was blocked or crashed before it could try.
_BLOCKED_WITHIN_SECONDS = 2

# curl's exit codes for the same outcomes, which callers already act on.
_CURL_CUT_OFF, _CURL_NO_REPLY = 18, 52

# Set by the first failure or ineligible check, so a Mac pays for either once per run.
_failed = False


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
         connects: bool = False) -> Optional[subprocess.CompletedProcess]:
    """The reply as curl prints it with `-w "\\n%{http_code}"` (`"\\n%{num_connects} %{http_code}"` with
    `connects`), or None when nothing was sent and the caller should use curl.

    A request that may have been delivered is never None: it comes back with curl's own exit code,
    so the caller's rules for an uncertain send apply. Raises TimeoutExpired as subprocess.run does."""
    global _failed
    if _failed:
        return None
    _failed = True
    started = time.monotonic()
    if not usable(url):
        return None
    # The proxy check can take seconds, which count against the caller's limits.
    spent = time.monotonic() - started
    max_time, timeout = max(1, round(max_time - spent)), max(1, timeout - spent)
    timed_out = False
    try:
        result = _send(method, url, headers, body, max_time, timeout, connects)
    except subprocess.TimeoutExpired:
        timed_out = True
    except Exception:
        return None
    if timed_out:
        # A new one, raised out here: the original carries the command, and so the API key, into logs.
        raise subprocess.TimeoutExpired([NSCURL_PATH], timeout)
    _failed = result is None or result.returncode != 0
    return result


def time_left(seconds: int, started: float) -> int:
    """What curl may still use of a request's `seconds` when `send`, called at `started`, returned None."""
    return max(1, math.ceil(seconds - (time.monotonic() - started)))


def _send(method: str, url: str, headers: Dict[str, str], body: str, max_time: int, timeout: int,
          connects: bool) -> Optional[subprocess.CompletedProcess]:
    try:
        fd, body_path = tempfile.mkstemp(prefix="ai-discovery-nscurl-", suffix=".json")
    except OSError:
        return None
    started = time.monotonic()
    try:
        # From a file: nscurl cuts a body on stdin at 64 KB.
        with os.fdopen(fd, "wb") as handle:
            handle.write(body.encode("utf-8"))
        args = [NSCURL_PATH, "-i", "--ignore-location", "--fast-connect-timeout",
                "-m", str(max_time), "-M", method, "-T", body_path]
        for name, value in headers.items():
            args += ["-H", f"{name}: {value}"]
        result = subprocess.run(args + [url], capture_output=True, timeout=timeout)
    except OSError:
        return None
    finally:
        try:
            os.unlink(body_path)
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
        if code is None and time.monotonic() - started < _BLOCKED_WITHIN_SECONDS:
            return None
        if code and (code.group(1) in _NEVER_SENT or _CONNECT_TIMED_OUT in error):
            return None
        return outcome(_CURL_NO_REPLY, "\n1 000" if connects else "\n000",
                       f"nscurl: no reply ({code.group(1) if code else 'no error given'})")

    code = status.group(1).decode()
    head, *rest = re.split(rb"\r?\n\r?\n", reply, maxsplit=1)
    text = b"".join(rest).decode("utf-8", "replace")
    # nscurl still prints the status of a reply it lost part or all of, and says so only for some 2xx.
    length = re.search(rb"(?im)^content-length:[ \t]*(\d+)", head)
    encoded = re.search(rb"(?im)^content-encoding:", head)
    cut_off = (b"Load failed with error" in result.stderr
               or length and not encoded and len(b"".join(rest)) < int(length.group(1)))
    if not cut_off and text and re.search(rb"(?im)^content-type:[ \t]*application/json", head):
        try:
            json.loads(text)
        except ValueError:
            cut_off = True
    if cut_off:
        return outcome(_CURL_CUT_OFF, stderr="nscurl: incomplete reply")
    return outcome(0, f"{text}\n{'1 ' if connects else ''}{code}")
