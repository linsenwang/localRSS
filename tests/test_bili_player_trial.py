"""本机试播服务的离线回归测试。"""

import io
import json
import tempfile
import threading
import unittest
from email.message import Message
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError
from xml.etree import ElementTree

from localrss import bili_player as trial
from localrss.bili_video import video_token
from localrss.providers.bilibili import _apply_player, _content_html


class TrialTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "test.xml"
        self.bv = "BV1234567890"
        title = 'A & B <script> "试播"'
        card = _content_html({"archive": {"bvid": self.bv, "title": title,
                                          "cover": "//i0.hdslb.com/cover.png"}})
        item = trial.Item("demo", content=card + card)
        _apply_player(item, "html5player")
        path.write_text(trial.build_rss("test", "", items=[item]))
        self.videos = trial.catalog(path)
        self.assertEqual(list(self.videos), [self.bv])
        self.assertEqual(self.videos[self.bv].title, title)
        self.addCleanup(trial.resolve.cache_clear)
        self.addCleanup(trial._prefixes.clear)

    def test_signed_feed_link_for_new_video_is_bound_to_bv_on_all_routes(self):
        key = b"x" * 32
        bv = "BV1234567891"
        token = video_token(key, bv, '新视频 <test>', "https://invalid.example/cover")
        host = "player.example.ts.net:9443"
        handler = trial.single_video_handler(self.videos[self.bv], "100.64.0.1:8670", host, key)
        server = trial.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(path, method="GET", headers=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            self.addCleanup(conn.close)
            conn.request(method, path, headers={"Host": host, **(headers or {})})
            with conn.getresponse() as response:
                if path.startswith("/direct/") and response.status == 200:
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    self.assertIsNone(response.getheader("Access-Control-Allow-Origin"))
                    self.assertEqual(response.headers.get_content_type(), "application/json")
                return response.status, response.read().decode()

        link = f"{bv}?v={token}"
        for page in ("watch", "embed"):
            code, body = request(f"/{page}/{link}")
            self.assertEqual(code, 200)
            self.assertIn("新视频 &lt;test&gt;", body)
            self.assertNotIn("invalid.example", body)
            self.assertIn("/stream/" + link, body)
            self.assertIn("/direct/" + link, body)
        self.assertEqual(request("/stream/" + link, "HEAD")[0], 200)
        self.assertEqual(request("/watch/" + self.bv)[0], 200)
        with patch.object(trial, "open_stream") as stream:
            for route in ("embed", "watch", "stream", "preload", "direct", "lite"):
                for bad in (bv, "BVabcdefghij?v=" + token, link + "x", link + "&a=b",
                            bv + "?v=" + video_token(b"y" * 32, bv, "", "")):
                    self.assertEqual(request(f"/{route}/{bad}")[0], 404)
            direct = "/direct/" + link
            headers = {"X-Player-Direct": "1"}
            url = "https://a.bilivideo.com/demo.mp4?temporary=1"
            with patch.object(trial, "resolve", return_value=trial.Mp4Source((url,), 8)) as resolve:
                self.assertEqual(request(direct)[0], 403)
                self.assertEqual(request(direct, "HEAD", headers)[0], 403)
                self.assertEqual(request("/direct/" + self.bv, headers=headers)[0], 403)
                for site in ("cross-site", "same-site"):
                    self.assertEqual(request(direct, headers={**headers, "Sec-Fetch-Site": site})[0], 403)
                resolve.assert_not_called()
                status, body = request(direct, headers={**headers, "Sec-Fetch-Site": "same-origin"})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body), {"url": url})
                self.assertEqual(resolve.call_args.args[0], bv)
            stream.assert_not_called()
        self.assertEqual(request("/lite/" + self.bv)[0], 403)
        normal = {"format": "mp4720", "durl": [{"url": url, "size": 8}]}
        lite = {"format": "mp4", "durl": [{"url": url + "&lite=1", "size": 4}]}
        with patch.object(trial, "api", side_effect=[{"cid": 1}, normal, {"cid": 1}, lite]) as api, \
             patch.object(trial, "upstream", side_effect=[
                 self.partial(b"abcdefgh", 0, 8), self.partial(b"xy", 0, 4), self.partial(b"zw", 2, 4)]):
            trial.preload(bv)
            self.assertEqual(request("/lite/" + link, headers={"Range": "bytes=0-1"}), (206, "xy"))
            self.assertEqual(request("/lite/" + link, headers={"Range": "bytes=2-"}), (206, "zw"))
            self.assertEqual(request("/stream/" + link, headers={"Range": "bytes=0-1"}), (206, "ab"))
            self.assertEqual(api.call_args.kwargs["platform"], "html5")
            self.assertEqual(api.call_args.kwargs["qn"], 32)

    @staticmethod
    def partial(data, first, total):
        stream = io.BytesIO(data)
        stream.status = 206
        stream.headers = Message()
        stream.headers["Content-Type"] = "video/mp4"
        stream.headers["Content-Length"] = str(len(data))
        stream.headers["Content-Range"] = f"bytes {first}-{first + len(data) - 1}/{total}"
        return stream

    def test_mac_route_is_opt_in_and_media_node_does_not_publish_a_feed(self):
        key = b"k" * 32
        link = self.bv + "?v=" + video_token(key, self.bv, "title", "")
        mac = "mac.example.ts.net:8443"
        server = "origin.example.ts.net:9443"
        sender = "100.64.0.24"
        origin = "https://" + server

        def start(handler):
            handler.mac_clients = (sender,)
            httpd = trial.ThreadingHTTPServer(("127.0.0.1", 0), handler)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            self.addCleanup(httpd.server_close)
            self.addCleanup(httpd.shutdown)
            return httpd.server_port

        def get(port, route, host=mac, peer=sender, page=origin, method="GET"):
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            self.addCleanup(conn.close)
            conn.request(method, route, headers={"Host": host, "X-Forwarded-For": peer,
                                                  "Origin": page, "Sec-Fetch-Site": "cross-site"})
            with conn.getresponse() as r:
                return r.status, r.getheader("Access-Control-Allow-Origin"), r.read()

        main = trial.single_video_handler(self.videos[self.bv], "100.64.0.1:8670", server, key)
        main.mac_origin = "https://" + mac
        primary = start(main)
        edge = start(trial.media_handler(mac, origin, key))
        for route in ("embed", "watch"):
            path = f"/{route}/{link}"
            self.assertIn(main.mac_origin.encode(), get(primary, path, server)[2])
            self.assertNotIn(main.mac_origin.encode(), get(primary, path, server, "100.64.0.9")[2])
            self.assertNotIn(main.mac_origin.encode(), get(primary, f"/{route}/{self.bv}", server)[2])
        with patch.object(trial, "catalog") as catalog, patch.object(trial, "preload") as preload:
            self.assertEqual(get(edge, "/stream/" + link, method="HEAD"), (200, origin, b""))
            self.assertEqual(get(edge, "/lite/" + link, method="HEAD"), (200, origin, b""))
            self.assertEqual(get(edge, "/lite/" + link, peer="100.64.0.9")[0], 403)
            self.assertEqual(get(edge, "/preload/" + link), (200, origin, b""))
            self.assertEqual(get(edge, "/preload/" + link, page="https://other.invalid")[:2], (403, None))
            self.assertEqual(get(edge, "/preload/" + link, peer=sender + ", 100.64.0.9")[0], 403)
            self.assertEqual(get(edge, "/preload/" + self.bv)[0], 404)
            for path in ("/", "/trial.xml", "/watch/" + link, "/embed/" + link,
                         "/direct/" + link, "/bili.sgmodule"):
                self.assertEqual(get(edge, path)[0], 404)
            preload.assert_called_once_with(self.bv)
            catalog.assert_not_called()

    def test_preload_only_once_then_stream_exact_ranges(self):
        handler = trial.single_video_handler(self.videos[self.bv], "100.64.0.1:8669")
        server = trial.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(route, headers=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            self.addCleanup(conn.close)
            conn.request("GET", f"/{route}/{self.bv}", headers=headers or {})
            with conn.getresponse() as r:
                return r.status, r.read(), r.getheader("Content-Range")

        warm = {"X-Player-Preload": "1"}
        source = trial.Mp4Source(("https://a.bilivideo.com/v",), 8)
        with patch.object(trial, "PREFIX_BYTES", 4), patch.object(trial, "resolve", return_value=source), \
             patch.object(trial, "upstream", side_effect=[
                 self.partial(b"abcd", 0, 8), self.partial(b"efgh", 4, 8),
                 self.partial(b"fg", 5, 8)]) as cdn:
            self.assertEqual(get("preload")[0], 403)
            self.assertEqual(get("preload", {**warm, "Sec-Fetch-Site": "cross-site"})[0], 403)
            self.assertEqual(get("embed")[0], 200)
            cdn.assert_not_called()
            for _ in range(2):
                self.assertEqual(get("preload", warm), (200, b"", None))
            self.assertEqual(get("stream", {"Range": "bytes=0-1"}), (206, b"ab", "bytes 0-1/8"))
            self.assertEqual(get("stream", {"Range": "bytes=2-"}), (206, b"cdefgh", "bytes 2-7/8"))
            self.assertEqual(get("stream", {"Range": "bytes=5-6"}), (206, b"fg", "bytes 5-6/8"))
            self.assertEqual([c.args[2] for c in cdn.call_args_list], ["bytes=0-3", "bytes=4-7", "bytes=5-6"])
            with patch.object(trial.time, "monotonic", return_value=trial.time.monotonic() + 301):
                self.assertIsNone(trial.cached_prefix(self.bv))

    def test_wrong_or_short_prefix_is_never_cached_and_retry_works(self):
        source = trial.Mp4Source(("https://a.bilivideo.com/v",), 4)
        truncated = self.partial(b"abcd", 0, 4)
        truncated.truncate(2)
        with patch.object(trial, "resolve", return_value=source), patch.object(
            trial, "open_stream", side_effect=[truncated, self.partial(b"abcd", 1, 5),
                                               self.partial(b"abcd", 0, 4)]
        ):
            for _ in range(2):
                trial.preload(self.bv)
                self.assertIsNone(trial.cached_prefix(self.bv))
            trial.preload(self.bv)
            self.assertEqual(trial.cached_prefix(self.bv), (source, b"abcd"))

    def test_separate_feed_and_escaped_page(self):
        rss = trial.trial_feed(self.videos, "http://127.0.0.1:8668")
        entry, = ElementTree.fromstring(rss).findall("channel/item")
        self.assertEqual(entry.findtext("guid"), "bili-preview:" + self.bv)
        self.assertIn("/embed/" + self.bv, entry.findtext("description"))
        self.assertNotIn("独立播放", rss)
        self.assertNotIn("在 B 站观看", rss)
        self.assertNotIn("bilivideo.com", rss)
        page = trial.player_page(self.videos[self.bv], self.videos, False)
        self.assertNotIn("@@", page)
        self.assertIn("A &amp; B &lt;script&gt;", page)
        self.assertNotIn("A & B <script>", page)

    def test_single_video_share_limits_all_routes(self):
        host = "100.64.0.1:8669"
        https_host = "device.example.ts.net:8443"
        handler = trial.single_video_handler(self.videos[self.bv], host, https_host)
        server = trial.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def get(path, authority=host):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            self.addCleanup(conn.close)
            conn.request("GET", path, headers={"Host": authority})
            return conn.getresponse()

        with patch.object(trial, "catalog") as catalog:
            with get("/trial.xml") as response:
                item, = ElementTree.fromstring(response.read()).findall("channel/item")
                self.assertEqual(item.findtext("link"), f"http://{host}/watch/{self.bv}")
                self.assertIn(f"http://{host}/embed/{self.bv}", item.findtext("description"))
            with get("/trial.xml", https_host) as response:
                item, = ElementTree.fromstring(response.read()).findall("channel/item")
                self.assertEqual(item.findtext("link"), f"https://{https_host}/watch/{self.bv}")
                self.assertIn(f"https://{https_host}/embed/{self.bv}", item.findtext("description"))
            with get("/embed/" + self.bv) as response:
                self.assertEqual(response.status, 200)
            with get("/bili.sgmodule", https_host) as response:
                module = response.read().decode()
                self.assertIn("device.example.ts.net = 100.64.0.1", module)
                self.assertIn("DOMAIN,device.example.ts.net,TAILSCALE", module)
                self.assertIn("IP-CIDR,100.64.0.1/32,TAILSCALE,no-resolve", module)
            with get("/bili.sgmodule") as response:
                self.assertEqual(response.status, 404)
            for route in ("embed", "watch", "stream"):
                with get(f"/{route}/BV0000000000") as response:
                    self.assertEqual(response.status, 404)
            with get("/", "other.invalid") as response:
                self.assertEqual(response.status, 403)
            catalog.assert_not_called()
        self.assertIsNone(trial.Handler.shared_host)

    def test_anonymous_mp4_only_and_cache_window(self):
        good = "https://upos-sz.bilivideo.com/demo.mp4"
        bad = "https://other.bilivideo.com.invalid/demo.mp4"
        response = {"format": "mp4720", "durl": [{"url": bad, "backup_url": [good]}]}
        with patch.object(trial, "api", side_effect=[{"cid": 5}, response,
                                                    {"cid": 6, "rights": {"pay": 1}}]) as api:
            self.assertEqual(trial.resolve(self.bv, 1).mirrors, (good,))
            self.assertEqual(trial.resolve(self.bv, 1).mirrors, (good,))
            self.assertEqual(api.call_count, 2)
            with self.assertRaises(ValueError):
                trial.resolve(self.bv, 2)
            self.assertEqual(api.call_count, 3)

    def test_mislabeled_partial_mp4_requires_exact_range_and_size(self):
        source = trial.Mp4Source(("cdn",), 14845873)
        for mime, requested, start, end in [
            ("application/octet-stream", "bytes=0-1", 0, 1),
            ("image/x-icon", "bytes=20000-", 20000, 14845872),
            ("application/octet-stream", "bytes=-10", 14845863, 14845872),
        ]:
            with self.subTest(requested=requested):
                stream = io.BytesIO()
                stream.status = 206
                stream.headers = Message()
                stream.headers["Content-Type"] = mime
                stream.headers["Content-Range"] = f"bytes {start}-{end}/14845873"
                stream.headers["Content-Length"] = str(end - start + 1)
                self.assertTrue(source.accepts(stream, requested))
                self.assertFalse(source.accepts(stream, "bytes=5-7"))
                self.assertFalse(trial.Mp4Source(("cdn",), 14845874).accepts(stream, requested))
                stream.headers.replace_header("Content-Type", "text/html")
                self.assertFalse(source.accepts(stream, requested))
                stream.headers.replace_header("Content-Type", mime)
                stream.headers.replace_header("Content-Length", "1")
                self.assertFalse(source.accepts(stream, requested))

    def test_retry_same_range_on_backup_without_logging_signed_url(self):
        first = "https://a.bilivideo.com/clip?token=private"
        second = "https://b.bilivideo.com/clip?token=private"
        response = {"format": "mp4720", "durl": [{"url": first, "backup_url": [first, second]}]}
        stream = io.BytesIO(b"test")
        stream.status = 206
        stream.headers = Message()
        stream.headers["Content-Type"] = "video/mp4"
        with patch.object(trial, "api", side_effect=[{"cid": 5}, response]), \
             patch.object(trial, "upstream", side_effect=[TimeoutError(), stream]) as upstream, \
             patch.object(trial.time, "sleep"), self.assertLogs(trial.LOG) as logs:
            self.assertIs(trial.open_stream(self.bv, "bytes=8-11"), stream)
        self.assertEqual(upstream.call_args_list, [
            call(first, self.bv, "bytes=8-11"), call(second, self.bv, "bytes=8-11")])
        self.assertNotIn("private", str(logs.output))

    def test_redirects_use_third_known_mirror_and_remember_it(self):
        urls = tuple(f"https://{h}.bilivideo.com/clip" for h in "abc")
        source = trial.Mp4Source(urls, 8)
        redirects = [HTTPError(u, 302, "", {"Location": "https://other.invalid"}, None)
                     for u in urls[:2]]
        with patch.object(trial, "upstream", side_effect=[
            *redirects, self.partial(b"ab", 0, 8), self.partial(b"cd", 2, 8)
        ]) as cdn, self.assertLogs(trial.LOG):
            for first in (0, 2):
                with trial.open_stream(self.bv, f"bytes={first}-{first+1}", source=source) as r:
                    self.assertEqual(r.status, 206)
            self.assertEqual([c.args[0] for c in cdn.call_args_list], [*urls, urls[2]])

    def test_bounded_retries_and_no_retry_for_invalid_range(self):
        source = trial.Mp4Source(("cdn",), 500)
        for code, attempts in [(503, 2), (416, 1), (403, 1)]:
            with self.subTest(code=code), patch.object(trial, "resolve", return_value=source), \
                 patch.object(trial.time, "sleep"), self.assertLogs(trial.LOG), \
                 patch.object(trial, "upstream", side_effect=HTTPError(
                     "cdn", code, "error", Message(), None)) as upstream:
                with self.assertRaises(HTTPError):
                    trial.open_stream(self.bv, "bytes=12-")
                self.assertEqual(upstream.call_count, attempts)

    def test_local_range_requests_reject_unknown_video_and_bad_ranges(self):
        server = trial.ThreadingHTTPServer(("127.0.0.1", 0), trial.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(bv, headers):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            self.addCleanup(conn.close)
            conn.request("GET", "/stream/" + bv, headers=headers)
            return conn.getresponse()

        stream = io.BytesIO(b"abcd")
        stream.status = 206
        stream.headers = Message()
        stream.headers["Content-Type"] = "application/octet-stream"
        stream.headers["Content-Range"] = "bytes 10-13/500"
        stream.headers["Content-Length"] = "4"
        with patch.object(trial, "catalog", return_value=self.videos), \
             patch.object(trial, "resolve", return_value=trial.Mp4Source(("cdn",), 500)), \
             patch.object(trial, "upstream", return_value=stream) as upstream:
            for bv, headers, expected in [
                ("BV0000000000", {}, 404), (self.bv, {"Range": "bytes=1-2,4-5"}, 416),
                (self.bv, {"Host": "other.invalid"}, 403),
                (self.bv, {"Sec-Fetch-Site": "cross-site"}, 403),
            ]:
                with request(bv, headers) as response:
                    self.assertEqual(response.status, expected, headers)
            upstream.assert_not_called()
            with request(self.bv, {"Range": "bytes=10-13"}) as r:
                self.assertEqual(r.status, 206)
                self.assertEqual(r.headers["Content-Type"], "video/mp4")
                self.assertEqual(r.headers["Content-Range"], "bytes 10-13/500")
                self.assertEqual(r.read(), b"abcd")
            upstream.assert_called_once_with("cdn", self.bv, "bytes=10-13")
