"""端到端验证命令行、订阅服务、Hub 和两个阅读器。仅使用临时文件和回环地址。"""

import gzip
import hashlib
import hmac
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import cli, hub, providers, serve, websub
from localrss.models import Item
from localrss.providers.base import Provider


class Edition(Provider):
    needs_browser = False
    number = 1

    def page_url(self):
        return "https://example.invalid/"

    def setup(self, bridge):
        assert bridge is None

    def fetch(self, bridge, known_ids):
        key = str(self.number)
        if key in known_ids:
            return []
        return [Item(key, f"第 {key} 条", content="<p>离线正文 & ]]></p>" * 100,
                     published=datetime.fromtimestamp(1_700_000_000 + self.number, timezone.utc))]


class Receiver(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        self.server.verified.append((params["hub.mode"][0], params["hub.topic"][0]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(params["hub.challenge"][0].encode())

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        signature = "sha1=" + hmac.new(b"for-unit-test", data, "sha1").hexdigest()
        if not hmac.compare_digest(signature, self.headers.get("X-Hub-Signature", "")):
            self.send_error(403)
            return
        name = self.path.partition("?")[0]
        self.server.attempts[name].append(data)
        self.send_response(503 if name == self.server.failing else 204)
        self.end_headers()


class DeliveryIntegrationTests(unittest.TestCase):
    def start(self, server):
        self.stack.enter_context(server)
        worker = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
        worker.start()
        self.stack.callback(worker.join, 2)
        self.stack.callback(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, LOCAL_RSS_CHANGE_FILE="", LOCAL_RSS_SCHEDULED="0"))
        providers.load_providers()
        stack.enter_context(patch.dict(providers._REGISTRY, edition=Edition))
        stack.enter_context(patch.object(Edition, "number", 1))
        stack.enter_context(patch.object(hub, "PUSH_ATTEMPTS", 1))
        stack.enter_context(patch.object(hub, "_log"))
        stack.enter_context(patch.object(serve.FeedHandler, "log_message"))
        self.bridge = stack.enter_context(patch.object(cli, "check_bridge"))
        self.notify = stack.enter_context(patch.object(cli.notify, "send"))
        self.receiver = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        self.receiver.attempts = {"/first": [], "/second": []}
        self.receiver.verified = []
        self.receiver.failing = None
        self.callbacks = self.start(self.receiver)
        self.feed_server = serve.FeedServer(("127.0.0.1", 0), self.root / "output")
        self.feed_url = self.start(self.feed_server)
        self.hub = hub.Hub(self.root / "state/hub.json")
        self.server = hub.HubServer(("127.0.0.1", 0), hub.make_handler(self.hub))
        self.hub_url = self.start(self.server)
        self.filename = "目录/订阅 #1.xml"
        self.topic = self.feed_url + "/" + urllib.parse.quote(self.filename)
        self.cfg = self.root / "config.yaml"
        self.cfg.write_text(json.dumps({
            "output": {"base_url": self.feed_url, "hub_url": self.hub_url, "history": 1},
            "feeds": [{"id": "daily", "type": "edition", "file": self.filename}],
        }))

    def wait_for_idle(self):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.hub._lock:
                if not self.hub._active and not self.hub._pending:
                    return
            time.sleep(.005)
        self.fail("Hub 未结束投递")

    def refresh(self):
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()) as err:
            self.assertEqual(cli.main(["-c", str(self.cfg)]), 0, err.getvalue())
        self.wait_for_idle()
        return (self.root / "output" / self.filename).read_bytes()

    def subscription(self, name, mode):
        data = urllib.parse.urlencode({
            "hub.mode": mode, "hub.callback": self.callbacks + name + "?x=1",
            "hub.topic": self.topic, "hub.secret": "for-unit-test",
        })
        conn = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            conn.request("POST", "/", data)
            reply = conn.getresponse()
            self.assertEqual((reply.status, reply.read()), (204, b""))
        finally:
            conn.close()
        self.wait_for_idle()
        self.assertEqual(self.receiver.verified[-1], (mode, self.topic))

    def test_subscribe_publish_retry_and_unsubscribe(self):
        one = self.refresh()
        links = ET.fromstring(one).findall("channel/{http://www.w3.org/2005/Atom}link")
        self.assertEqual({n.get("rel"): n.get("href") for n in links},
                         {"self": self.topic, "hub": self.hub_url})
        self.subscription("/first", "subscribe")
        self.subscription("/second", "subscribe")
        self.subscription("/first", "subscribe")  # 同一阅读器提前续期
        attempts = self.receiver.attempts
        self.assertEqual(attempts, {"/first": [one], "/second": [one]})

        # 阅读器缓存首个版本，下一个版本应拿到新正文，再次条件请求只返回 304。
        reader = HTTPConnection(*self.feed_server.server_address, timeout=3)
        self.addCleanup(reader.close)
        headers = {"Accept-Encoding": "gzip"}
        for number, code in [(1, 200), (2, 200), (2, 304)]:
            if number == 2 and Edition.number == 1:
                Edition.number = 2
                self.receiver.failing = "/second"
                two = self.refresh()
            reader.request("GET", urllib.parse.urlsplit(self.topic).path, headers=headers)
            reply = reader.getresponse()
            self.assertEqual(reply.status, code)
            if code == 200:
                self.assertEqual(gzip.decompress(reply.read()), one if number == 1 else two)
            else:
                self.assertEqual(reply.read(), b"")
            headers["If-None-Match"] = reply.getheader("ETag")

        marker = self.root / "state/.pending/daily.websub"
        self.assertTrue(marker.exists())
        self.assertIsNone(websub.live_digests(self.hub.state_path)[self.topic])
        self.receiver.failing = None
        self.assertEqual(self.refresh(), two)
        self.assertEqual(self.refresh(), two)
        self.assertEqual(attempts, {"/first": [one, two], "/second": [one, two, two]})
        self.assertFalse(marker.exists())
        self.assertEqual(websub.live_digests(self.hub.state_path)[self.topic],
                         hashlib.sha256(two).hexdigest())

        self.subscription("/second", "unsubscribe")
        Edition.number = 3
        three = self.refresh()
        self.assertEqual(attempts, {"/first": [one, two, three], "/second": [one, two, two]})
        self.assertEqual([i.id for i in cli.Archive(self.root / "archive", "daily").iter_items()],
                         ["1", "2"])
        self.assertEqual(self.notify.call_count, 3)
        self.bridge.assert_not_called()
