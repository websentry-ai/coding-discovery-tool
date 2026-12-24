"""Reports sent with nscurl, against a real localhost server.

CI has no nscurl that negotiates post-quantum key exchange, so a stand-in executable takes its
arguments, makes the same request and prints what nscurl prints. The last class runs the real one."""
import json
import os
import platform
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

import scripts.coding_discovery_tools.nscurl_transport as nscurl
import scripts.coding_discovery_tools.scan_single_mcp_server as single_scan
import scripts.coding_discovery_tools.sweep_connectors as sweep
import scripts.coding_discovery_tools.utils as utils_mod
from scripts.coding_discovery_tools.s3_uploader import _curl_post_json, _curl_put_to_s3
from scripts.coding_discovery_tools.utils import send_discovery_metrics, send_report_to_backend

STAND_IN = r'''#!%s
import http.client, os, sys, time, urllib.parse
args = sys.argv[1:]
with open(os.environ["STAND_IN_LOG"], "a") as log:
    log.write("nscurl\n")
mode = os.environ.get("STAND_IN_MODE", "")
if mode == "blocked":
    sys.exit(0)
if mode == "slow":
    time.sleep(1.5)
    sys.stderr.write("Error Domain=NSURLErrorDomain Code=-1001 _kCFStreamErrorCodeKey=-2106")
    sys.exit(0)
if mode == "stalled":
    time.sleep(int(args[args.index("-m") + 1]))
    sys.stderr.write("Load failed with error: Error Domain=NSURLErrorDomain Code=-1001")
    sys.exit(0)
if mode.startswith("-"):
    sys.stderr.write("Load failed with error: Error Domain=NSURLErrorDomain Code=" + mode)
    sys.exit(0)
url = urllib.parse.urlsplit(args[-1])
headers = dict(args[i + 1].split(": ", 1) for i, arg in enumerate(args) if arg == "-H")
body = open(args[args.index("-T") + 1], "rb").read()
connection = http.client.HTTPConnection(url.netloc)
connection.request(args[args.index("-M") + 1], url.path, body, headers)
reply = connection.getresponse()
if mode == "headers only":
    sys.stdout.write("HTTP/1.1 200 OK\nContent-Length: 12\n\n")
    sys.stderr.write("Load failed with error: Error Domain=NSURLErrorDomain Code=-1005")
    sys.exit(0)
if mode == "lost":
    sys.stderr.write("Load failed with error: Error Domain=NSURLErrorDomain Code=-1005")
    sys.exit(0)
text = reply.read().decode()
if mode == "cut off":
    text = text[:-5]
sys.stdout.write("HTTP/1.1 %%d %%s\n%%s\n" %% (reply.status, reply.reason, reply.headers) + text)
'''


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.headers.get("Authorization"), self.headers.get("User-Agent"), body))
        threading.Event().wait(self.server.delay)  # time.sleep is patched out here
        code, reply = self.server.replies.pop(0) if self.server.replies else (202, b'{"ok": true}')
        self.send_response(code)
        self.send_header("Content-Length", str(len(reply)))
        self.send_header("Content-Type", "application/json" if reply[:1] == b"{" else "text/plain")
        self.end_headers()
        self.wfile.write(reply)

    do_GET = do_PUT = do_POST

    def log_message(self, *args):
        pass


class _ServerCase(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.server.seen, self.server.replies, self.server.delay = [], [], 0
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        for patcher in (patch.object(utils_mod, "_SENTRY_DSN", ""), patch.object(utils_mod.time, "sleep")):
            patcher.start()
            self.addCleanup(patcher.stop)


@unittest.skipIf(platform.system() == "Windows", "nscurl is macOS only")
class TestSendingWithNscurl(_ServerCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.log = Path(folder.name, "log")
        stand_in = Path(folder.name, "nscurl")
        stand_in.write_text(STAND_IN % sys.executable)
        stand_in.chmod(0o755)
        for patcher in (patch.object(nscurl, "NSCURL_PATH", str(stand_in)),
                        patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_failed", False),
                        patch.object(nscurl, "_BLOCKED_WITHIN_SECONDS", 30),
                        patch.dict(os.environ, {"STAND_IN_LOG": str(self.log), "STAND_IN_MODE": ""})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def nscurl_runs(self):
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def report(self, **kwargs):
        return send_report_to_backend(self.url, "key", {"device_id": "d", "tools": []}, **kwargs)

    def test_a_report_goes_out_once(self):
        response = {}
        self.assertEqual(self.report(response=response), (True, False))
        self.assertEqual(self.nscurl_runs(), 1)
        (method, auth, agent, body), = self.server.seen
        self.assertEqual((method, auth, agent), ("POST", "Bearer key", "AI-Tools-Discovery/1.0"))
        self.assertEqual(json.loads(body)["device_id"], "d")
        self.assertEqual(json.loads(response["body"]), {"ok": True})

    def test_a_request_that_never_left_goes_to_curl_in_the_same_attempt(self):
        for mode in ("blocked", "-1003", "-1004", "-1200", "-1202"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                self.server.seen.clear()
                nscurl._failed = False
                self.assertEqual(self.report(), (True, False))
                self.assertEqual(len(self.server.seen), 1)

    def test_a_slow_failure_to_connect_still_reaches_curl_within_the_time_left(self):
        real, limits = nscurl.subprocess.run, []

        def run(args, **kwargs):
            if args[0] == "curl":
                limits.append(int(args[args.index("--max-time") + 1]))
            return real(args, **kwargs)

        with patch.dict(os.environ, {"STAND_IN_MODE": "slow"}), patch.object(nscurl.subprocess, "run", run):
            self.assertEqual(_curl_post_json(self.url, "key", {"a": 1}, 10)[:2], (True, 202))
            self.assertTrue(send_discovery_metrics(self.url, "key", "d", {"m": 1}))
        self.assertEqual(len(self.server.seen), 2)
        self.assertEqual(self.nscurl_runs(), 1)
        self.assertLess(limits[0], 10)

    def test_an_unsuitable_mac_keeps_curls_full_time_and_is_checked_once(self):
        real, limits = nscurl.subprocess.run, []

        def run(args, **kwargs):
            limits.append(int(args[args.index("--max-time") + 1]))
            return real(args, **kwargs)

        with patch.object(nscurl, "usable", return_value=False) as usable, \
                patch.object(nscurl.subprocess, "run", run):
            self.assertTrue(_curl_post_json(self.url, "key", {"a": 1}, 10)[0])
            self.assertTrue(_curl_put_to_s3(self.url, "{}", 60)[0])
            self.assertEqual(self.report(), (True, False))
        self.assertEqual((limits, usable.call_count), ([10, 60, 60], 1))

    def test_a_lost_answer_is_uncertain_and_retried_with_curl(self):
        failure = {}
        with patch.dict(os.environ, {"STAND_IN_MODE": "lost"}):
            self.assertEqual(self.report(failure=failure), (True, False))
        self.assertEqual(self.nscurl_runs(), 1)
        self.assertEqual(len(self.server.seen), 2)
        self.assertEqual(failure["kind"], "uncertain")

    def test_after_one_failure_the_rest_of_the_run_uses_curl(self):
        with patch.dict(os.environ, {"STAND_IN_MODE": "blocked"}):
            for _ in range(3):
                self.assertEqual(self.report(), (True, False))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 3))

    def test_a_hung_or_broken_nscurl_still_delivers(self):
        for error in (nscurl.subprocess.TimeoutExpired("nscurl", 1), RuntimeError("unexpected")):
            with self.subTest(error=error), patch.object(nscurl, "_send", side_effect=error):
                self.server.seen.clear()
                nscurl._failed = False
                self.assertEqual(self.report(), (True, False))
                self.assertEqual(len(self.server.seen), 1)

    def test_a_refused_report_is_not_retried(self):
        self.server.replies = [(400, b'{"error": "bad"}')]
        self.assertEqual(self.report(), (False, False))
        self.assertEqual(len(self.server.seen), 1)

    def test_a_plain_text_success_is_delivered(self):
        for text in (b"OK", b"[accepted]"):
            with self.subTest(text=text):
                self.server.seen.clear()
                self.server.replies = [(200, text)]
                self.assertEqual(self.report(), (True, False))
                self.assertEqual(len(self.server.seen), 1)

    def test_a_cut_off_refusal_is_asked_for_again_with_curl(self):
        self.server.replies = [(403, b"error code: 1010")]
        with patch.dict(os.environ, {"STAND_IN_MODE": "cut off"}):
            self.assertEqual(self.report(), (True, False))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_a_server_error_is_retried_with_curl(self):
        self.server.replies = [(500, b"")]
        self.assertEqual(self.report(), (True, False))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_a_reply_cut_off_mid_body_is_not_taken_as_delivered(self):
        self.server.replies = [(200, b'{"upload_url": "htt')]
        ok, status, _, error = _curl_post_json(self.url, "key", {"a": 1}, 5)
        self.assertEqual((ok, status, error), (False, None, "nscurl: incomplete reply"))

    def test_a_reply_that_lost_its_whole_body_is_asked_for_again_with_curl(self):
        response = {}
        with patch.dict(os.environ, {"STAND_IN_MODE": "headers only"}):
            self.assertEqual(self.report(response=response), (True, False))
        self.assertEqual(json.loads(response["body"]), {"ok": True})
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_the_upload_and_metrics_use_it(self):
        body = json.dumps({"a": "x" * 300_000})
        self.server.replies = [(200, b"")]
        self.assertEqual(_curl_put_to_s3(self.url, body)[:2], (True, 200))
        self.assertEqual(self.server.seen[0][0], "PUT")
        self.assertEqual(self.server.seen[0][1], None)
        self.assertEqual(self.server.seen[0][3], body.encode())
        self.assertTrue(send_discovery_metrics(self.url, "key", "d", {"m": 1}))
        self.assertEqual(self.nscurl_runs(), 2)

    def sweep(self):
        self.server.seen.clear()
        fetches = 2 if os.environ["STAND_IN_MODE"] in ("lost", "headers only") else 1
        self.server.replies = [(200, b'{"uuids": ["uuid-1"]}')] * fetches
        with patch.object(sweep, "read_local_connectors", return_value={"uuid-1": {"name": 'A "b"', "tools": []}}):
            return sweep.run_sweep(self.url, "key", send=nscurl.send)

    def test_the_connector_sweep_uses_it(self):
        self.assertEqual(self.sweep(), (1, 0, 1))
        self.assertEqual([seen[:3] for seen in self.server.seen],
                         [("GET", "Bearer key", "AI-Tools-Discovery/1.0"), ("POST", "Bearer key", "AI-Tools-Discovery/1.0")])
        self.assertEqual(json.loads(self.server.seen[1][3])["mcp_server"]["name"], 'A "b"')
        self.assertEqual(self.nscurl_runs(), 2)

    def test_the_connector_sweep_falls_back_to_curl(self):
        for mode, requests in (("blocked", 2), ("lost", 3), ("headers only", 3)):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                nscurl._failed = False
                self.log.unlink(missing_ok=True)
                self.assertEqual(self.sweep(), (1, 0, 1))
                self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, requests))

    def test_a_hung_connector_request_goes_to_curl_within_the_deadline(self):
        real, limits = nscurl.subprocess.run, []

        def run(args, **kwargs):
            if args[0] == "curl":
                limits.append(int(args[args.index("--max-time") + 1]))
            return real(args, **kwargs)

        listed = nscurl.subprocess.CompletedProcess([], 0, '{"uuids": ["uuid-1"]}\n200', "")
        hung = nscurl.subprocess.TimeoutExpired("nscurl", 1)
        connector = {"uuid-1": {"name": "A", "tools": []}}
        for replies, requests in (([hung], ["GET", "POST"]), ([listed, hung], ["POST"])):
            for left in (None, 9):
                with self.subTest(requests=requests, left=left), patch.object(nscurl, "_send", side_effect=replies), \
                        patch.object(sweep, "read_local_connectors", return_value=connector), \
                        patch.object(nscurl.subprocess, "run", run):
                    nscurl._failed = False
                    limits.clear()
                    self.server.seen.clear()
                    self.server.replies = [(200, b'{"uuids": ["uuid-1"]}')] if "GET" in requests else []
                    deadline = None if left is None else time.monotonic() + left
                    self.assertEqual(sweep.run_sweep(self.url, "key", deadline=deadline, send=nscurl.send), (1, 0, 1))
                    self.assertEqual([seen[0] for seen in self.server.seen], requests)
                    full = [{"GET": sweep.LIST_MAX_TIME, "POST": sweep.REPORT_MAX_TIME}[name] for name in requests]
                    self.assertTrue(limits == full if left is None else max(limits) <= left, limits)

    def test_a_connector_request_nscurl_stalled_on_gets_curls_full_time(self):
        self.server.delay = 1.5
        with patch.dict(os.environ, {"STAND_IN_MODE": "stalled"}), patch.object(sweep, "LIST_MAX_TIME", 3):
            self.assertEqual(self.sweep(), (1, 0, 1))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_a_connector_request_does_not_start_curl_past_the_deadline(self):
        with patch.dict(os.environ, {"STAND_IN_MODE": "stalled"}), self.assertRaisesRegex(RuntimeError, "budget"):
            sweep.run_sweep(self.url, "key", deadline=time.monotonic() + 1.5, send=nscurl.send)
        self.assertEqual(self.server.seen, [])

    def test_a_slow_proxy_check_counts_against_the_time_limits(self):
        def slow_check(url):
            threading.Event().wait(1.2)  # time.sleep is patched out here
            return True

        with patch.object(nscurl, "usable", side_effect=slow_check), patch.object(nscurl, "_send") as sent:
            sent.return_value.returncode = 0
            for limit, left in ((10, 9), (1, 1)):
                nscurl.send("POST", self.url, {}, "{}", limit, limit + 1)
                self.assertEqual(sent.call_args.args[4], left)
                self.assertLess(sent.call_args.args[5], limit + 0.1 if limit > 1 else 1.1)

    def test_a_hung_nscurl_does_not_put_the_api_key_in_its_error(self):
        hung = nscurl.subprocess.TimeoutExpired(["nscurl", "-H", "Authorization: Bearer s3cret"], 1)
        with patch.object(nscurl, "_send", side_effect=hung), \
                self.assertRaises(nscurl.subprocess.TimeoutExpired) as raised:
            nscurl.send("GET", self.url, {}, "", 1, 1)
        self.assertNotIn("s3cret", f"{raised.exception} {raised.exception.__context__!r}")

    def test_a_single_server_scan_uses_it_and_falls_back_to_curl(self):
        server = {"name": 'A "b"', "args": ["--token", "s3cret"]}
        for mode, requests in (("", 1), ("blocked", 1), ("lost", 2), ("headers only", 2)):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}), \
                    patch.object(single_scan, "nscurl_transport", nscurl):
                nscurl._failed = False
                self.server.seen.clear()
                self.log.unlink(missing_ok=True)
                self.assertEqual(single_scan.report(self.url, "key", server).stdout.strip(), '{"ok": true}\n202')
                self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, requests))
                for method, auth, agent, body in self.server.seen:
                    self.assertEqual((method, auth, agent), ("POST", "Bearer key", "AI-Tools-Discovery/1.0"))
                    self.assertEqual(json.loads(body), {"mcp_server": server})
        nscurl._failed = False
        with patch.object(single_scan, "nscurl_transport", nscurl), \
                patch.object(nscurl, "_send", side_effect=nscurl.subprocess.TimeoutExpired("nscurl", 65)):
            self.assertEqual(single_scan.report(self.url, "key", server).stdout.strip(), '{"ok": true}\n202')

    def test_no_request_body_is_left_on_disk(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            for mode in ("", "blocked", "lost"):
                nscurl._failed = False
                with patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                    self.report()
            self.assertEqual(os.listdir(folder), [])


@unittest.skipIf(platform.system() == "Windows", "os.uname does not exist there")
class TestWhichMacsUseIt(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = {"HOME": self.home.name, "PATH": os.environ["PATH"]}
        for patcher in (patch.dict(os.environ, env, clear=True), patch.object(nscurl.sys, "platform", "darwin"),
                        patch.object(nscurl, "NSCURL_PATH", sys.executable),
                        patch.object(nscurl, "_system_proxy_configured", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def usable(self, release="25.0.0", url="https://backend.example"):
        with patch.object(nscurl.os, "uname", return_value=os.uname_result(("Darwin", "", release, "", ""))):
            return nscurl.usable(url)

    def test_macos_26_over_https_only(self):
        self.assertTrue(self.usable())
        self.assertFalse(self.usable(release="24.6.0"))
        self.assertFalse(self.usable(url="http://backend.example"))
        with patch.object(nscurl.sys, "platform", "linux"):
            self.assertFalse(self.usable())

    def test_custom_curl_or_proxy_settings_stay_on_curl(self):
        for name in nscurl.CURL_ENV_NAMES:
            with self.subTest(name=name), patch.dict(os.environ, {name: "custom"}):
                self.assertFalse(self.usable())
        with patch.object(nscurl, "_system_proxy_configured", return_value=True):
            self.assertFalse(self.usable())
        Path(self.home.name, ".curlrc").write_text("proxy = proxy.example")
        self.assertFalse(self.usable())
        with tempfile.TemporaryDirectory() as other, patch.dict(os.environ, {"HOME": other}):
            self.assertTrue(self.usable())
            account = type("Account", (), {"pw_dir": self.home.name})
            with patch("pwd.getpwuid", return_value=account):
                self.assertFalse(self.usable())

    def test_macos_proxy_settings_are_read(self):
        for output, expected in ((b"  FTPPassive : 1", False), (b"  HTTPSEnable : 0", False),
                                 (b"  HTTPSEnable : 1", True), (b"  ProxyAutoConfigEnable : 1", True)):
            done = nscurl.subprocess.CompletedProcess([], 0, output, b"")
            with self.subTest(output=output), patch.object(nscurl.subprocess, "run", return_value=done):
                self.assertEqual(REAL_PROXY_CHECK(), expected)
        with patch.object(nscurl.subprocess, "run", side_effect=FileNotFoundError):
            self.assertTrue(REAL_PROXY_CHECK())


REAL_PROXY_CHECK = nscurl._system_proxy_configured


@unittest.skipUnless(platform.system() == "Darwin" and int(platform.release().split(".")[0]) >= 25,
                     "needs the nscurl of macOS 26")
class TestRealNscurl(_ServerCase):
    def test_a_large_body_and_a_refused_connection(self):
        body = json.dumps({"a": "x" * 3_000_000})
        with patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_failed", False):
            result = nscurl.send("POST", self.url, {"Authorization": "Bearer key"}, body, 10, 15, connects=True)
            self.assertEqual((result.returncode, result.stdout), (0, '{"ok": true}\n1 202'))
            self.assertEqual(self.server.seen[0][3], body.encode())
            self.server.replies = [(200, b'{"uuids": []}')]
            self.assertEqual(sweep.fetch_unresolved_uuids(self.url, "key", send=nscurl.send), [])
            self.assertFalse(nscurl._failed)
            self.assertIsNone(nscurl.send("POST", "http://127.0.0.1:1/", {}, "{}", 5, 10))


if __name__ == "__main__":
    unittest.main()
