"""播放器并发解析、分段校验及离线回退测试。"""

import io
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from email.message import Message
from http.client import HTTPConnection, IncompleteRead
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from localrss import bili_player as player


BV = "BV1234567890"
OTHER_BV = "BV1234567891"
MIRRORS = ("https://a.bilivideo.com/v", "https://b.bilivideo.com/v")
PLAY = {"format": "mp4", "durl": [{"url": MIRRORS[0], "size": 8}]}


def partial(data=b"ab", first=0, size=8):
    stream = io.BytesIO(data)
    stream.status = 206
    stream.headers = Message()
    stream.headers["Content-Type"] = "video/mp4"
    stream.headers["Content-Length"] = str(len(data))
    stream.headers["Content-Range"] = f"bytes {first}-{first + len(data) - 1}/{size}"
    return stream


class CatalogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "news.xml"
        self.xml = player.build_rss("n", "", items=[player.Item("1", content=(
            f'<p>投稿视频：<a href="https://www.bilibili.com/video/{BV}">例子</a></p>'))])
        self.path.write_text(self.xml)

    def test_one_parse_per_file_version_and_no_shared_mutable_dictionary(self):
        with patch.object(player, "_read_catalog", wraps=player._read_catalog) as parse:
            with ThreadPoolExecutor(6) as pool:
                results = list(pool.map(player.catalog, [self.path] * 12))
            results[0].clear()
            self.assertEqual(results[1][BV].title, "例子")
            self.assertIn(BV, player.catalog(self.path))
            self.assertEqual(parse.call_count, 1)
            # 内容和 mtime 一样长、一样新，原子替换后的文件仍需重新识别。
            stamp = self.path.stat().st_mtime_ns
            new = self.path.with_suffix(".tmp")
            new.write_text(self.xml.replace(BV, OTHER_BV))
            os.utime(new, ns=(stamp, stamp))
            new.replace(self.path)
            self.assertEqual(list(player.catalog(self.path)), [OTHER_BV])
            self.assertEqual(parse.call_count, 2)

    def test_deleted_or_malformed_feed_does_not_serve_stale_entries(self):
        self.assertIn(BV, player.catalog(self.path))
        self.path.write_text("<rss>")
        with self.assertRaises(player.ElementTree.ParseError):
            player.catalog(self.path)
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            player.catalog(self.path)
        self.path.write_text(self.xml.replace(BV, OTHER_BV))
        self.assertEqual(list(player.catalog(self.path)), [OTHER_BV])

    def test_single_bad_date_does_not_block_preview(self):
        video = player.Video(BV, "title", "", "broken")
        xml = player.trial_feed({BV: video}, "http://127.0.0.1:8668")
        self.assertIn(BV, xml)
        self.assertNotIn("<pubDate>", xml)

    def test_startup_validates_files_before_serving(self):
        host = "video.home.ts.net"
        media = ["--https-host", host, "--page-origin", "https://" + host,
                 "--mac-clients", "100.64.0.9", "--key-file"]
        trial = ["--tailnet-ip", "100.64.0.1", "--video", BV]
        malformed = self.path.with_name("bad.xml")
        malformed.write_text("<rss>")
        missing = self.path.with_name("missing")
        with patch.object(player, "ThreadingHTTPServer") as server, patch.object(player, "FEED", malformed):
            for args, reason in ((trial, "订阅"), ([*trial, "--feed", str(missing)], "订阅"),
                                 ([*media, str(missing)], "密钥"), ([*media, str(self.path)], "密钥")):
                with self.subTest(args=args), redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(SystemExit) as raised:
                        player.main(args)
                    self.assertEqual(raised.exception.code, 2)
                    self.assertIn(reason, err.getvalue())
                    self.assertNotIn("Traceback", err.getvalue())
            server.assert_not_called()

    def test_preview_can_use_custom_feed_without_changing_default(self):
        with patch.object(player, "ThreadingHTTPServer") as server, redirect_stdout(io.StringIO()):
            player.main(["--feed", str(self.path)])
            preview = server.call_args.args[1]
            self.assertEqual(preview.feed_path, self.path)
            self.assertIsNone(player.Handler.feed_path)
            player.main(["--feed", str(self.path), "--tailnet-ip", "100.64.0.1",
                         "--video", BV, "--https-host", "video.home.ts.net:443"])
            handler = server.call_args.args[1]
            self.assertEqual(handler.shared_video.bvid, BV)
            self.assertEqual(handler.shared_https_host, "video.home.ts.net")

    def test_canonical_https_origin_and_busy_port(self):
        key = self.path.with_suffix(".key")
        key.write_bytes(b"z" * 32)
        with patch.object(player, "ThreadingHTTPServer") as server, redirect_stdout(io.StringIO()):
            player.main(["--https-host", "node.test.ts.net:08443", "--mac-clients", "100.64.0.9",
                         "--page-origin", "https://player.test.ts.net:443", "--key-file", str(key)])
            handler = server.call_args.args[1]
            self.assertEqual(handler.page_origin, "https://player.test.ts.net")
            self.assertEqual(handler.shared_https_host, "node.test.ts.net:8443")
            server.side_effect = OSError("address in use")
            with redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as raised:
                player.main([])
            self.assertEqual(raised.exception.code, 1)
            self.assertIn("启动失败", err.getvalue())


class StreamTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(player.resolve.cache_clear)
        self.addCleanup(player._prefixes.clear)

    def test_simultaneous_resolutions_share_work_for_one_video_only(self):
        first, release = threading.Event(), threading.Event()

        def api(endpoint, bv, **kwargs):
            if endpoint == "player/playurl":
                return PLAY
            if bv == BV:
                first.set()
                self.assertTrue(release.wait(3))
            return {"cid": 1}

        with patch.object(player, "api", side_effect=api) as request, ThreadPoolExecutor(4) as pool:
            a = pool.submit(player.resolve, BV, 1)
            try:
                self.assertTrue(first.wait(2))
                b = pool.submit(player.resolve, BV, 1)
                # 另一条视频不应被第一个 BV 的网络请求阻塞。
                self.assertEqual(pool.submit(player.resolve, OTHER_BV, 1).result(2).size, 8)
            finally:
                release.set()
            self.assertIs(a.result(), b.result())
            self.assertIsNot(player.resolve(BV, 2), a.result())
            self.assertEqual(request.call_count, 6)

    def test_resolution_error_does_not_poison_cache(self):
        with patch.object(player, "api", side_effect=[TimeoutError(), {"cid": 1}, PLAY]) as request:
            with self.assertRaises(TimeoutError):
                player.resolve(BV, 1)
            self.assertEqual(player.resolve(BV, 1).size, 8)
            self.assertEqual(request.call_count, 3)

    def test_resolution_retries_do_not_skip_the_primary_mirror(self):
        source = player.Mp4Source(MIRRORS, 8)

        def upstream(url, bv, byte_range):
            if url != MIRRORS[0]:
                raise HTTPError(url, 503, "unavailable", Message(), None)
            return partial()

        with patch.object(player, "resolve", side_effect=[TimeoutError(), source]) as resolve, \
             patch.object(player, "upstream", side_effect=upstream) as cdn, \
             patch.object(player.time, "sleep"), self.assertLogs(player.LOG):
            with player.open_stream(BV, "bytes=0-1") as stream:
                self.assertEqual(stream.read(), b"ab")
            self.assertEqual(resolve.call_count, 2)
            cdn.assert_called_once_with(MIRRORS[0], BV, "bytes=0-1")
        with patch.object(player, "resolve", side_effect=TimeoutError()) as resolve, \
             patch.object(player, "upstream") as cdn, patch.object(player.time, "sleep"), \
             self.assertLogs(player.LOG), self.assertRaises(TimeoutError):
            player.open_stream(BV, "bytes=0-1")
        self.assertEqual(resolve.call_count, 2)
        cdn.assert_not_called()
        mirrors = MIRRORS + ("https://c.bilivideo.com/v",)
        with patch.object(player, "resolve", side_effect=[TimeoutError(), player.Mp4Source(mirrors, 8)]), \
             patch.object(player, "upstream", side_effect=TimeoutError()) as cdn, \
             patch.object(player.time, "sleep"), self.assertLogs(player.LOG), self.assertRaises(TimeoutError):
            player.open_stream(BV, "bytes=0-1")
        self.assertEqual(tuple(c.args[0] for c in cdn.call_args_list), mirrors)

    def test_api_read_and_retained_mirrors_are_bounded(self):
        response = io.BytesIO(b'{"code":0,"data":{"cid":1}}' + b" " * 500)
        with patch.object(player, "API_MAX_BYTES", 64), \
             patch.object(player, "upstream", return_value=response), \
             patch.object(response, "read", wraps=response.read) as read, \
             self.assertRaisesRegex(ValueError, "过大"):
            player.api("web-interface/view", BV)
        read.assert_called_once_with(65)
        urls = [f"https://m{i}.bilivideo.com/v" for i in range(500)]
        backups = ["https://invalid.example/v", *urls]
        payload = {"format": "mp4", "durl": [{"url": urls[0], "backup_url": backups}]}
        with patch.object(player, "api", side_effect=[{"cid": 1}, payload]):
            self.assertEqual(player.resolve(BV, 1).mirrors, tuple(urls[:3]))

    def test_bad_metadata_fails_cleanly_or_uses_the_next_quality(self):
        with patch.object(player, "upstream", return_value=io.BytesIO(b"[]")):
            with self.assertRaises(ValueError):
                player.resolve(BV, 1)
        with patch.object(player, "api", return_value={"cid": 1, "rights": None}) as request:
            with self.assertRaises(ValueError):
                player.resolve(BV, 1)
            request.assert_called_once_with("web-interface/view", BV)
        with patch.object(player, "api", side_effect=[
            {"cid": 1}, {"format": "mp4", "durl": [None]}, PLAY
        ]):
            self.assertEqual(player.resolve(BV, 1).mirrors, MIRRORS[:1])

    def test_expired_cdn_url_is_replaced_only_on_next_request_for_that_video(self):
        replacement = {"format": "mp4", "durl": [{"url": MIRRORS[1], "size": 8}]}
        error_body = io.BytesIO(b"expired")
        failure = HTTPError(MIRRORS[0], 403, "expired", Message(), error_body)
        with patch.object(player.time, "time", return_value=301), \
             patch.object(player, "api", side_effect=[{"cid": 1}, PLAY] * 2 + [{"cid": 1}, replacement]), \
             patch.object(player, "upstream", side_effect=[failure, partial()]) as cdn:
            other = player.resolve(OTHER_BV, 1)
            with self.assertLogs(player.LOG), self.assertRaises(HTTPError):
                player.open_stream(BV, "bytes=0-1")
            self.assertEqual(cdn.call_count, 1)
            self.assertTrue(error_body.closed)
            self.assertIs(other, player.resolve(OTHER_BV, 1))
            with player.open_stream(BV, "bytes=0-1") as stream:
                self.assertEqual(stream.read(), b"ab")
            self.assertEqual([call.args[0] for call in cdn.call_args_list], list(MIRRORS))

    def test_late_preload_cannot_restore_an_expired_source(self):
        stale = player.Mp4Source(MIRRORS, 8)
        expired = HTTPError(MIRRORS[0], 403, "expired", Message(), None)
        warm = partial(b"abcdefgh")

        def read_after_expiry(length):
            with self.assertRaises(HTTPError):
                player.open_stream(BV, "bytes=0-1", source=stale)
            return b"abcdefgh"

        with patch.object(player, "resolve", return_value=stale), \
             patch.object(player, "upstream", side_effect=[warm, expired]), \
             patch.object(warm, "read", side_effect=read_after_expiry), self.assertLogs(player.LOG):
            player.preload(BV)
        self.assertIsNone(player.cached_prefix(BV))
        self.assertNotIn(BV, player._warming)

    def test_invalid_mp4_response_falls_back_before_forwarding_any_bytes(self):
        full = partial(b"abcdefgh")
        full.status = 200
        del full.headers["Content-Range"]
        wrong_length = partial()
        wrong_length.headers.replace_header("Content-Length", "1")
        for bad in (full, partial(first=1), partial(size=9), wrong_length):
            source = player.Mp4Source(MIRRORS, 8)
            with self.subTest(headers=bad.headers), patch.object(player.time, "sleep"), \
                 patch.object(player, "upstream", side_effect=[bad, partial()]) as cdn, \
                 self.assertLogs(player.LOG):
                with player.open_stream(BV, "bytes=0-1", source=source) as stream:
                    self.assertEqual(stream.read(), b"ab")
                self.assertTrue(bad.closed)
                self.assertEqual([call.args[0] for call in cdn.call_args_list], list(MIRRORS))
                self.assertEqual(source.mirrors[0], MIRRORS[1])

    def test_chunked_mp4_is_playable_but_not_eligible_for_stitching(self):
        source = player.Mp4Source(MIRRORS, 8)
        with partial() as stream:
            del stream.headers["Content-Length"]
            stream.headers["Transfer-Encoding"] = "chunked"
            for candidate in (player.Mp4Source(MIRRORS, 0), source):
                self.assertTrue(candidate.accepts(stream, "bytes=0-1"))
                self.assertFalse(candidate.accepts(stream, "bytes=2-3"))
            self.assertFalse(player.exact_range(stream, 0, 1, 8))
            stream.headers.replace_header("Content-Type", "application/octet-stream")
            self.assertFalse(source.accepts(stream, "bytes=0-1"))
        chunked = partial()
        del chunked.headers["Content-Length"]
        with patch.object(player, "PREFIX_BYTES", 2), patch.object(player, "resolve", return_value=source), \
             patch.object(player.time, "sleep"), self.assertLogs(player.LOG), \
             patch.object(player, "upstream", side_effect=[chunked, partial()]):
            player.preload(BV)
            self.assertEqual(player.cached_prefix(BV), (source, b"ab"))
            self.assertEqual(source.mirrors[0], MIRRORS[1])

    def start_server(self):
        handler = player.single_video_handler(player.Video(BV, "demo", "", None), "test.invalid")
        server = player.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def request(value=""):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            self.addCleanup(conn.close)
            conn.request("GET", f"/stream/{BV}", headers={"Range": value} if value else {})
            with conn.getresponse() as r:
                return r.status, r.getheader("Content-Range"), r.read()

        return request

    def test_upstream_range_error_without_body_is_returned_to_browser(self):
        request = self.start_server()
        with patch.object(player, "open_stream", side_effect=HTTPError(MIRRORS[0], 416, "", Message(), None)):
            self.assertEqual(request("bytes=99-")[0], 416)

    def test_uncached_chunked_stream_never_relays_more_than_requested(self):
        request = self.start_server()
        for size in (0, 8):
            stream = partial(b"abcdefgh")
            stream.headers.replace_header("Content-Range", "bytes 0-1/8")
            del stream.headers["Content-Length"]
            stream.headers["Transfer-Encoding"] = "chunked"
            with self.subTest(size=size), patch.object(stream, "read", wraps=stream.read) as read, \
                 patch.object(player, "resolve", return_value=player.Mp4Source(MIRRORS, size)), \
                 patch.object(player, "upstream", return_value=stream):
                self.assertEqual(request("bytes=0-1"), (206, "bytes 0-1/8", b"ab"))
                read.assert_called_once_with(2)

    def test_unknown_size_cannot_excuse_a_conflicting_content_length(self):
        bad = partial(b"abcdefgh")
        del bad.headers["Content-Range"]
        source = player.Mp4Source(MIRRORS, 0)
        self.assertFalse(source.accepts(bad, "bytes=0-1"))
        request = self.start_server()
        with patch.object(player, "resolve", return_value=source), \
             patch.object(player, "upstream", side_effect=[bad, partial()]), \
             patch.object(player.time, "sleep"), self.assertLogs(player.LOG):
            self.assertEqual(request("bytes=0-1"), (206, "bytes 0-1/8", b"ab"))
        self.assertTrue(bad.closed)

    def test_prefix_pins_the_same_mp4_across_resolution_windows(self):
        request = self.start_server()
        source = player.Mp4Source(MIRRORS, 8)
        with patch.object(player, "PREFIX_BYTES", 4), \
             patch.object(player, "resolve", return_value=source) as resolve, \
             patch.object(player, "upstream", side_effect=[
                 partial(b"abcd"), partial(b"gh", 6), partial(b"efgh", 4)
             ]) as cdn:
            with patch.object(player.time, "time", return_value=299):
                player.preload(BV)
            with patch.object(player.time, "time", return_value=301):
                self.assertEqual(request("bytes=6-"), (206, "bytes 6-7/8", b"gh"))
                self.assertEqual(request(), (200, None, b"abcdefgh"))
            resolve.assert_called_once_with(BV, 0)
            self.assertEqual([c.args[2] for c in cdn.call_args_list],
                             ["bytes=0-3", "bytes=6-", "bytes=4-7"])

    def test_partial_tail_retries_only_missing_bytes_once(self):
        request = self.start_server()
        source = player.Mp4Source(MIRRORS, 8)
        for recover in (False, True):
            player._prefixes.clear()
            tail, rest = partial(b"efgh", 4), partial(b"gh", 6)
            tail.truncate(2)
            if not recover:
                rest.truncate(1)
            with self.subTest(recover=recover), patch.object(player, "PREFIX_BYTES", 4), \
                 patch.object(player, "resolve", return_value=source), \
                 patch.object(player, "upstream", side_effect=[partial(b"abcd"), tail, rest]) as cdn:
                player.preload(BV)
                if recover:
                    self.assertEqual(request("bytes=2-"), (206, "bytes 2-7/8", b"cdefgh"))
                else:
                    with self.assertLogs(player.LOG), self.assertRaises(IncompleteRead) as error:
                        request("bytes=2-")
                    self.assertEqual(error.exception.partial, b"cdefg")
                    self.assertIsNone(player.cached_prefix(BV))
                self.assertEqual([c.args[2] for c in cdn.call_args_list],
                                 ["bytes=0-3", "bytes=4-7", "bytes=6-7"])

    def test_invalid_ranges_fail_locally_and_full_prefix_can_serve_suffix(self):
        request = self.start_server()
        source = player.Mp4Source(MIRRORS, 8)
        with patch.object(player, "resolve", return_value=source), \
             patch.object(player, "upstream", return_value=partial(b"abcdefgh")):
            player.preload(BV)
        with patch.object(player, "open_stream", side_effect=TimeoutError()) as open_stream:
            for invalid in ("bytes=7-3", "bytes=-0", "bytes=-", "bytes=100-"):
                self.assertEqual(request(invalid)[0], 416, invalid)
            self.assertEqual(request("bytes=-2"), (206, "bytes 6-7/8", b"gh"))
            self.assertEqual(request("bytes=-9"), (206, "bytes 0-7/8", b"abcdefgh"))
            self.assertEqual(request(), (200, None, b"abcdefgh"))
            open_stream.assert_not_called()


@unittest.skipUnless(shutil.which("node"), "用 Node.js 离线模拟浏览器的媒体事件")
class PageTests(unittest.TestCase):
    def test_direct_mac_stall_pause_resume_and_remote_retry(self):
        page = player.player_page(player.Video(BV, "demo", "", None), {}, True, token="signed")
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        # 运行实际页面脚本。以手动事件和虚拟计时器代替浏览器、计时等待与网络。
        check = r"""
        const assert = require('node:assert/strict')
        const script = require('node:fs').readFileSync(0, 'utf8')
        class Element {
          constructor() {
            this.listeners = {}
            this.children = []
            this.classList = {add(){}, remove(){}}
          }
          append(child) { this.children.push(child) }
          createElement() { return new Element() }
          addEventListener(name, fn) { this.listeners[name] = fn }
          emit(name) { this.listeners[name]?.() }
          removeEventListener() {}
          setAttribute(name, value) { this[name] = value }
          hasAttribute(name) { return name === 'src' ? !!this.src : name in this }
          removeAttribute(name) { if (name === 'crossorigin') delete this.crossOrigin }
          querySelector(name) { return elements[name] ||= new Element() }
        }
        const elements = {}
        const document = new Element()
        document.body = {dataset: {macOrigin: 'https://mac.invalid'}}
        const video = document.querySelector('video')
        Object.defineProperty(video, 'src', {
          get() { return this._src },
          set(url) {
            this._src = url
            this.readyState = this.currentTime = 0
            this.playbackRate = 1
            this.error = null
          }
        })
        const notice = document.querySelector('.notice')
        notice.hidden = true
        video.paused = true
        video.currentTime = video.readyState = 0
        video.play = () => { video.paused = false; video.emit('play'); return Promise.resolve() }
        video.pause = () => { video.paused = true; video.emit('pause') }
        const timers = new Set()
        const setTimeout = (fn, ms) => { const t = {fn, ms}; timers.add(t); return t }
        const clearTimeout = timer => timers.delete(timer)
        const expire = (ms = 3000) => {
          for (const t of [...timers]) if (t.ms === ms && timers.delete(t)) t.fn()
        }
        const cdn = 'https://a.bilivideo.com/demo.mp4'
        const relay = '/stream/BV1234567890?v=signed'
        const lite = '/lite/BV1234567890?v=signed'
        const macLite = 'https://mac.invalid' + lite
        const mac = 'https://mac.invalid' + relay
        const requests = []
        const tick = () => new Promise(setImmediate)
        async function launch({status = 403, touch = 0, early = false, url = cdn} = {}) {
          timers.clear()
          requests.length = 0
          delete video._src
          video.paused = true
          video.currentTime = 0
          video.error = null
          class IntersectionObserver {
            constructor(fn) { this.fn = fn }
            observe() { this.fn([{isIntersecting: true}]) }
            disconnect() {}
          }
          require('node:vm').runInNewContext(script, {
            document, window: {IntersectionObserver}, IntersectionObserver, AbortController,
            navigator: {platform: 'MacIntel', maxTouchPoints: touch},
            fetch: async (path, options) => {
              requests.push([path, options])
              if (path.startsWith('/direct/')) return {ok: true, json: async () => ({url})}
              if (path === cdn) return {status}
              return {ok: true}
            }, setTimeout, clearTimeout
          })
          if (!early) {
            await tick() // Mac 的 HEAD 探测先完成。
            expire(350)
            await tick()
          }
          elements['#start'].onclick()
          assert.equal(video.src, early ? relay : status === 206 && url === cdn ? cdn : touch ? relay : mac)
          assert.equal(video.playbackRate, 2)
        }
        setImmediate(async () => {
          await launch({status: 206})
          assert.equal(requests.find(([p]) => p === cdn)[1].headers.Range, 'bytes=0-1')
          assert.ok(requests.some(([p]) => p.startsWith('https://mac.invalid/preload/')))
          assert.ok(!requests.some(([p]) => p.startsWith('/preload/')))
          video.readyState = 4
          video.emit('playing')
          video.currentTime = 38
          video.playbackRate = 2.5
          video.emit('ratechange')
          video.readyState = 2
          video.emit('waiting')
          const timer = [...timers].find(t => t.ms === 3000)
          video.emit('stalled')
          assert.ok(timers.has(timer))
          expire()
          assert.equal(video.src, mac)
          // 第一条备用线路尚未拿到元数据就失败，WebKit 可能仍报告 0 秒。
          video.currentTime = 0
          video.error = {code: 4}
          video.emit('error')
          assert.equal(video.src, relay)
          assert.equal(video.currentTime, 38)
          assert.equal(video.playbackRate, 2.5)
          video.readyState = 2
          video.emit('waiting')
          expire()
          assert.equal(video.src, macLite)
          assert.equal(video.crossOrigin, 'anonymous')
          const connecting = [...timers].find(t => t.ms === 3000)
          video.readyState = 1
          video.emit('loadedmetadata')
          assert.ok(!timers.has(connecting))
          expire()
          assert.equal(video.src, lite)
          assert.equal(video.currentTime, 38)
          assert.equal(video.playbackRate, 2.5)

          await launch({touch: 5, status: 206})
          assert.ok(!requests.some(([p]) => p.startsWith('https://mac.invalid')))
          assert.ok(!requests.some(([p]) => p.includes('/preload/')))
          video.error = {code: 2}
          video.emit('error')
          assert.equal(video.src, relay)
          assert.equal(video.crossOrigin, undefined)
          await launch({touch: 5, status: 206, early: true})
          await tick()
          assert.equal(video.src, relay)
          expire()
          assert.equal(video.src, cdn)
          await launch({touch: 5})
          expire()
          assert.equal(video.src, relay)
          assert.ok(requests.some(([p]) => p.startsWith('/preload/')))
          assert.equal(requests.filter(([p]) => p === cdn).length, 1)
          const invalid = 'https://a.bilivideo.com.invalid/demo'
          await launch({status: 206, url: invalid})
          assert.ok(!requests.some(([p]) => p === invalid))

          await launch()
          video.readyState = 4
          video.emit('playing')
          video.currentTime = 42
          video.playbackRate = 1.5
          video.emit('ratechange')
          video.readyState = 2
          video.emit('waiting')
          video.pause()
          expire()
          assert.equal(video.crossOrigin, 'anonymous')
          video.play()
          video.emit('waiting')
          expire()
          assert.equal(video.src, relay)
          assert.equal(video.crossOrigin, undefined)
          assert.equal(video.currentTime, 42)
          assert.equal(video.playbackRate, 1.5)
          video.error = {code: 2}
          video.emit('error')
          assert.equal(video.src, macLite)
          video.error = {code: 2}
          video.emit('error')
          assert.equal(video.src, lite)
          assert.equal(notice.hidden, true)
          video.error = {code: 4}
          video.emit('error')
          assert.equal(notice.hidden, false)
          elements['#retry'].onclick()
          assert.equal(notice.hidden, true)
          assert.equal(video.src, relay)
          assert.equal(video.currentTime, 42)
          assert.equal(video.playbackRate, 1.5)
          await launch()
          video.emit('playing')
          video.currentTime = 56
          video.pause()
          video.error = {code: 2}
          video.emit('error')
          assert.equal(video.paused, true)
          assert.equal(notice.hidden, false)
          elements['#retry'].onclick()
          assert.equal(video.src, relay)
          assert.equal(video.currentTime, 56)
          assert.equal(video.paused, false)
          await launch()
          video.emit('playing')
          video.error = {code: 2}
          video.pause()
          video.emit('error')
          assert.equal(video.src, relay)
          assert.equal(video.paused, false)
        })
        """
        result = subprocess.run(["node", "-e", check], input=script, text=True,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
