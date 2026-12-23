"""Sends a report with macOS's nscurl, which negotiates post-quantum key exchange; the system curl does not.

Callers try `send` once and run their own curl command whenever it returns None, so any Mac or
request it does not suit keeps today's behaviour. nscurl trusts the system keychain, so a customer's
own root CA (Zscaler) works as it does with curl."""
import json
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
# Past this, a second try with curl could outlast the caller's deadline.
_FALLBACK_WITHIN_SECONDS = 2

# curl's exit codes for the same outcomes, which callers already act on.
_CURL_COULD_NOT_CONNECT, _CURL_CUT_OFF, _CURL_NO_REPLY = 7, 18, 52

# Set by the first failure, so a Mac where nscurl is blocked or hangs pays for it once per run.
_failed = False


def _curl_configured() -> bool:
    if any(os.environ.get(name) for name in CURL_ENV_NAMES):
        return True
    places = [os.path.join(os.environ[key], name) for key, name in CURLRC_PLACES if os.environ.get(key)]
    return any(os.path.isfile(place) for place in places + [os.path.expanduser("~/.curlrc")])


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
    if _failed or not usable(url):
        return None
    _failed = True
    try:
        result = _send(method, url, headers, body, max_time, timeout, connects)
    except subprocess.TimeoutExpired:
        raise
    except Exception:
        return None
    _failed = result is None or result.returncode != 0
    return result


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
        quick = time.monotonic() - started < _FALLBACK_WITHIN_SECONDS
        if code is None and quick:  # blocked or crashed before it could try
            return None
        if code and (code.group(1) in _NEVER_SENT or _CONNECT_TIMED_OUT in error):
            if quick:
                return None
            return outcome(_CURL_COULD_NOT_CONNECT, "\n0 000" if connects else "\n000", "nscurl: could not connect")
        return outcome(_CURL_NO_REPLY, "\n1 000" if connects else "\n000",
                       f"nscurl: no reply ({code.group(1) if code else 'no error given'})")

    code = status.group(1).decode()
    text = (re.split(rb"\r?\n\r?\n", reply, maxsplit=1) + [b""])[1].decode("utf-8", "replace")
    if code.startswith("2") and text.lstrip()[:1] in ("{", "["):
        try:
            json.loads(text)
        except ValueError:
            # nscurl reports a reply cut off mid-body as a success.
            return outcome(_CURL_CUT_OFF, stderr="nscurl: incomplete reply")
    return outcome(0, f"{text}\n{'1 ' if connects else ''}{code}")
