"""通知发布端的错误响应、重定向与本地投递状态。"""

import json
import os
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from localrss import websub


class PublishTests(unittest.TestCase):
    def setUp(self):
        posts = self.posts = []
        gets = self.gets = []

        class Endpoint(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                data = self.rfile.read(int(self.headers["Content-Length"])).decode()
                posts.append(urllib.parse.parse_qs(data))
                if self.path == "/login":
                    self.send_response(302)
                    self.send_header("Location", "/ok")
                else:
                    self.send_response(int(self.path[1:]))
                self.end_headers()

            def do_GET(self):
                gets.append(self.path)
                self.send_response(200)
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
        self.addCleanup(server.server_close)
        worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"
        self.topic = self.base + "/rss.xml?x=1&y=2"
        env = patch.dict(os.environ, no_proxy="*", NO_PROXY="*")
        env.start()
        self.addCleanup(env.stop)

    def test_publish_success_and_server_error(self):
        for code in (200, 202, 204):
            self.assertEqual(websub.ping(self.base + f"/{code}", self.topic), code)
        with self.assertRaisesRegex(websub.WebSubError, "503"):
            websub.ping(self.base + "/503", self.topic)
        self.assertEqual(self.posts, [{"hub.mode": ["publish"], "hub.url": [self.topic]}] * 4)

    def test_post_redirect_is_not_delivery(self):
        with self.assertRaisesRegex(websub.WebSubError, "302"):
            websub.ping(self.base + "/login", self.topic)
        self.assertEqual(self.gets, [])

    def test_invalid_hub_is_reported_as_websub_error(self):
        for url in ("file:///not-used", "https://[", "bad", "http://localhost:99999"):
            with self.subTest(url=url), self.assertRaises(websub.WebSubError):
                websub.ping(url, self.topic)

    def test_receipts_cache_tracks_leases_clock_changes_and_file_versions(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "hub.json"
            records = {"subscriptions": {"t": [{"lease_end": 120, "digest": "a"},
                                                 {"lease_end": 150, "digest": "b"}]}}
            state.write_text(json.dumps(records))
            with (patch.object(websub.time, "time", return_value=100) as clock,
                  patch.object(websub.json, "loads", wraps=json.loads) as parse):
                report = websub.live_digests(state)
                self.assertEqual(report, {"t": None})
                report.clear()
                self.assertEqual(websub.live_digests(state), {"t": None})
                parse.assert_called_once()
                clock.return_value = 120
                self.assertEqual(websub.live_digests(state), {"t": "b"})
                self.assertEqual(parse.call_count, 2)
                clock.return_value = 151
                self.assertEqual(websub.live_digests(state), {})
                clock.return_value = 140
                self.assertEqual(websub.live_digests(state), {"t": "b"})
                stamp = state.stat().st_mtime_ns
                fresh = state.with_suffix(".new")
                records["subscriptions"]["t"][1]["digest"] = "c"
                fresh.write_text(json.dumps(records))
                os.utime(fresh, ns=(stamp, stamp))
                fresh.replace(state)
                self.assertEqual(websub.live_digests(state), {"t": "c"})
                state.write_text("corrupt")
                self.assertEqual(websub.live_digests(state), {})
                with self.assertRaises(ValueError):
                    websub.live_digests(state, strict=True)
                state.unlink()
                self.assertEqual(websub.live_digests(state, strict=True), {})

    def test_bad_subscription_records_do_not_crash_the_reader(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "hub.json"
            for doc in ([], None, {"subscriptions": []}, {"subscriptions": {"t": [None]}},
                        {"subscriptions": {"t": [{"lease_end": "invalid"}]}},
                        {"subscriptions": {"t": [{"lease_end": 5_000_000_000}, None]}},
                        {"subscriptions": {"t": [{"lease_end": float("inf")}]}},
                        {"subscriptions": {"t": [{"lease_end": True}]}},
                        {"subscriptions": {"t": [{"lease_end": 5_000_000_000, "digest": []}]}},
                        {"subscriptions": {}, "digests": {"t": []}}):
                state.write_text(json.dumps(doc))
                self.assertFalse(websub.live_digests(state))
                with self.assertRaisesRegex(ValueError, "状态暂不可读"):
                    websub.live_digests(state, strict=True)

    def test_expired_callback_does_not_hold_up_current_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "hub.json"
            delivered = {"lease_end": 5_000_000_000, "digest": "published"}
            waiting = {"lease_end": 5_000_000_000}
            data = {"subscriptions": {"topic": [delivered, waiting]}, "digests": {}}
            state.write_text(json.dumps(data))
            self.assertEqual(websub.live_digests(state), {"topic": None})
            waiting["lease_end"] = 1
            state.write_text(json.dumps(data))
            self.assertEqual(websub.live_digests(state), {"topic": "published"})
            state.write_text("{}")
            self.assertEqual(websub.live_digests(state, strict=True), {})
