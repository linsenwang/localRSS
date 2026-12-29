"""在临时目录和回环地址上验证阅读器请求，不连接实际服务。"""

import gzip
import io
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

from localrss import serve


class FeedServerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "output"
        self.root.mkdir()
        self.xml = self.root / "one.xml"
        self.data = ("<rss><channel>" + "<item><title>订阅</title></item>" * 200
                     + "</channel></rss>").encode()
        self.xml.write_bytes(self.data)
        logs = patch.object(serve.FeedHandler, "log_message")
        self.logs = logs.start()
        self.addCleanup(logs.stop)
        self.server = serve.FeedServer(("127.0.0.1", 0), self.root)
        self.addCleanup(self.server.server_close)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def request(self, path="/one.xml", method="GET", headers=None):
        conn = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.headers, response.read()
        finally:
            conn.close()

    def test_get_head_and_conditional_requests(self):
        status, headers, body = self.request("/one.xml?refresh=private")
        self.assertNotIn("private", str(self.logs.call_args))
        self.assertEqual((status, body), (200, self.data))
        self.assertEqual(headers.get_content_type(), "application/rss+xml")
        self.assertEqual(headers["Content-Length"], str(len(body)))
        self.assertIsNone(headers["Content-Encoding"])
        self.assertEqual(headers["Vary"], "Accept-Encoding")
        status, head, body = self.request(method="HEAD")
        self.assertEqual((status, body), (200, b""))
        for key in ("ETag", "Last-Modified", "Content-Length", "Content-Type"):
            self.assertEqual(head[key], headers[key])
        etag = headers["ETag"]
        for cond in ({"If-Modified-Since": headers["Last-Modified"]},
                     {"If-None-Match": etag}, {"If-None-Match": "*"},
                     {"If-None-Match": f'"other", W/{etag}'}):
            with self.subTest(cond=cond):
                status, reply, body = self.request(headers=cond)
                self.assertEqual((status, body), (304, b""))
                for key in ("ETag", "Last-Modified", "Vary", "Cache-Control"):
                    self.assertEqual(reply[key], headers[key])
        for value in ("invalid", "Thu, 01 Jan 1970 00:00:01 GMT"):
            self.assertEqual(self.request(headers={"If-Modified-Since": value})[0], 200)

    def test_gzip_only_when_negotiated_and_once_per_version(self):
        plain = self.request()[1]["ETag"]
        for encoding in ("br", "*", "gzip;q=0, br", "gzip; q=invalid", "x-gzip"):
            with self.subTest(encoding=encoding):
                _, headers, body = self.request(headers={"Accept-Encoding": encoding})
                self.assertEqual((headers["ETag"], body), (plain, self.data))
        options = {"Accept-Encoding": "br, GZip; q=0.7"}
        with patch.object(serve.gzip, "compress", wraps=gzip.compress) as compress:
            with ThreadPoolExecutor(max_workers=4) as pool:
                responses = list(pool.map(lambda _: self.request(headers=options), range(8)))
            for status, headers, body in responses:
                self.assertEqual((status, gzip.decompress(body)), (200, self.data))
                self.assertEqual(headers["Content-Encoding"], "gzip")
                self.assertEqual(int(headers["Content-Length"]), len(body))
                self.assertNotEqual(headers["ETag"], plain)
            status, head, body = self.request(method="HEAD", headers=options)
            self.assertEqual((status, body), (200, b""))
            for key in ("ETag", "Content-Encoding", "Content-Length", "Vary"):
                self.assertEqual(head[key], headers[key])
            status, reply, body = self.request(headers={**options, "If-None-Match": head["ETag"]})
            self.assertEqual((status, reply["Vary"], body), (304, "Accept-Encoding", b""))
            compress.assert_called_once()

    def test_reuse_connection_for_head_304_and_get(self):
        conn = HTTPConnection(*self.server.server_address, timeout=3)
        self.addCleanup(conn.close)
        conn.request("HEAD", "/one.xml")
        first = conn.getresponse()
        self.assertEqual((first.status, first.read()), (200, b""))
        sock = conn.sock
        self.assertIsNotNone(sock)
        conn.request("GET", "/one.xml", headers={"If-None-Match": first.getheader("ETag")})
        cached = conn.getresponse()
        self.assertEqual((cached.status, cached.read()), (304, b""))
        conn.request("GET", "/one.xml")
        self.assertEqual(conn.getresponse().read(), self.data)
        self.assertIs(conn.sock, sock)
        conn.request("GET", "/one.xml", body=b"unexpected")
        bad = conn.getresponse()
        self.assertEqual(bad.status, 400)
        self.assertTrue(bad.will_close)
        bad.read()

    def test_cold_gzip_does_not_block_cached_or_independent_feeds(self):
        started = threading.Event()
        release = threading.Event()
        compress = gzip.compress

        def delayed(body, *args, **kwargs):
            if body == b"slow":
                started.set()
                release.wait(4)
            return compress(body, *args, **kwargs)

        def read(data):
            return self.server.compressed(data.decode(), io.BytesIO(data), len(data))

        cached = read(b"warm")
        with patch.object(serve.gzip, "compress", side_effect=delayed) as call, ThreadPoolExecutor(4) as pool:
            slow = pool.submit(read, b"slow")
            try:
                self.assertTrue(started.wait(2))
                same = pool.submit(read, b"slow")
                self.assertEqual(pool.submit(read, b"warm").result(1), cached)
                self.assertEqual(gzip.decompress(pool.submit(read, b"other").result(1)), b"other")
            finally:
                release.set()
            self.assertEqual(slow.result(2), same.result(2))
            self.assertEqual(call.call_count, 2)

    def test_short_read_never_publishes_or_caches_truncated_gzip(self):
        options = {"Accept-Encoding": "gzip"}
        with patch.object(serve, "_open_feed", return_value=(io.BytesIO(self.data[:-1]), self.xml.stat())):
            status, headers, _ = self.request(headers=options)
            self.assertEqual(status, 503)
            self.assertEqual(headers["Retry-After"], "1")
            self.assertIsNone(headers["ETag"])
        status, headers, body = self.request(headers=options)
        self.assertEqual((status, gzip.decompress(body)), (200, self.data))

    def test_same_size_same_mtime_replacement_refreshes_compressed_content(self):
        options = {"Accept-Encoding": "gzip"}
        _, old, _ = self.request(headers=options)
        new = self.data.replace(b"title", b"other")
        incoming = self.root / "temp"
        incoming.write_bytes(new)
        ts = self.xml.stat().st_mtime_ns
        os.utime(incoming, ns=(ts, ts))
        incoming.replace(self.xml)
        status, headers, body = self.request(headers={
            **options, "If-None-Match": old["ETag"], "If-Modified-Since": old["Last-Modified"],
        })
        self.assertEqual((status, gzip.decompress(body)), (200, new))
        self.assertEqual(headers["Last-Modified"], old["Last-Modified"])
        self.assertNotEqual(headers["ETag"], old["ETag"])

    def test_replacement_during_compression_serves_one_complete_version(self):
        options = {"Accept-Encoding": "gzip"}
        new = self.data + b"\n"
        incoming = self.root / "temp"
        incoming.write_bytes(new)
        compress = self.server.compressed

        def replace_then_read(*args):
            incoming.replace(self.xml)
            return compress(*args)

        with patch.object(self.server, "compressed", side_effect=replace_then_read):
            _, old, body = self.request(headers=options)
        self.assertEqual(gzip.decompress(body), self.data)
        _, updated, body = self.request(headers={**options, "If-None-Match": old["ETag"]})
        self.assertEqual(gzip.decompress(body), new)
        self.assertNotEqual(updated["ETag"], old["ETag"])

    def test_index_and_read_only_paths(self):
        name = '测试 & "news".rss'
        (self.root / name).write_bytes(self.data)
        (self.root / "nested").mkdir()
        (self.root / "nested/news.atom").write_bytes(b"<feed/>")
        for filename in ("state.json", "one.xml.tmp", ".private.xml", "../other.xml"):
            (self.root / filename).write_bytes(b"not public")
        (self.root / "link.xml").symlink_to(self.root.parent / "other.xml")
        (self.root / "linked").symlink_to(self.root.parent)
        (self.root / "folder.xml").mkdir()
        os.mkfifo(self.root / "pipe.xml")
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn(quote(name), body.decode())
        self.assertIn("&amp; &quot;news&quot;", body.decode())
        self.assertIn(b"nested/news.atom", body)
        self.assertEqual(body.count(b"<li>"), 3)
        self.assertEqual(self.request("/", "HEAD")[1]["Content-Length"], str(len(body)))
        self.assertEqual(self.request("/" + quote(name))[2], self.data)
        self.assertEqual(self.request("/nested/news.atom")[1].get_content_type(), "application/atom+xml")
        for name in ("state.json", "one.xml.tmp", ".private.xml", "missing.xml", "../other.xml",
                     "%2e%2e%2Fother.xml", "link.xml", "linked/other.xml", "folder.xml", "pipe.xml",
                     "one.xml/", "%00.xml", "%FF.xml", "..%5Cother.xml"):
            with self.subTest(name=name):
                self.assertEqual(self.request("/" + name)[0], 404)
        self.assertEqual(self.request(method="POST")[0], 501)
        self.assertEqual(self.xml.read_bytes(), self.data)

    def test_cache_and_compression_size_are_bounded(self):
        options = {"Accept-Encoding": "gzip"}
        with patch.object(self.server, "compressed") as compress:
            status, _, body = self.request(headers={**options, "If-None-Match": "*"})
            self.assertEqual((status, body), (304, b""))
            compress.assert_not_called()
        with patch.object(serve, "MAX_GZIP_SIZE", len(self.data) - 1):
            self.assertEqual(self.request(headers=options)[2], self.data)
        with (patch.object(serve, "CACHE_BYTES", 1),
              patch.object(serve.gzip, "compress", wraps=gzip.compress) as compress):
            self.request(headers=options)
            self.request(headers=options)
            self.assertEqual(compress.call_count, 2)
        with (patch.object(serve, "CACHE_ENTRIES", 2),
              patch.object(serve.gzip, "compress", wraps=gzip.compress) as compress):
            for n in range(3):
                path = self.root / f"{n}.xml"
                path.write_bytes(self.data)
                self.request("/" + path.name, headers=options)
            self.request("/0.xml", headers=options)
            self.assertEqual(compress.call_count, 4)

    def test_index_lists_only_channel_titles_and_escapes_text(self):
        self.xml.write_text(
            '<rss><channel><title>一 &amp; 二 &lt;script&gt;</title>'
            '<item><title>文章不公开展示</title></item></channel></rss>'
        )
        (self.root / "other.atom").write_text(
            '<feed xmlns="http://www.w3.org/2005/Atom"><title>原子订阅</title></feed>'
        )
        (self.root / "missing.rss").write_bytes(self.data)
        (self.root / "broken.xml").write_bytes(b'\xff\xfe?')
        (self.root / "entity.xml").write_text(
            '<!DOCTYPE rss [<!ENTITY example "不应展开">]>'
            '<rss><channel><title>&example;</title></channel></rss>'
        )
        status, headers, body = self.request("/")
        catalog = body.decode()
        self.assertEqual(status, 200)
        self.assertEqual(int(headers["Content-Length"]), len(body))
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertIn('href="one.xml"', catalog)
        self.assertIn("一 &amp; 二 &lt;script&gt;", catalog)
        self.assertIn("原子订阅", catalog)
        self.assertIn("broken.xml", catalog)
        self.assertNotIn("文章不公开展示", catalog)
        self.assertNotIn(">订阅<", catalog)
        self.assertNotIn("不应展开", catalog)
        self.assertIn("OPML", catalog)
        self.assertIn("复制地址", catalog)
        self.assertEqual(catalog.count("<li>"), 5)
        self.assertEqual(self.request("/", "HEAD")[2], b"")

    def test_index_tolerates_files_disappearing_and_empty_output(self):
        self.xml.unlink()
        with patch.object(self.server, "feeds", return_value=["one.xml"]):
            status, _, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertNotIn(b"one.xml", body)
        self.assertIn("还没有订阅源", body.decode())
        self.root.rmdir()
        self.assertEqual(self.request("/")[0], 200)
        self.assertEqual(self.request()[0], 404)
        self.root.mkdir()
        self.xml.write_bytes(self.data)
        self.assertEqual(self.request()[2], self.data)

    def test_full_server_rejects_excess_connections_then_recovers(self):
        self.server._slots = threading.BoundedSemaphore(1)
        idle = HTTPConnection(*self.server.server_address, timeout=3)
        try:
            idle.request("GET", "/one.xml")
            self.assertEqual(idle.getresponse().read(), self.data)
            status, headers, body = self.request()
            self.assertEqual((status, body), (503, b""))
            self.assertEqual(headers["Retry-After"], "1")
        finally:
            idle.close()
        deadline = time.monotonic() + 2
        while self.request()[0] != 200:
            if time.monotonic() >= deadline:
                self.fail("连接名额未释放")
            time.sleep(.01)

    def test_index_never_reads_an_entire_large_file(self):
        class LimitedFile:
            def read(self, size=-1):
                self.size = size
                return b"<rss><channel><title>Feed Name</title>" + b" " * size

        stream = LimitedFile()
        self.assertEqual(serve._feed_title(stream), "Feed Name")
        self.assertTrue(0 < stream.size <= 8192)

    def test_output_directory_replaced_with_symlink(self):
        private = self.root.parent / "archive"
        private.mkdir()
        (private / "private.xml").write_bytes(b"not public")
        self.root.rename(self.root.parent / "previous")
        self.root.symlink_to(private)
        self.assertNotIn(b"private.xml", self.request("/")[2])
        self.assertEqual(self.request("/private.xml")[0], 404)
