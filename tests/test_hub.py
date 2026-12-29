"""仅使用临时状态文件、模拟响应和随机端口的本机回环服务。"""

import hashlib
import hmac
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import call, patch

from localrss import hub


TOPIC = "http://example.invalid/feed.xml"
CALLBACK = "http://example.invalid/receive?k=callback-token"
BODY = b"<rss/>"
DIGEST = hashlib.sha256(BODY).hexdigest()


def response(data=b"", status=200, **headers):
    result = io.BytesIO(data)
    result.status = status
    result.headers = headers
    return result


@contextmanager
def serve(handler, server_type=ThreadingHTTPServer):
    with server_type(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield server.server_address
        finally:
            server.shutdown()
            thread.join(2)


def request(addr, data=b"", path="/", headers=None, method="POST"):
    if not isinstance(data, bytes):
        data = urllib.parse.urlencode(data).encode()
    conn = http.client.HTTPConnection(*addr, timeout=3)
    try:
        conn.request(method, path, body=data, headers=headers or {})
        reply = conn.getresponse()
        return reply.status, reply.read().decode()
    finally:
        conn.close()


class HubTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "hub.json"
        logs = patch.object(hub, "_log")
        self.log = logs.start()
        self.addCleanup(logs.stop)
        self.hub = hub.Hub(self.path)

    def state(self):
        return json.loads(self.path.read_text(encoding="utf-8"))

    def wait_idle(self):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            with self.hub._lock:
                if not self.hub._active and not self.hub._pending:
                    return
            time.sleep(0.005)
        self.fail("后台投递没有结束")

    def test_legacy_state_skips_delivered_and_initial_push_only_for_new_subscriber(self):
        legacy = {"callback": CALLBACK, "secret": "", "lease_end": time.time() + 600}
        self.path.write_text(json.dumps({"subscriptions": {TOPIC: [legacy]},
                                         "digests": {TOPIC: DIGEST}}))
        instance = hub.Hub(self.path)
        other = CALLBACK + "-other"
        with patch.object(instance, "_fetch", return_value=BODY), \
                patch.object(instance, "_push", return_value=True) as push:
            instance.publish(TOPIC)
            push.assert_not_called()
            instance.subscribe(TOPIC, other, "")
            self.assertNotIn(TOPIC, self.state()["digests"])
            instance.publish(TOPIC)
            self.assertEqual([c.args[0]["callback"] for c in push.call_args_list], [other])
            instance.publish(TOPIC, force=True)
            self.assertEqual(push.call_count, 3)
        self.assertEqual(self.state()["digests"], {TOPIC: DIGEST})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        instance.unsubscribe(TOPIC, other)
        instance.unsubscribe(TOPIC, CALLBACK)
        self.assertEqual(self.state(), {"subscriptions": {}, "digests": {}})

    def test_failed_callback_is_retried_individually_across_restart(self):
        other = CALLBACK + "-other"
        self.hub.subscribe(TOPIC, CALLBACK, "")
        self.hub.subscribe(TOPIC, other, "")
        with patch.object(self.hub, "_fetch", return_value=BODY), \
                patch.object(self.hub, "_push", side_effect=[True, False]):
            self.hub.publish(TOPIC)
        self.assertNotIn(TOPIC, self.state()["digests"])
        restarted = hub.Hub(self.path)
        with patch.object(restarted, "_fetch", return_value=BODY), \
                patch.object(restarted, "_push", return_value=True) as push:
            restarted.publish(TOPIC)
            restarted.publish(TOPIC)
            push.assert_called_once()
            self.assertEqual(push.call_args.args[0]["callback"], other)
        self.assertEqual(self.state()["digests"], {TOPIC: DIGEST})

    def test_expired_subscription_never_fetches_and_clears_digest(self):
        self.hub.subscribe(TOPIC, CALLBACK, "")
        with patch.object(self.hub, "_fetch", return_value=BODY) as fetch, \
                patch.object(self.hub, "_push", return_value=True):
            self.hub.publish(TOPIC)
            with patch.object(hub.time, "time", return_value=time.time() + hub.DEFAULT_LEASE + 1):
                self.assertFalse(self.hub.snapshot())
                self.hub.publish(TOPIC)
            self.assertEqual(fetch.call_count, 1)
        self.assertEqual(self.state(), {"subscriptions": {}, "digests": {}})

    def test_corrupt_file_and_failed_write_do_not_erase_subscriptions(self):
        for bad in ("{", "[]", '{"items":[]}', '{"subscriptions":[]}',
                    '{"subscriptions":{"url":{}}}', '{"subscriptions":{"url":[{"lease_end":"bad"}]}}'):
            self.path.write_text(bad)
            with self.assertRaisesRegex(ValueError, "订阅状态文件"):
                hub.Hub(self.path)
            self.assertEqual(self.path.read_text(), bad)
        self.path.unlink()
        self.hub.subscribe(TOPIC, CALLBACK, "")
        before = self.hub.snapshot()
        self.hub.live_subscriptions(TOPIC)[0]["secret"] = "mutated"
        self.hub.snapshot()[TOPIC][0]["callback"] = "mutated"
        with patch.object(hub, "atomic_write_text", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.hub.unsubscribe(TOPIC, CALLBACK)
            with self.assertRaises(OSError):
                self.hub.subscribe(TOPIC, CALLBACK, "new")
        self.assertEqual(self.hub.snapshot(), before)
        self.assertEqual(hub.Hub(self.path).snapshot(), before)

    def test_write_failure_keeps_all_callbacks_eligible_and_does_not_stop_sending(self):
        self.hub.subscribe(TOPIC, CALLBACK, "")
        self.hub.subscribe(TOPIC, CALLBACK + "-other", "")
        with patch.object(self.hub, "_fetch", return_value=BODY), \
                patch.object(self.hub, "_push", return_value=True) as push:
            with patch.object(hub, "atomic_write_text", side_effect=OSError("full")):
                self.hub.publish(TOPIC)
            self.assertEqual(push.call_count, 2)
            self.assertEqual(self.state()["digests"], {})
            self.hub.publish(TOPIC)
            self.assertEqual(push.call_count, 4)
        self.assertEqual(self.state()["digests"], {TOPIC: DIGEST})

    def test_renewal_during_push_does_not_confirm_new_subscription(self):
        self.hub.subscribe(TOPIC, CALLBACK, "old")

        def renew(*args, **kwargs):
            self.hub.subscribe(TOPIC, CALLBACK, "new")
            return response()

        with patch.object(self.hub, "_fetch", return_value=BODY), \
                patch.object(hub, "_request", side_effect=renew):
            self.hub.publish(TOPIC)
        self.assertEqual(self.hub.snapshot()[TOPIC][0]["secret"], "new")
        self.assertNotIn(TOPIC, self.state()["digests"])

    def test_identical_renewal_preserves_ack_and_failed_renewal_is_rolled_back(self):
        with patch.object(hub.time, "time", return_value=1_800_000_000):
            self.hub.subscribe(TOPIC, CALLBACK, "same")
        with (patch.object(self.hub, "_fetch", return_value=BODY),
              patch.object(self.hub, "_push", return_value=True) as push,
              patch.object(hub.time, "time", return_value=1_800_000_100)):
            self.hub.publish(TOPIC)
            self.hub.subscribe(TOPIC, CALLBACK, "same")
            self.hub.publish(TOPIC)
            push.assert_called_once()
            self.assertEqual(self.state()["digests"], {TOPIC: DIGEST})
            saved = self.hub.snapshot()
            self.assertEqual(saved[TOPIC][0]["lease_end"], 1_800_000_100 + hub.DEFAULT_LEASE)
            with (patch.object(hub.time, "time", return_value=1_800_000_200),
                  patch.object(hub, "atomic_write_text", side_effect=OSError("full")),
                  self.assertRaises(OSError)):
                self.hub.subscribe(TOPIC, CALLBACK, "same")
            self.assertEqual(self.hub.snapshot(), saved)
            self.hub.subscribe(TOPIC, CALLBACK, "different")
            self.hub.publish(TOPIC)
            self.assertEqual(push.call_count, 2)

    def test_renewal_of_same_callback_during_delivery_is_not_a_second_subscription(self):
        self.hub.subscribe(TOPIC, CALLBACK, "unchanged")
        def renew(*args, **kwargs):
            self.hub.subscribe(TOPIC, CALLBACK, "unchanged")
            return response()
        with (patch.object(self.hub, "_fetch", return_value=BODY),
              patch.object(hub, "_request", side_effect=renew) as push):
            self.hub.publish(TOPIC)
            self.hub.publish(TOPIC)
        push.assert_called_once()
        self.assertEqual(self.state()["digests"], {TOPIC: DIGEST})

    def test_distinct_reader_hosts_can_receive_while_one_is_busy(self):
        entered, release = threading.Event(), threading.Event()
        same, other = threading.Event(), threading.Event()
        def post(url, **kwargs):
            if url == CALLBACK:
                entered.set()
                release.wait(3)
            elif "other.invalid" in url:
                other.set()
            else:
                same.set()
            return response()
        with (patch.object(hub, "_request", side_effect=post),
              ThreadPoolExecutor(max_workers=3) as executor):
            first = executor.submit(self.hub._push, {"callback": CALLBACK}, BODY)
            self.assertTrue(entered.wait(2))
            second = executor.submit(self.hub._push, {"callback": "http://example.invalid:80/next"}, BODY)
            third = executor.submit(self.hub._push, {"callback": "http://other.invalid/recv"}, BODY)
            try:
                self.assertTrue(other.wait(1))
                self.assertFalse(same.wait(.03))
            finally:
                release.set()
            self.assertTrue(all(f.result() for f in (first, second, third)))
            self.assertTrue(same.is_set())

    def test_unsubscribe_while_waiting_for_retry_cancels_remaining_attempts(self):
        self.hub.subscribe(TOPIC, CALLBACK, "")
        with patch.object(self.hub, "_fetch", return_value=BODY), \
                patch.object(hub, "_request", side_effect=TimeoutError) as send, \
                patch.object(hub.time, "sleep", side_effect=lambda _: self.hub.unsubscribe(TOPIC, CALLBACK)):
            self.hub.publish(TOPIC)
        send.assert_called_once()
        self.assertEqual(self.state(), {"subscriptions": {}, "digests": {}})

    def test_overlapping_pings_coalesce_but_fetch_latest_content(self):
        self.hub.subscribe(TOPIC, CALLBACK, "")
        started, release = threading.Event(), threading.Event()
        newer = b"<rss>latest</rss>"

        def fetch(_):
            if started.is_set():
                return newer
            started.set()
            release.wait(3)
            return BODY

        with patch.object(self.hub, "_fetch", side_effect=fetch) as get, \
                patch.object(self.hub, "_push", return_value=True) as push:
            self.hub.publish(TOPIC, background=True)
            try:
                self.assertTrue(started.wait(2))
                for _ in range(100):
                    self.hub.publish(TOPIC, background=True)
                self.assertEqual(get.call_count, 1)
            finally:
                release.set()
                self.wait_idle()
            self.assertEqual(get.call_count, 2)
            self.assertEqual([c.args[1] for c in push.call_args_list], [BODY, newer])
        self.assertEqual(self.state()["digests"], {TOPIC: hashlib.sha256(newer).hexdigest()})

    def test_worker_limit_and_unknown_topics(self):
        started, release = threading.Event(), threading.Event()
        topics = [TOPIC + str(i) for i in range(7)]
        workers = set()
        for topic in topics:
            self.hub.subscribe(topic, CALLBACK, "")

        def fetch(_):
            workers.add(threading.current_thread())
            started.set()
            release.wait(3)

        with patch.object(hub, "PUBLISH_WORKERS", 2), \
                patch.object(self.hub, "_fetch", side_effect=fetch) as get:
            self.hub.publish(TOPIC, background=True)
            for topic in topics:
                self.hub.publish(topic, background=True)
            try:
                self.assertTrue(started.wait(2))
                with self.hub._lock:
                    self.assertEqual(len(self.hub._active), 2)
                    self.assertEqual(len(self.hub._pending), 5)
                self.hub.unsubscribe(topics[-1], CALLBACK)
            finally:
                release.set()
                self.wait_idle()
            self.assertCountEqual([c.args[0] for c in get.call_args_list], topics[:-1])
            self.assertEqual(len(workers), 2)

    def test_failed_worker_start_does_not_strand_topic_or_lose_force(self):
        self.hub.subscribe(TOPIC, CALLBACK, "")
        with patch.object(self.hub, "_fetch", return_value=BODY), \
                patch.object(self.hub, "_push", return_value=True) as push:
            self.hub.publish(TOPIC)
            with patch.object(threading.Thread, "start", side_effect=RuntimeError("busy")), \
                    self.assertRaisesRegex(RuntimeError, "busy"):
                self.hub.publish(TOPIC, force=True, background=True)
            self.hub.publish(TOPIC)
            self.assertEqual(push.call_count, 2)

    def test_one_unexpected_delivery_error_cannot_strand_queued_topics(self):
        other = TOPIC + "-next"
        for topic in (TOPIC, other):
            self.hub.subscribe(topic, CALLBACK, "")

        def fetch(topic):
            if topic == TOPIC:
                self.hub.publish(other, background=True)
                raise RuntimeError("private-value")
            return BODY

        with patch.object(hub, "PUBLISH_WORKERS", 1), \
                patch.object(self.hub, "_fetch", side_effect=fetch), \
                patch.object(self.hub, "_push", return_value=True):
            self.hub.publish(TOPIC)
            self.wait_idle()
        self.assertEqual(self.state()["digests"], {other: DIGEST})
        self.assertNotIn("private-value", str(self.log.call_args_list))
        self.assertIn("RuntimeError", str(self.log.call_args_list))

    def test_exception_for_one_receiver_does_not_skip_healthy_receivers(self):
        self.hub.subscribe(TOPIC, CALLBACK, "")
        self.hub.subscribe(TOPIC, CALLBACK + "2", "")
        with patch.object(self.hub, "_fetch", return_value=BODY), \
                patch.object(self.hub, "_push", side_effect=[ValueError("hidden"), True, True]) as push:
            self.hub.publish(TOPIC)
            a, b = self.hub.live_subscriptions(TOPIC)
            self.assertNotIn("digest", a)
            self.assertEqual(b["digest"], DIGEST)
            self.hub.publish(TOPIC)
            self.assertEqual([c.args[0]["callback"] for c in push.call_args_list],
                             [CALLBACK, CALLBACK + "2", CALLBACK])
        self.assertNotIn("hidden", str(self.log.call_args_list))
        self.assertEqual(self.state()["digests"], {TOPIC: DIGEST})

    def test_transient_http_errors_retry_and_close_permanent_errors_stop(self):
        def error(code):
            return urllib.error.HTTPError(CALLBACK, code, "error", {"Retry-After": "8"}, io.BytesIO())

        overloaded, denied = error(429), error(403)
        with patch.object(hub.time, "sleep") as sleep, \
                patch.object(hub, "_request", side_effect=[overloaded, TimeoutError, response(), denied]):
            self.assertTrue(self.hub._push({"callback": CALLBACK}, BODY))
            self.assertFalse(self.hub._push({"callback": CALLBACK}, BODY))
            self.assertEqual(sleep.call_args_list, [call(8), call(6)])
        self.assertTrue(overloaded.closed and denied.closed)

    def test_request_validation_and_errors_do_not_leak_callback_query(self):
        for url in ("http://localhost/", "http://[::1]/", "http://100.64.0.5/"):
            self.assertTrue(hub._is_local_url(url))
        self.assertFalse(hub._is_local_url(TOPIC))
        with patch.object(hub, "_opener") as opener:
            self.assertFalse(self.hub._push({"callback": "file:///tmp/feed"}, BODY))
            opener.assert_not_called()
        error = urllib.error.HTTPError(CALLBACK, 401, f"Failed {CALLBACK}", {}, io.BytesIO())
        with patch.object(hub, "_request", side_effect=[error, OSError(CALLBACK)]):
            for _ in range(2):
                self.assertFalse(hub.verify_callback(CALLBACK, "subscribe", TOPIC, ""))
        self.assertTrue(error.closed)
        self.assertNotIn("callback-token", str(self.log.call_args_list))

    def test_feed_size_limit_and_incomplete_responses(self):
        replies = [
            response(b"123", status=206),
            response(b"", **{"Content-Length": "0"}),
            response(b"1234", **{"Content-Length": "5"}),
            response(b"123456", **{"Content-Length": "6"}),
            response(b"123456"),
            response(b"12345"),
        ]
        with patch.object(hub, "MAX_FEED_BYTES", 5), patch.object(hub, "_request", side_effect=replies):
            for _ in replies[:-1]:
                self.assertIsNone(self.hub._fetch(TOPIC))
            self.assertEqual(self.hub._fetch(TOPIC), b"12345")
        self.assertTrue(all(r.closed for r in replies))

    def test_login_page_is_not_a_successful_feed(self):
        replies = [
            response(b"login", **{"Content-Type": "Text/HTML; charset=UTF-8"}),
            response(b"xhtml", **{"Content-Type": "application/xhtml+xml"}),
            response(b"\xef\xbb\xbf  <!DOCTYPE html><html>redirect</html>"),
            response(b"\n<html lang='en'>login</html>"),
            response(BODY, **{"Content-Type": "application/rss+xml"}),
        ]
        with patch.object(hub, "_request", side_effect=replies):
            for _ in replies[:-1]:
                self.assertIsNone(self.hub._fetch(TOPIC))
            self.assertEqual(self.hub._fetch(TOPIC), BODY)
        self.assertTrue(all(r.closed for r in replies))

    def test_http_limits_and_form_validation(self):
        with serve(hub.make_handler(self.hub), hub.HubServer) as addr, \
                patch.object(hub, "_request") as network:
            self.assertEqual(request(addr, method="GET", path="/missing")[0], 404)
            self.assertEqual(request(addr, {"hub.mode": "publish"})[0], 400)
            for key, value, status in (
                ("Content-Length", "-1", 400),
                ("Content-Length", "invalid", 400),
                ("Content-Length", str(hub.MAX_FORM_BYTES + 1), 413),
                ("Transfer-Encoding", "chunked", 400),
            ):
                self.assertEqual(request(addr, headers={key: value})[0], status)
            self.assertEqual(request(addr, b"field=x&" * 257)[0], 400)
            self.assertEqual(request(addr, b"\xff")[0], 400)
            self.assertEqual(request(addr, b"hub.mode=publish&hub.url=http://a/%ff")[0], 400)
            for url in ("file:///tmp/feed", "http://[", "http://host:bad", "http://a/#frag"):
                form = {"hub.mode": "subscribe", "hub.topic": TOPIC, "hub.callback": url}
                self.assertEqual(request(addr, form)[0], 400)
            with patch.object(self.hub, "publish") as publish:
                data = [("hub.url", TOPIC), ("hub.url", TOPIC), ("hub.url", TOPIC + "2")]
                self.assertEqual(request(addr, data, "/?hub.mode=publish")[0], 204)
                self.assertEqual(publish.call_args_list,
                                 [call(TOPIC, background=True), call(TOPIC + "2", background=True)])
            network.assert_not_called()

    def test_http_does_not_acknowledge_subscription_if_state_cannot_be_saved(self):
        with serve(hub.make_handler(self.hub), hub.HubServer) as addr, \
                patch.object(hub, "verify_callback", return_value=True), \
                patch.object(hub, "atomic_write_text", side_effect=OSError("full")), \
                patch.object(self.hub, "publish") as publish:
            form = {"hub.mode": "subscribe", "hub.topic": TOPIC, "hub.callback": CALLBACK}
            self.assertEqual(request(addr, form)[0], 503)
            self.assertFalse(self.hub.snapshot())
            publish.assert_not_called()

    def test_idle_http_connection_limit_and_recovery(self):
        with patch.object(hub, "MAX_CONNECTIONS", 1), \
                serve(hub.make_handler(self.hub), hub.HubServer) as addr:
            idle = http.client.HTTPConnection(*addr, timeout=3)
            try:
                idle.request("GET", "/")
                idle.getresponse().read()
                self.assertEqual(request(addr, method="GET")[0], 503)
            finally:
                idle.close()
            deadline = time.monotonic() + 2
            while request(addr, method="GET")[0] != 200:
                if time.monotonic() > deadline:
                    self.fail("连接关闭后没有释放名额")
                time.sleep(0.005)

    def test_redirect_to_login_page_does_not_confirm_delivery(self):
        class Redirect(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()

        with serve(Redirect) as addr:
            callback = "http://%s:%s/notify" % addr
            self.assertFalse(self.hub._push({"callback": callback}, BODY))

    def test_loopback_challenge_signed_push_and_unsubscribe(self):
        challenges, pushes = [], []
        arrived = threading.Event()
        feed = BODY

        class Receiver(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                if url.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/feed")
                    self.end_headers()
                    return
                if url.path == "/feed":
                    body = feed
                else:
                    params = urllib.parse.parse_qs(url.query)
                    challenges.append(params)
                    body = params["hub.challenge"][0].encode() if url.path == "/ok" else b"bad"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                pushes.append((self.path, self.headers["X-Hub-Signature"], body))
                self.send_response(204)
                self.end_headers()
                arrived.set()

        with serve(Receiver) as remote, serve(hub.make_handler(self.hub), hub.HubServer) as addr:
            base = "http://%s:%s" % remote
            topic = base + "/redirect?t=feed-token"
            form = {"hub.topic": topic, "hub.mode": "subscribe", "hub.callback": base + "/bad",
                    "hub.secret": "signing-secret", "hub.verify_token": "verify-token"}
            self.assertEqual(request(addr, form)[0], 422)
            self.assertFalse(self.path.exists())
            form["hub.callback"] = base + "/ok?k=callback-token"
            self.assertEqual(request(addr, form)[0], 204)
            self.assertTrue(arrived.wait(2))
            self.wait_idle()
            mac = hmac.new(b"signing-secret", BODY, hashlib.sha1).hexdigest()
            self.assertEqual(pushes, [("/ok?k=callback-token", f"sha1={mac}", BODY)])
            self.assertEqual(self.state()["digests"], {topic: DIGEST})
            self.assertEqual(challenges[-1]["hub.topic"], [topic])
            self.assertEqual(challenges[-1]["hub.verify_token"], ["verify-token"])
            self.assertEqual(challenges[-1]["hub.lease_seconds"], [str(hub.DEFAULT_LEASE)])
            publish = {"hub.mode": "publish", "hub.url": topic}
            self.assertEqual(request(addr, publish)[0], 204)
            self.wait_idle()
            self.assertEqual(len(pushes), 1)
            feed = b"<rss>next</rss>"
            self.assertEqual(request(addr, publish)[0], 204)
            self.wait_idle()
            self.assertEqual([p[2] for p in pushes], [BODY, feed])
            self.assertEqual(self.state()["digests"], {topic: hashlib.sha256(feed).hexdigest()})
            status, page = request(addr, path="/?secret=query-token", method="GET")
            self.assertEqual(status, 200)
            self.assertIn("订阅 1 个", page)
            form["hub.mode"] = "unsubscribe"
            self.assertEqual(request(addr, form)[0], 204)
            self.assertNotIn("hub.lease_seconds", challenges[-1])
            self.assertEqual(self.state(), {"subscriptions": {}, "digests": {}})
        for value in ("feed-token", "callback-token", "signing-secret", "verify-token", "query-token"):
            self.assertNotIn(value, page + str(self.log.call_args_list))


if __name__ == "__main__":
    unittest.main()
