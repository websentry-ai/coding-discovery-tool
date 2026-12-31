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
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import scripts.coding_discovery_tools.cache as cache
import scripts.coding_discovery_tools.nscurl_transport as nscurl
import scripts.coding_discovery_tools.scan_single_mcp_server as single_scan
import scripts.coding_discovery_tools.sweep_connectors as sweep
import scripts.coding_discovery_tools.utils as utils_mod
import scripts.coding_discovery_tools.s3_uploader as s3
from scripts.coding_discovery_tools.s3_uploader import _curl_post_json, _curl_put_to_s3
from tests.test_queue_drain_budget import _DrivesMain, adm
from scripts.coding_discovery_tools.utils import send_discovery_metrics, send_report_to_backend, send_scan_event

STAND_IN = r'''#!%s
import http.client, os, plistlib, sys, time, urllib.parse
args = sys.argv[1:]
with open(os.environ["STAND_IN_LOG"], "a") as log:
    log.write("nscurl\n")
mode = os.environ.get("STAND_IN_MODE", "")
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
body = open(args[args.index("-T") + 1], "rb").read() if "-T" in args else None
if "--effective-configuration-read" in args:
    with open(args[args.index("--effective-configuration-read") + 1], "rb") as config:
        headers.update([plistlib.load(config)["$objects"][3:5]])
connection = http.client.HTTPConnection(url.netloc)
connection.request(args[args.index("-M") + 1], url.path, body, headers)
reply = connection.getresponse()
if mode == "headers only":
    sys.stdout.write("HTTP/1.1 200 OK\nContent-Length: 12\n\n")
    sys.stderr.write("Load failed with error: Error Domain=NSURLErrorDomain Code=-1005")
    sys.exit(0)
if mode == "killed":
    os.kill(os.getpid(), 9)
if mode == "lost":
    sys.stderr.write("Load failed with error: Error Domain=NSURLErrorDomain Code=-1005")
    sys.exit(0)
text = reply.read().decode()
if mode == "cut off":
    text = text[:-5]
if mode == "chunked, cut off":
    text = text[:-5]
    del reply.headers["Content-Length"]
if mode == "empty, cut off":
    text = ""
    del reply.headers["Content-Length"]
if mode in ("compressed, cut off", "blank, cut off"):
    text = " " if mode[0] == "b" else ""
    del reply.headers["Content-Length"]
    reply.headers["X-Reply" if text else "Content-Encoding"] = "gzip"
sys.stdout.write("HTTP/1.1 %%d %%s\n%%s" %% (reply.status, reply.reason, reply.headers) + text)
'''


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.headers.get("Authorization"), self.headers.get("User-Agent"), body))
        self.server.paths.append(self.path)
        threading.Event().wait(self.server.delay)  # time.sleep is patched out here
        code, reply = self.server.replies.pop(0) if self.server.replies else self.server.usual
        self.send_response(code)
        self.send_header("Content-Length", str(len(reply)))
        self.send_header("Content-Type", "application/json" if reply[:1] == b"{" else "text/plain")
        self.end_headers()
        self.wfile.write(reply)

    do_GET = do_PUT = do_POST

    def log_message(self, *args):
        pass


class _Server(HTTPServer):
    """Answers every request with the same 200 reply."""

    def __init__(self, reply):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.seen, self.replies, self.paths, self.delay, self.usual = [], [], [], 0, (200, reply)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def bodies(self):
        return [json.loads(body or b"{}") for _, _, _, body in list(self.seen)]

    def close(self):
        self.shutdown()
        self.server_close()


class _ServerCase(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.server.seen, self.server.replies, self.server.delay, self.server.paths = [], [], 0, []
        self.server.usual = (202, b'{"ok": true}')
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
                        patch.object(nscurl, "failure_reason", None), patch.object(nscurl, "_enabled", True),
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
        self.assertEqual((method, auth, agent), ("POST", "Bearer key", "AI-Tools-Discovery/1.0 nscurl"))
        self.assertEqual(json.loads(body)["device_id"], "d")
        self.assertEqual(json.loads(response["body"]), {"ok": True})

    def error_report(self):
        """Sends one to Sentry and one to GlitchTip, and returns how often each path was asked and by whom."""
        self.server.paths.clear()
        self.log.unlink(missing_ok=True)
        dsn = self.url.replace("//", "//public@")
        with patch.object(utils_mod, "_SENTRY_DSN", dsn + "/1"), patch.object(utils_mod, "_GLITCHTIP_DSN", dsn + "/2"), \
                patch.object(utils_mod, "_is_ci_or_local_event", return_value=False), \
                patch.object(nscurl, "_failed_error_hosts", self.failed_hosts):
            utils_mod.reset_sentry_run_state()
            utils_mod.report_to_sentry(RuntimeError("made up"), {"phase": "test"})
        return self.nscurl_runs(), [path.split("/")[2] for path in self.server.paths]

    def test_error_reports_go_out_once_with_nscurl(self):
        for status, mode in ((200, ""), (429, ""), (429, "chunked, cut off")):  # busy, which curl would not be spared
            with self.subTest(status=status, mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                self.server.usual, self.failed_hosts = (status, b'{"id": "1"}'), set()
                self.assertEqual(self.error_report(), (2, ["1", "2"]))

    def test_error_reports_sent_together_all_go_out_with_nscurl(self):
        self.server.usual, self.failed_hosts = (200, b'{"id": "1"}'), set()
        event = self.log.with_name("event")
        event.write_text("{}")
        with patch.object(nscurl, "_failed_error_hosts", set()), ThreadPoolExecutor(4) as pool:
            sent = list(pool.map(lambda _: nscurl.send_error_report(self.url, {}, str(event), 5), range(8)))
        self.assertEqual((sent, self.nscurl_runs()), ([True] * 8, 8))

    def test_error_reports_nscurl_cannot_send_go_out_with_curl(self):
        for mode, paths in (("-1004", ["1", "2"]), ("lost", ["1", "1", "2"])):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                self.failed_hosts = set()
                self.assertEqual(self.error_report(), (1, paths))
                self.assertEqual(self.error_report(), (0, ["1", "2"]))
                self.assertFalse(nscurl._failed)  # the backend's reports still go out with nscurl

    def test_error_reports_follow_the_switch_but_not_a_backend_failure(self):
        for name, value, runs in (("_enabled", False, 0), ("_failed", True, 2)):
            with self.subTest(name=name), patch.object(nscurl, name, value):
                self.failed_hosts = set()
                self.assertEqual(self.error_report(), (runs, ["1", "2"]))
                self.assertIs(getattr(nscurl, name), value)

    def test_curl_keeps_a_second_when_nscurl_hangs_on_an_error_report(self):
        self.failed_hosts = set()
        started = time.monotonic()
        with patch.dict(os.environ, {"STAND_IN_MODE": "stalled"}):
            self.assertEqual(self.error_report(), (1, ["1", "2"]))
        self.assertLess(time.monotonic() - started, 4)

    def test_a_request_that_never_left_goes_to_curl_in_the_same_attempt(self):
        for mode in ("-1003", "-1004", "-1200", "-1202"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                self.server.seen.clear()
                nscurl._failed = False
                self.assertEqual(self.report(), (True, False))
                self.assertEqual(len(self.server.seen), 1)

    def test_a_slow_failure_to_connect_leaves_metrics_the_rest_of_their_time(self):
        real, limits = nscurl.subprocess.run, []

        def run(args, **kwargs):
            if args[0] == "curl":
                limits.append(int(args[args.index("--max-time") + 1]))
            return real(args, **kwargs)

        with patch.dict(os.environ, {"STAND_IN_MODE": "slow"}), patch.object(nscurl.subprocess, "run", run):
            self.assertTrue(send_discovery_metrics(self.url, "key", "d", {"m": 1}))
        self.assertEqual((len(self.server.seen), self.nscurl_runs()), (1, 1))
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
        """Also when nscurl died without a word, which it can do right after the backend took the report."""
        for mode in ("lost", "killed"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}), \
                    patch.object(utils_mod, "_backoff", return_value=True) as backoff:
                nscurl._failed = False
                self.server.seen.clear()
                self.log.unlink(missing_ok=True)
                failure = {}
                self.assertEqual(self.report(failure=failure), (True, False))
                self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))
                self.assertEqual((failure["kind"], backoff.call_count), ("uncertain", 1))
                self.assertEqual([agent for _, _, agent, _ in self.server.seen],
                                 ["AI-Tools-Discovery/1.0 nscurl", "AI-Tools-Discovery/1.0"])

    def test_nscurl_that_cannot_start_sent_nothing(self):
        failure = {}
        with patch.object(nscurl, "NSCURL_PATH", "/dev/null"), \
                patch.object(utils_mod, "_backoff", side_effect=AssertionError("waited")):
            self.assertEqual(self.report(failure=failure), (True, False))
        self.assertEqual((failure["kind"], len(self.server.seen)), ("delivered", 1))

    def test_a_complete_reply_that_is_not_json_is_delivered_once(self):
        self.server.replies = [(202, b'{"a":')]
        failure = {}
        self.assertEqual(self.report(failure=failure), (True, False))
        self.assertEqual((failure["kind"], len(self.server.seen)), ("delivered", 1))

    def test_a_chunked_reply_cut_off_is_asked_for_again_with_curl(self):
        for mode in ("chunked, cut off", "compressed, cut off", "blank, cut off"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                nscurl._failed, response = False, {}
                self.server.seen.clear()
                self.log.unlink(missing_ok=True)
                self.assertEqual(self.report(response=response), (True, False))
                self.assertEqual(json.loads(response["body"]), {"ok": True})
                self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def upload(self, trouble, step, deadline=None):
        """A tool report through all three S3 steps, with nscurl in `trouble` on one of them."""
        self.server.seen.clear()
        self.server.paths.clear()
        nscurl._failed = False
        link = json.dumps({"upload_url": self.url + "/s3", "object_key": "k"}).encode()
        real, calls = nscurl._send, []

        def send(method, url, *args):
            calls.append(url)
            if not url.endswith(step):
                return real(method, url, *args)
            if isinstance(trouble, Exception):
                raise trouble
            if trouble == "killed":  # the server saw it
                real(method, url, *args)
            return nscurl.subprocess.CompletedProcess([], 52, "\n000", "nscurl: no reply")

        self.server.replies = [(200, link)] * (1 + (step == "/upload-url/" and trouble == "killed")) + [(200, b"{}")] * 5
        failure = {}
        with patch.object(nscurl, "_send", side_effect=send):
            done = s3.try_s3_upload(self.url, "key", {"device_id": "d", "tools": [{}]}, failure=failure, deadline=deadline)
        return done[0], failure.get("kind"), [path.rsplit("/", 2 if path.endswith("/") else 1)[1] for path in self.server.paths]

    def test_an_upload_step_nscurl_hung_on_or_lost_is_done_by_curl(self):
        hung = nscurl.subprocess.TimeoutExpired("nscurl", 1)
        for step in ("/upload-url/", "/s3", "/from-s3/"):
            name = step.strip("/")
            with self.subTest(step=step):
                self.assertEqual(self.upload(hung, step), (True, None, ["upload-url", "s3", "from-s3"]))
                done, kind, paths = self.upload("killed", step)
                self.assertEqual((done, kind, paths.count(name), paths[-1]), (True, None, 2, "from-s3"))

    def test_an_upload_does_not_turn_to_curl_past_the_deadline(self):
        def hang(*args):
            threading.Event().wait(1.2)
            raise nscurl.subprocess.TimeoutExpired("nscurl", 1)

        with patch.object(nscurl, "_send", side_effect=hang), \
                patch.object(s3.subprocess, "run", side_effect=AssertionError("sent past the deadline")):
            result = _curl_put_to_s3(self.url, "{}", 60, deadline=time.monotonic() + 2)
        self.assertEqual(result, (False, None, "", "timeout"))

    def test_every_step_of_an_upload_carries_the_deadline(self):
        deadline = time.monotonic() + 60
        with patch.object(s3, "_nscurl_first", side_effect=s3._nscurl_first) as first:
            self.assertEqual(self.upload("killed", "/no step", deadline)[0], True)
        self.assertEqual([call.args[7] for call in first.call_args_list], [deadline] * 3)

    def test_nothing_is_sent_once_the_time_is_spent(self):
        """By a proxy check or a slow failure to connect: neither nscurl nor curl may start."""
        def slow_check(url):
            threading.Event().wait(1.2)  # time.sleep is patched out here
            return True

        real = nscurl.subprocess.run
        with patch.object(nscurl, "usable", side_effect=slow_check), patch.object(nscurl.subprocess, "run") as run:
            late = time.monotonic() + 2.1
            self.assertEqual(_curl_post_json(self.url, "key", {}, 2, deadline=late)[3], "timeout")
            run.assert_not_called()
            nscurl._failed = False
            with patch.object(utils_mod, "METRICS_TIMEOUT_SECONDS", 2):
                self.assertFalse(send_discovery_metrics(self.url, "key", "d", {}))
            run.assert_not_called()
            nscurl._failed, failure = False, {}
            self.assertEqual(self.report(deadline=time.monotonic() + 2.1, failure=failure), (False, True))
            run.assert_not_called()
            self.assertEqual(failure["kind"], "unreachable")
        self.assertIs(nscurl.subprocess.run, real)

    def test_the_proxy_check_counts_against_nscurls_limits(self):
        def slow_check(url):
            threading.Event().wait(1.2)
            return True

        with patch.object(nscurl, "usable", side_effect=slow_check), patch.object(nscurl.subprocess, "run") as run:
            nscurl.send("POST", self.url, {}, "{}", 10, 11)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("-m") + 1], "8")
        self.assertLess(run.call_args.kwargs["timeout"], 9.9)

    def sends_after_a_slow_file(self, deadline, usable, request):
        """What `request` starts, as (client, its own limit, the process limit), on a clock where
        writing the body takes two seconds and nothing else takes any."""
        clock, started, make = [1000.0], [], tempfile.mkstemp

        def slow_file(*args, **kwargs):
            clock[0] += 2
            return make(*args, **kwargs)

        def run(args, **kwargs):
            client = "curl" if args[0] == "curl" else "nscurl"
            limit = int(args[args.index("--max-time" if client == "curl" else "-m") + 1])
            started.append((client, limit, kwargs["timeout"]))
            clock[0] += kwargs["timeout"]
            raise nscurl.subprocess.TimeoutExpired(args, kwargs["timeout"])

        nscurl._failed = False
        with patch.object(nscurl, "usable", return_value=usable), patch.object(time, "monotonic", lambda: clock[0]), \
                patch.object(tempfile, "mkstemp", slow_file), patch.object(nscurl.subprocess, "run", run):
            self.assertEqual(request(1000.0 + deadline), (False, None, "", "timeout"))
        return started

    def put(self, deadline):
        return _curl_put_to_s3(self.url, "{}", min(180, int(deadline - 1000)), kill_grace=1, deadline=deadline)

    def post(self, deadline):
        return _curl_post_json(self.url, "key", {}, min(30, int(deadline - 1000)), kill_grace=1,
                               retry_with_curl=True, deadline=deadline)

    def test_nothing_starts_once_writing_the_file_has_used_up_the_deadline(self):
        for request, usable in ((self.put, True), (self.put, False), (self.post, True)):
            for deadline in (1, 2, 2.9):
                with self.subTest(request=request.__name__, usable=usable, deadline=deadline):
                    self.assertEqual(self.sends_after_a_slow_file(deadline, usable, request), [])

    def test_what_starts_after_a_slow_file_ends_by_the_deadline(self):
        for request in (self.put, self.post):
            # A hung nscurl is stopped at the deadline, its grace included, which leaves curl nothing.
            self.assertEqual(self.sends_after_a_slow_file(5, True, request), [("nscurl", 3, 3)])
        self.assertEqual(self.sends_after_a_slow_file(5, False, self.put), [("curl", 3, 4)])

    def test_curl_after_a_hung_nscurl_gets_only_what_the_deadline_leaves(self):
        self.assertEqual(self.sends_after_a_slow_file(300, True, self.put),
                         [("nscurl", 180, 181), ("curl", 117, 118)])

    def hiding_requests(self):
        """The commands behind a connector sweep and a single check, which keep the token off the process list."""
        real, seen = nscurl.subprocess.run, []

        def run(args, **kwargs):
            seen.append(args)
            return real(args, **kwargs)

        # Every copy of the transport these could be given: one is a script, which imports by another name.
        copies = [module for name, module in list(sys.modules.items()) if name.endswith("tools.nscurl_transport")]
        for copy in copies:
            for name, value in (("usable", lambda url: True), ("_failed", False), ("_enabled", True),
                                ("NSCURL_PATH", nscurl.NSCURL_PATH)):
                patcher = patch.object(copy, name, value)
                patcher.start()
                self.addCleanup(patcher.stop)
        self.server.replies = [(200, b'{"uuids": ["uuid-1"]}')] * 2  # curl asks again after a lost reply
        with patch.object(nscurl.subprocess, "run", run), \
                patch.object(sweep, "read_local_connectors", return_value={"uuid-1": {"name": "A", "tools": []}}):
            self.assertEqual(sweep.run_sweep(self.url, "s3cret", send_hiding_key=nscurl.send_hiding_key), (1, 0, 1))
            single_scan.report(self.url, "s3cret", {"name": "A"})
        self.assertNotIn("s3cret", str(seen))
        self.assertEqual({auth for _, auth, _, _ in self.server.seen}, {"Bearer s3cret"})
        return ["curl" if args[0] == "curl" else "nscurl" for args in seen]

    def test_requests_that_hide_the_token_from_the_process_list_still_do(self):
        self.assertEqual(self.hiding_requests(), ["nscurl"] * 3)
        self.assertEqual([(command, body[:1]) for command, _, _, body in self.server.seen],
                         [("GET", b""), ("POST", b"{"), ("POST", b"{")])

    def test_the_token_stays_hidden_when_curl_takes_over(self):
        for mode in ("-1004", "lost"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                self.server.seen.clear()
                # The single check has a copy of the transport of its own, so it finds out for itself.
                self.assertEqual(self.hiding_requests(), ["nscurl", "curl", "curl", "nscurl", "curl"])

    def test_a_sweep_nscurl_hung_on_ends_by_its_deadline(self):
        def hang(*args, **kwargs):
            now[0] += 20
            raise nscurl.subprocess.TimeoutExpired("nscurl", 20)

        now = [1000.0]
        with patch.object(nscurl, "_send", hang), patch.object(sweep.time, "monotonic", lambda: now[0]), \
                patch.object(sweep, "_run_curl", return_value=("200", "{}")) as curl:
            sweep.fetch_unresolved_uuids(self.url, "key", max_time=30, deadline=1032.0,
                                         send_hiding_key=nscurl.send_hiding_key)
            self.assertEqual(curl.call_args.kwargs["timeout"], 12 + sweep.CURL_KILL_GRACE)
            nscurl._failed = False
            with self.assertRaises(RuntimeError):
                sweep.fetch_unresolved_uuids(self.url, "key", max_time=30, deadline=now[0] + 20,
                                             send_hiding_key=nscurl.send_hiding_key)
        self.assertEqual(curl.call_count, 1)

    def test_a_single_check_follows_the_last_scans_answer(self):
        for answer in (True, False):
            with self.subTest(answer=answer), patch.object(single_scan.cache, "nscurl_enabled", return_value=answer), \
                    patch.object(single_scan.nscurl_transport, "_enabled", not answer), \
                    patch.object(single_scan, "scan_one", return_value={"name": "A"}), \
                    patch.object(single_scan, "report", side_effect=RuntimeError) as report, \
                    patch.object(sys, "argv", ["x", "--name", "A", "--server-json", "{}", "--domain", self.url,
                                               "--api-key", "key"]):
                single_scan.main()
                self.assertEqual((report.call_count, single_scan.nscurl_transport.is_enabled()), (1, answer))

    def test_a_body_left_by_a_killed_run_is_removed(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            old = time.time() - 2 * nscurl._LEFTOVER_SECONDS
            for name, age in (("ai-discovery-nscurl-killed", old), ("ai-discovery-nscurl-sending", None), ("other", old)):
                Path(folder, name).write_text("{}")
                if age:
                    os.utime(Path(folder, name), (age, age))
            self.assertTrue(_curl_post_json(self.url, "key", {"a": 1}, 10)[0])
            self.assertEqual(sorted(os.listdir(folder)), ["ai-discovery-nscurl-sending", "other"])

    def test_after_one_failure_the_rest_of_the_run_uses_curl(self):
        with patch.dict(os.environ, {"STAND_IN_MODE": "-1004"}):
            for _ in range(3):
                self.assertEqual(self.report(), (True, False))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 3))

    def test_a_message_sent_during_an_upload_also_goes_out_with_nscurl(self):
        self.server.delay = 0.5  # the server answers one request at a time, so these overlap
        with ThreadPoolExecutor(4) as pool:
            sent = list(pool.map(lambda _: self.report(), range(4)))
        self.assertEqual((sent, self.nscurl_runs(), len(self.server.seen)), ([(True, False)] * 4, 4, 4))
        self.assertIsNone(nscurl.failure_reason)

    def test_a_request_that_worked_does_not_undo_a_failure_during_it(self):
        def send(method, url, *args):
            if url == "worked":
                failing.start()
                failing.join()
                return nscurl.subprocess.CompletedProcess([], 0, "{}\n200", "")
            raise nscurl._NotAccepted("HTTP 502")

        with patch.object(nscurl, "_send", side_effect=send):
            failing = threading.Thread(target=nscurl.send, args=("POST", "failed", {}, "", 1, 1))
            self.assertEqual(nscurl.send("POST", "worked", {}, "", 1, 1).returncode, 0)
        self.assertEqual((nscurl._failed, nscurl.failure_reason), (True, "HTTP 502"))

    def test_the_last_message_of_a_stopped_run_does_not_wait_on_a_hung_nscurl(self):
        started, release = threading.Event(), threading.Event()

        def hang(*args):
            started.set()
            release.wait(10)
            return nscurl.subprocess.CompletedProcess([], 0, "{}\n200", "")

        nscurl.leave_the_rest_to_curl_if_busy()
        self.assertFalse(nscurl._failed)  # nothing is being sent
        with patch.object(nscurl, "_send", side_effect=hang) as send:
            upload = threading.Thread(target=nscurl.send, args=("PUT", self.url, {}, "", 1, 1))
            upload.start()
            started.wait(5)
            nscurl.leave_the_rest_to_curl_if_busy()
            self.assertEqual(self.report(), (True, False))
            release.set()
            upload.join()
        self.assertEqual((send.call_count, len(self.server.seen)), (1, 1))

    def test_a_failure_while_a_run_is_being_stopped_is_not_lost(self):
        class FailsWhenAsked(set):
            def __len__(self):  # another thread's request fails right here
                nscurl._failed = True
                return 0

        with patch.object(nscurl, "_under_way", FailsWhenAsked()):
            nscurl.leave_the_rest_to_curl_if_busy()
        self.assertTrue(nscurl._failed)

    def test_a_failed_request_is_marked_before_it_stops_being_under_way(self):
        marked = []

        class Watched(set):
            def discard(self, request):
                marked.append(nscurl._failed)
                super().discard(request)

        with patch.object(nscurl, "_under_way", Watched()), patch.dict(os.environ, {"STAND_IN_MODE": "-1004"}):
            self.report()
            self.assertEqual((marked, len(nscurl._under_way)), ([True], 0))

    def test_the_reason_of_the_first_failure_is_kept(self):
        hung = nscurl.subprocess.TimeoutExpired("nscurl", 1)
        for trouble, reason in (("-1004", "not sent (-1004)"), ("lost", "nscurl: no reply (-1005)"),
                                ("headers only", "nscurl: incomplete reply"), (502, "HTTP 502"),
                                (hung, "no answer in time"), (PermissionError("/a/path"), "PermissionError")):
            nscurl._failed, nscurl.failure_reason = False, None
            self.server.replies = [(trouble, b"no")] if isinstance(trouble, int) else []
            stub = patch.object(nscurl, "_send", side_effect=trouble) if isinstance(trouble, Exception) else \
                patch.dict(os.environ, {"STAND_IN_MODE": str(trouble) if isinstance(trouble, str) else ""})
            with self.subTest(reason=reason), stub:
                self.report()
                self.report()
                self.assertEqual(nscurl.failure_reason, reason)

    def test_a_hung_or_broken_nscurl_still_delivers(self):
        for error in (nscurl.subprocess.TimeoutExpired("nscurl", 1), RuntimeError("unexpected")):
            with self.subTest(error=error), patch.object(nscurl, "_send", side_effect=error):
                self.server.seen.clear()
                nscurl._failed = False
                self.assertEqual(self.report(), (True, False))
                self.assertEqual(len(self.server.seen), 1)

    def test_a_refused_report_is_checked_once_with_curl_whose_answer_stands(self):
        pages = [(status, b'{"error": "refused"}') for status in (400, 401, 403, 404, 405, 413, 422)]
        pages += [(status, b"<html>Blocked</html>") for status in (400, 403, 451)] + [(403, b"")]
        for status, page in pages:
            for usable in (True, False):
                with self.subTest(status=status, page=page, usable=usable), \
                        patch.object(nscurl, "usable", return_value=usable), \
                        patch.object(utils_mod, "_backoff", side_effect=AssertionError("waited")):
                    if usable:  # only nscurl is refused
                        nscurl._failed = False
                        self.server.seen.clear()
                        self.server.replies = [(status, page)]
                        self.assertEqual(self.report(), (True, False))
                        self.assertEqual(len(self.server.seen), 2)
                    if status == 451:
                        continue  # curl itself retries this one
                    nscurl._failed, failure = False, {}
                    self.server.seen.clear()
                    self.server.replies = [(status, page)] * (1 + usable)
                    # Too large stays queued; the rest are given up for good.
                    self.assertEqual(self.report(failure=failure), (False, status == 413))
                    self.assertEqual((len(self.server.seen), failure["kind"]), (1 + usable, "rejected"))

    def test_an_upload_step_that_refuses_nscurl_is_done_by_curl(self):
        link = (200, json.dumps({"upload_url": self.url + "/s3", "object_key": "k"}).encode())
        for step, replies in enumerate(([(403, b"no"), link], [link, (400, b"no")], [link, (200, b""), (502, b"no")])):
            with self.subTest(step=step + 1):
                nscurl._failed = False
                self.log.unlink(missing_ok=True)
                self.server.seen.clear()
                self.server.replies = replies
                self.assertEqual(s3.try_s3_upload(self.url, "key", {"device_id": "d", "tools": [{}]}), (True, False))
                self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (step + 1, 4))

    def test_a_late_refusal_still_gives_curl_its_full_time(self):
        """A big body can take most of the limit to send before something refuses it."""
        real, limits = nscurl.subprocess.run, []

        def run(args, **kwargs):
            if args[0] == "curl":
                limits.append(int(args[args.index("--max-time") + 1]))
            return real(args, **kwargs)

        self.server.delay, self.server.replies = 1.2, [(403, b"no")]
        with patch.object(nscurl.subprocess, "run", run):
            self.assertEqual(_curl_put_to_s3(self.url, "{}", 60)[:2], (True, 202))
            nscurl._failed, self.server.replies = False, [(502, b"no")]
            with patch.object(utils_mod, "REQUEST_TIMEOUT_SECONDS", 2):
                self.assertEqual(self.report(), (True, False))
        self.assertEqual((limits, len(self.server.seen)), ([60, 2], 4))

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

    def test_a_refusal_that_lost_its_whole_body_is_asked_for_again_with_curl(self):
        self.server.replies = [(400, b'{"error": "try later"}')]
        with patch.dict(os.environ, {"STAND_IN_MODE": "empty, cut off"}):
            self.assertEqual(self.report(), (True, False))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_a_cut_off_refusal_near_the_deadline_still_ends_the_scan(self):
        """Waiting before the retry would use up the time left, and the backend would never hear of the end."""
        for mode in ("cut off", "chunked, cut off", "empty, cut off"):
            with self.subTest(mode=mode), patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                nscurl._failed = False
                self.server.seen.clear()
                self.server.replies = [(403, b'{"error": "blocked"}')]
                self.assertEqual(send_scan_event(self.url, "key", "d", "r", "completed", manifest=[],
                                                 covered_home_users=[], deadline=time.monotonic() + 5), (True, False))
                self.assertEqual(len(self.server.seen), 2)

    def test_a_server_error_is_retried_with_curl(self):
        self.server.replies = [(500, b"")]
        self.assertEqual(self.report(), (True, False))
        self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 2))

    def test_after_a_refusal_the_rest_of_the_run_uses_curl(self):
        for status in (502, 403, 413):
            with self.subTest(status=status):
                nscurl._failed = False
                self.server.seen.clear()
                self.log.unlink(missing_ok=True)
                self.server.replies = [(status, b"no")]
                for _ in range(2):
                    self.assertEqual(_curl_post_json(self.url, "key", {}, 10)[:2], (True, 202))
                self.assertEqual((self.nscurl_runs(), len(self.server.seen)), (1, 3))

    def test_only_a_scan_start_reply_that_says_so_turns_it_on(self):
        for reply, expected in ((b'{"nscurl_enabled": true}', 1), (b'{"nscurl_enabled": false}', 0),
                                (b'{"nscurl_enabled": "true"}', 0), (b'{"status": "heartbeat_updated"}', 0),
                                (b"[true]", 0), (b"not json", 0)):
            with self.subTest(reply=reply):
                self.log.unlink(missing_ok=True)
                nscurl._failed, nscurl._enabled, start = False, False, {}
                self.server.replies = [(200, reply)]
                self.assertEqual(send_scan_event(self.url, "key", "d", "r", "in_progress", response=start), (True, False))
                self.assertEqual(self.nscurl_runs(), 0)  # nothing has said yes before this reply
                nscurl.follow_switch(start)
                self.assertEqual(self.report(), (True, False))
                self.assertEqual(self.nscurl_runs(), expected)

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

    def test_a_hung_nscurl_does_not_put_the_api_key_in_its_error(self):
        hung = nscurl.subprocess.TimeoutExpired(["nscurl", "-H", "Authorization: Bearer s3cret"], 1)
        with patch.object(nscurl, "_send", side_effect=hung), \
                self.assertRaises(nscurl.subprocess.TimeoutExpired) as raised:
            nscurl.send("GET", self.url, {}, "", 1, 1)
        self.assertNotIn("s3cret", f"{raised.exception} {raised.exception.__context__!r}")

    def test_no_request_body_is_left_on_disk(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(tempfile, "tempdir", folder):
            for mode in ("", "-1004", "lost"):
                nscurl._failed = False
                with patch.dict(os.environ, {"STAND_IN_MODE": mode}):
                    self.report()
            self.assertEqual(os.listdir(folder), [])


@unittest.skipIf(os.name == "nt", "nscurl is macOS only")
class TestAScanFollowsTheSwitch(_DrivesMain, unittest.TestCase):
    """main() against a real localhost backend: what it sends with nscurl is what the scan-start reply allows."""

    def test_a_scan_uses_nscurl_only_after_a_reply_that_allows_it(self):
        for reply, used in ((b'{"nscurl_enabled": true}', True), (b'{"status": "heartbeat_updated"}', False)):
            with self.subTest(reply=reply):
                cache.remember_nscurl_enabled(False)
                backend, asked = _Server(reply), []

                def usable(url):
                    asked.append([body.get("scan_event") for body in backend.bodies()])
                    return False  # curl still sends everything, so the run ends as it does today

                with patch.object(nscurl, "_failed", False), patch.object(nscurl, "_enabled", False), \
                        patch.object(nscurl, "usable", usable):
                    self.seed_queue([{"device_id": "QUEUED", "tools": []}])
                    self.run_main(backend=backend)
                backend.close()
                events = [body.get("scan_event") for body in backend.bodies()]
                self.assertEqual(events[:2], [None, "in_progress"])  # the queue goes out first, with curl
                self.assertIn("completed", events)
                self.assertEqual(asked[:1], [[None, "in_progress"]] if used else [])

    def test_a_scan_reports_once_why_nscurl_failed(self):
        refused = nscurl._NotAccepted("HTTP 502")
        worked = nscurl.subprocess.CompletedProcess([], 0, '{"nscurl_enabled": true}\n1 200', "")
        for answer, reasons in ((refused, ["The scan used curl instead of nscurl: HTTP 502"]), (worked, [])):
            backend, report = _Server(b'{"nscurl_enabled": true}'), Mock()
            with self.subTest(answer=answer), patch.object(nscurl, "failure_reason", None), \
                    patch.object(nscurl, "_failed", False), patch.object(nscurl, "usable", return_value=True), \
                    patch.object(nscurl, "_send", side_effect=[answer] * 9):
                self.run_main(backend=backend, patches=(patch.object(adm, "report_to_sentry", report),))
            backend.close()
            told = [str(call.args[0]) for call in report.call_args_list if "nscurl" in str(call.args[0])]
            self.assertEqual(told, reasons)

    def test_a_scan_told_that_nscurl_is_off_does_not_report_why_it_used_curl(self):
        backend, report = _Server(b'{"nscurl_enabled": false}'), Mock()
        self.addCleanup(backend.close)
        with patch.object(nscurl, "failure_reason", None), patch.object(nscurl, "_failed", False), \
                patch.object(nscurl, "_enabled", False), patch.object(nscurl, "usable", return_value=False), \
                patch.object(nscurl, "_unsuitable", "a system proxy is set"):
            self.run_main(backend=backend, patches=(patch.object(adm, "report_to_sentry", report),))
            self.assertEqual(nscurl.failure_reason, "a system proxy is set")  # before the backend's answer
        self.assertEqual([call for call in report.call_args_list if "nscurl" in str(call.args[0])], [])

    def test_a_crashed_or_stopped_scan_also_says_why_it_used_curl(self):
        def fail(*args):
            raise RuntimeError("made up")

        def stop(*args):
            adm.signal.raise_signal(adm.signal.SIGTERM)

        for how, phase in ((fail, "main"), (stop, "abort")):
            backend, report = _Server(b'{"nscurl_enabled": true}'), Mock()
            with self.subTest(phase=phase), patch.object(nscurl, "failure_reason", None), \
                    patch.object(nscurl, "_failed", False), patch.object(nscurl, "usable", return_value=True), \
                    patch.object(nscurl, "_send", side_effect=nscurl._NotAccepted("HTTP 502")):
                self.run_main(backend=backend, patches=(patch.object(adm, "report_to_sentry", report),
                                                        patch.object(adm, "_drop_superseded", how)))
                contexts = {call.args[1]["phase"]: call.args[1].get("why_curl") for call in report.call_args_list}
                self.assertEqual(contexts.get(phase), "HTTP 502")
            backend.close()

    def test_a_scan_that_fails_during_a_send_reports_it_with_curl(self):
        backend = _Server(b'{"nscurl_enabled": true}')
        self.addCleanup(backend.close)
        worked = nscurl.subprocess.CompletedProcess([], 0, '{"nscurl_enabled": true}\n1 200', "")

        def fail(*args):
            nscurl._under_way.add("upload")
            raise RuntimeError("made up")

        with patch.object(nscurl, "_under_way", set()), patch.object(nscurl, "_failed", False), \
                patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_send", return_value=worked):
            self.run_main(backend=backend, patches=(patch.object(adm, "_drop_superseded", fail),))
        self.assertEqual([body.get("scan_event") for body in backend.bodies()], ["failed"])

    def test_a_scan_lets_the_connector_sweep_use_it(self):
        backend = _Server(b'{"nscurl_enabled": true}')
        self.addCleanup(backend.close)
        with patch.object(adm, "run_sweep", return_value=(0, 0, 0)) as run_sweep:
            self.run_main(backend=backend)
        self.assertIs(run_sweep.call_args.kwargs["send_hiding_key"], nscurl.send_hiding_key)

    def test_the_next_scan_starts_with_the_last_answer(self):
        real_send = nscurl.send

        def scan(reply):
            """Which of the messages sent before the backend's answer were offered to nscurl."""
            backend, asked = _Server(reply), []

            def usable(url):
                asked.append(len(backend.bodies()))
                return False

            def send(*args, **kwargs):
                nscurl._failed = False  # as after a send that worked, so each message is asked about
                return real_send(*args, **kwargs)

            with patch.object(nscurl, "_failed", False), patch.object(nscurl, "_enabled", False), \
                    patch.object(nscurl, "usable", usable), patch.object(nscurl, "send", send):
                self.seed_queue([{"device_id": "QUEUED", "tools": []}])
                self.run_main(backend=backend)
            backend.close()
            return [n for n in (0, 1) if n in asked]  # 0: the queued report, 1: the scan start

        on, off = b'{"nscurl_enabled": true}', b'{"status": "heartbeat_updated"}'
        self.assertEqual(scan(off), [0, 1])  # the first scan on this machine
        self.assertEqual(scan(on), [])
        self.assertEqual(scan(on), [0, 1])
        self.assertEqual(scan(off), [0, 1])  # switched off: this scan learns it from its own start
        self.assertEqual(scan(on), [])

    def test_a_damaged_cache_file_does_not_stop_the_scan(self):
        cache.CACHE_PATH.write_bytes(b'{"nscurl_enabled": "\xff"}')
        backend = _Server(b'{"status": "heartbeat_updated"}')
        self.run_main(backend=backend)
        backend.close()
        self.assertIn("completed", [body.get("scan_event") for body in backend.bodies()])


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
        for name in nscurl.CERT_ENV_NAMES:
            for curl, expected in (("/usr/bin/curl", True), ("/opt/homebrew/bin/curl", False)):
                with self.subTest(name=name, curl=curl), patch.dict(os.environ, {name: "/company-ca.pem"}), \
                        patch.object(nscurl.shutil, "which", return_value=curl):
                    self.assertEqual(self.usable(), expected)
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

    def test_a_mac_kept_on_curl_says_which_check_did_it(self):
        def reason(**kwargs):
            with patch.object(nscurl, "_failed", False), patch.object(nscurl, "failure_reason", None), \
                    patch.object(nscurl, "_unsuitable", None), patch.object(nscurl, "_enabled", True), \
                    patch.object(nscurl.os, "uname", return_value=os.uname_result(
                        ("Darwin", "", kwargs.get("release", "25.0.0"), "", ""))), \
                    patch.object(nscurl, "_send", side_effect=AssertionError("sent")):
                self.assertIsNone(nscurl.send("POST", "https://backend.example", {}, "", 1, 1))
                self.assertTrue(nscurl._failed)
                return nscurl.failure_reason

        self.assertIsNone(reason(release="24.6.0"))
        with patch.object(nscurl, "_system_proxy_configured", return_value=True):
            self.assertEqual(reason(), "a system proxy is set")
        with patch.object(nscurl, "_system_proxy_configured", REAL_PROXY_CHECK), \
                patch.object(nscurl.subprocess, "run", side_effect=nscurl.subprocess.TimeoutExpired("scutil", 2)):
            self.assertEqual(reason(), "the check failed (TimeoutExpired)")
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://user:s3cret@proxy.example"}):
            self.assertEqual(reason(), "curl has its own settings (HTTPS_PROXY)")
            Path(self.home.name, ".curlrc").write_text("proxy-user = user:s3cret")
            self.assertEqual(reason(), "curl has its own settings (HTTPS_PROXY, .curlrc)")
        self.assertEqual(reason(), "curl has its own settings (.curlrc)")
        with patch.object(nscurl, "NSCURL_PATH", "/does/not/exist"):
            self.assertEqual(reason(), "nscurl is missing")

    @unittest.skipUnless(platform.system() == "Darwin" and os.path.exists("/usr/bin/nscurl"), "needs macOS tools")
    def test_install_sh_reads_the_switch_the_scan_saved(self):
        root = Path(__file__).resolve().parents[1]
        os.environ.update(AI_DISCOVERY_QUEUE_FILE=str(Path(self.home.name, "queue.json")), AI_DISCOVERY_SENTRY_DSN="")
        save = ("import sys; from scripts.coding_discovery_tools import cache; "
                "cache.remember_nscurl_enabled(sys.argv[1] == 'on')")
        # Only the saved switch decides: not this Mac's version, proxy, real curlrc (echo ~) or /var/tmp folder (id).
        ask = """eval "$(sed -n '/^nscurl_usable() {$/,/^}$/p' install.sh)"
                 uname() { [ "$1" = -s ] && printf Darwin || printf 25.0.0; }
                 run_for() { :; }; echo() { :; }; id() { printf none; }
                 nscurl_usable && printf yes || printf no"""
        for saved, expected in ((None, "no"), ("on", "yes"), ("off", "no")):
            with self.subTest(saved=saved):
                if saved:
                    nscurl.subprocess.run([sys.executable, "-c", save, saved], cwd=root, check=True)
                answer = nscurl.subprocess.run(["/bin/bash", "-c", ask], cwd=root, capture_output=True, text=True)
                self.assertEqual(answer.stdout, expected, answer.stderr)


REAL_PROXY_CHECK = nscurl._system_proxy_configured


@unittest.skipUnless(platform.system() == "Darwin" and int(platform.release().split(".")[0]) >= 25,
                     "needs the nscurl of macOS 26")
class TestRealNscurl(_ServerCase):
    def test_a_large_body_and_a_refused_connection(self):
        body = json.dumps({"a": "x" * 3_000_000})
        with patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_failed", False), \
                patch.object(nscurl, "_enabled", True):
            result = nscurl.send("POST", self.url, {"Authorization": "Bearer key"}, body, 10, 15, connects=True)
            self.assertEqual((result.returncode, result.stdout), (0, '{"ok": true}\n1 202'))
            self.assertEqual(self.server.seen[0][3], body.encode())
            with tempfile.NamedTemporaryFile("w") as handle:
                handle.write(body)
                handle.flush()
                self.assertEqual(nscurl.send("PUT", self.url, {}, body, 10, 15, body_path=handle.name).returncode, 0)
            self.assertEqual((self.server.seen[1][0], self.server.seen[1][3]), ("PUT", body.encode()))
            self.assertFalse(nscurl._failed)
            self.assertIsNone(nscurl.send("POST", "http://127.0.0.1:1/", {}, "{}", 5, 10))

    def test_the_key_arrives_from_its_file(self):
        with patch.object(nscurl, "usable", return_value=True), patch.object(nscurl, "_failed", False), \
                patch.object(nscurl, "_enabled", True), \
                patch.object(nscurl.subprocess, "run", wraps=nscurl.subprocess.run) as run:
            for method, body in (("GET", None), ("POST", '{"a": 1}')):
                result = nscurl.send_hiding_key(method, self.url, {"Authorization": "Bearer s3cret"}, body, 10, 15)
                self.assertEqual(result.stdout, '{"ok": true}\n202')
        self.assertNotIn("s3cret", str(run.call_args_list))
        self.assertEqual([(command, auth, body) for command, auth, _, body in self.server.seen],
                         [("GET", "Bearer s3cret", b""), ("POST", "Bearer s3cret", b'{"a": 1}')])


if __name__ == "__main__":
    unittest.main()
