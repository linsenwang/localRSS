"""离线验证 WebBridge 的启动、请求与收尾，不操作真实浏览器。"""

import json
import os
import threading
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stderr
from http.client import IncompleteRead
from io import BytesIO, StringIO
from unittest.mock import patch

from localrss.bridge import Bridge, BridgeError, StopRequested, check_bridge


def reply(**body):
    return BytesIO(json.dumps(body).encode())


class BridgeTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(redirect_stderr(StringIO()))
        self.urlopen = stack.enter_context(patch("localrss.bridge.urllib.request.urlopen"))
        self.run_process = stack.enter_context(patch("localrss.bridge.subprocess.run"))
        stack.enter_context(patch.dict(os.environ, LOCAL_RSS_WEBBRIDGE_BIN=""))

    def test_malformed_command_responses_do_not_trigger_navigation(self):
        for raw in (b"[]", b"{}", b'{"ok":"no"}', b'{"ok":true,"data":"bad"}', b"\xff", b"{"):
            with self.subTest(raw=raw):
                self.urlopen.reset_mock()
                self.urlopen.return_value = BytesIO(raw)
                with self.assertRaises(BridgeError):
                    Bridge().ensure_tab("https://example.org/")
                self.urlopen.assert_called_once()
                self.assertTrue(self.urlopen.return_value.closed)

    def test_tab_miss_opens_once_and_same_site_navigation_reuses_session(self):
        url = "https://example.org/articles"
        self.urlopen.side_effect = [
            reply(ok=False), reply(ok=True),
            reply(ok=True, data={"url": url + "/?page=2"}),
            reply(ok=True, data={"url": "https://example.org/other"}), reply(ok=True),
        ]
        bridge = Bridge(session="news")
        for _ in range(3):
            bridge.ensure_tab(url, "RSS")
        calls = [json.loads(call.args[0].data) for call in self.urlopen.call_args_list]
        self.assertTrue(all(c["session"] == "news" for c in calls))
        self.assertEqual([c["args"] for c in calls if c["action"] == "navigate"], [
            {"url": url, "group_title": "RSS", "newTab": True},
            {"url": url, "group_title": "RSS"},
        ])

    def test_bad_status_and_truncated_responses(self):
        self.urlopen.side_effect = [
            BytesIO(b'["other service"]'), IncompleteRead(b""), IncompleteRead(b""),
        ]
        self.assertIsNone(Bridge().daemon_status())
        self.assertIsNone(Bridge().daemon_status())
        self.assertFalse(Bridge().ping())

    def test_invalid_tab_list_is_not_a_usable_page(self):
        self.urlopen.side_effect = [
            reply(ok=True, data={"tabs": ["broken"]}),
            reply(ok=True, data={"tabs": 42}),
        ]
        for _ in range(2):
            with self.assertRaises(BridgeError):
                Bridge().current_page()
        self.assertEqual(self.urlopen.call_count, 2)

    def test_http_errors_release_response_and_keep_daemon_message(self):
        for raw, detail in ((b'{"error":{"message":"no extension"}}', "no extension"),
                            (b'{"error":"offline"}', "offline"), (b"[1]", "HTTP 502")):
            with self.subTest(raw=raw):
                stream = BytesIO(raw)
                self.urlopen.side_effect = urllib.error.HTTPError(
                    "http://example.org", 502, "", {}, stream,
                )
                with self.assertRaisesRegex(BridgeError, detail):
                    Bridge().evaluate("42")
                self.assertTrue(stream.closed)
        stream = BytesIO()
        self.urlopen.side_effect = urllib.error.HTTPError("http://example.org", 404, "", {}, stream)
        self.assertIsNone(Bridge().daemon_status())
        self.assertTrue(stream.closed)

    def test_probes_and_cleanup_use_short_timeout_without_truncating_navigation(self):
        self.urlopen.side_effect = [reply(ok=True) for _ in range(5)]
        bridge = Bridge(timeout=90)
        self.assertTrue(bridge.ping())
        bridge.close_session()
        bridge.call("navigate", {"url": "https://example.org/"})
        self.assertTrue(Bridge(timeout=1).ping())
        timeouts = [call.kwargs["timeout"] for call in self.urlopen.call_args_list]
        self.assertTrue(all(0 < t <= 5 for t in timeouts[:3]), timeouts)
        self.assertEqual(timeouts[3:], [90, 1])

    def test_cleanup_is_the_only_exception_to_stop(self):
        stopping = threading.Event()

        def navigate(*args, **kwargs):
            stopping.set()  # 模拟 navigate 已发出后收到停止信号。
            return reply(ok=True, data={"url": "https://example.org/"})

        bridge = Bridge(stop=stopping.is_set)
        self.urlopen.side_effect = navigate
        self.assertEqual(bridge.call("navigate")["url"], "https://example.org/")
        self.urlopen.side_effect = [
            reply(ok=True, data={"closed": 1}), reply(ok=True, data={"tabs": [{"id": 2}]}),
            reply(ok=True, data={"closed": 1}), reply(ok=True, data={"tabs": []}),
        ]
        self.assertEqual(bridge.close_session(delay_s=0), (2, []))
        with self.assertRaises(StopRequested):
            bridge.call("navigate")
        self.urlopen.side_effect = TimeoutError()
        self.assertEqual(bridge.close_session(), (0, []))
        with self.assertRaises(StopRequested):
            bridge.ping()

    def test_failed_verification_preserves_last_known_tabs(self):
        self.urlopen.side_effect = [
            reply(ok=True, data={"closed": 1}), reply(ok=True, data={"tabs": [{"id": 2}]}),
            reply(ok=True, data={"closed": "unknown"}), reply(ok=False),
        ]
        self.assertEqual(Bridge().close_session(verify_attempts=2, delay_s=0), (1, [{"id": 2}]))

    def test_cleanup_cannot_reenable_other_workers_after_stop(self):
        bridge = Bridge(stop=lambda: True)
        closing, release = threading.Event(), threading.Event()

        def request(req, timeout):
            if json.loads(req.data)["action"] == "close_session":
                closing.set()
                self.assertTrue(release.wait(2))
                return reply(ok=True, data={"closed": 1})
            return reply(ok=True, data={"tabs": []})

        self.urlopen.side_effect = request
        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(bridge.close_session)
            try:
                self.assertTrue(closing.wait(1))
                with self.assertRaises(StopRequested):
                    bridge.call("navigate")
            finally:
                release.set()
            self.assertEqual(task.result(timeout=1), (1, []))

    def test_fetch_timeout_includes_body_and_is_released_on_failure(self):
        url = "https://example.org/a'b\n\\?"
        self.urlopen.return_value = reply(ok=True, data={"value": {"ok": True}})
        self.assertEqual(Bridge().fetch_json(url), {"ok": True})
        script = json.loads(self.urlopen.call_args.args[0].data)["args"]["code"]
        self.assertIn(json.dumps(url), script)
        self.assertLess(script.index("await r.text()"), script.index("finally"))
        self.assertLess(script.index("finally"), script.index("clearTimeout(timer)"))

    def test_stop_during_status_check_does_not_launch_anything(self):
        for status in (None, {"extension_connected": False}):
            with self.subTest(status=status):
                stopping = threading.Event()
                bridge = Bridge(stop=stopping.is_set, browser="Example")

                def check(stopping=stopping, status=status):
                    stopping.set()
                    return status

                with (patch.dict(os.environ, LOCAL_RSS_WEBBRIDGE_BIN="/fake/daemon"),
                      patch.object(bridge, "ping", return_value=False),
                      patch.object(bridge, "daemon_status", side_effect=check),
                      self.assertRaises(StopRequested)):
                    check_bridge(bridge)
                self.run_process.assert_not_called()

    def test_start_requires_explicit_binary_and_failure_releases_startup_lock(self):
        self.urlopen.side_effect = [TimeoutError(), TimeoutError(), reply(ok=True)]
        bridge = Bridge(browser="Example")
        with self.assertRaisesRegex(BridgeError, "连不上"):
            check_bridge(bridge)
        check_bridge(bridge)
        self.run_process.assert_not_called()

    def test_transient_ping_failure_does_not_open_connected_browser(self):
        self.urlopen.side_effect = [TimeoutError(), reply(extension_connected=True), reply(ok=True)]
        check_bridge(Bridge(browser="Example"))
        self.run_process.assert_not_called()

    def test_daemon_and_extension_probe_timeouts_fit_remaining_budget(self):
        elapsed = 0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def request(req, timeout):
            if not self.run_process.called:
                if daemon_offline:
                    raise TimeoutError()
                return reply(extension_connected=False) if isinstance(req, str) else reply(ok=False)
            advance(timeout)
            raise TimeoutError()

        self.urlopen.side_effect = request
        self.run_process.return_value.returncode = 0
        with (patch("localrss.bridge.time") as clock,
              patch.dict(os.environ, LOCAL_RSS_WEBBRIDGE_BIN="/fake/daemon"),
              patch("localrss.bridge.CONNECT_TIMEOUT_S", 2.5)):
            clock.monotonic.side_effect = lambda: elapsed
            clock.sleep.side_effect = advance
            for daemon_offline, budget, message in ((True, 15, "启动后仍连不上"),
                                                    (False, 2.5, "扩展仍未连接")):
                with self.subTest(daemon_offline=daemon_offline):
                    elapsed = 0
                    self.run_process.reset_mock()
                    with self.assertRaisesRegex(BridgeError, message):
                        check_bridge(Bridge(browser="Example"))
                    self.assertEqual(elapsed, budget)
                    self.run_process.assert_called_once()

    def test_concurrent_sessions_share_startup_but_not_stop_flags(self):
        opening, release, connected = threading.Event(), threading.Event(), threading.Event()
        waiting, cancel = threading.Event(), threading.Event()

        def launch(*args, **kwargs):
            opening.set()
            self.assertTrue(release.wait(3))
            connected.set()
            return self.run_process.return_value

        def stop():
            waiting.set()
            return cancel.is_set()

        def request(req, timeout):
            if isinstance(req, str):
                return reply(extension_connected=False)
            return reply(ok=connected.is_set() or req.full_url == "http://other.example/command")

        self.run_process.side_effect = launch
        self.run_process.return_value.returncode = 0
        self.urlopen.side_effect = request
        with ThreadPoolExecutor(4) as pool:
            first = pool.submit(check_bridge, Bridge(session="a", browser="Example"))
            try:
                self.assertTrue(opening.wait(2))
                second = pool.submit(check_bridge, Bridge(session="b", browser="Example", stop=stop))
                third = pool.submit(check_bridge, Bridge(session="c", browser="Example"))
                self.assertTrue(waiting.wait(2))
                cancel.set()
                with self.assertRaises(StopRequested):
                    second.result(timeout=2)
                other = Bridge(url="http://other.example/command")
                pool.submit(check_bridge, other).result(timeout=1)
            finally:
                release.set()
            first.result(timeout=2)
            third.result(timeout=2)
        self.run_process.assert_called_once()
