"""B 站播放器。默认本机预览，私网部署时验证 RSS 发布端签发的视频链接。"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import time
from collections import OrderedDict
from concurrent.futures import Future
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler
from ipaddress import IPv4Address
from itertools import chain
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

from .atomic import file_version
from .feed import build_rss
from .http_server import BoundedHTTPServer as ThreadingHTTPServer
from .models import Item
from .bili_video import (
    BV, VIDEO_URL, VIDEO_CARD_RE, player_clients, read_player_key,
    valid_player_host, valid_player_origin, verified_metadata,
)

FEED = Path(__file__).resolve().parents[1] / "output/bilibili-follow.xml"
TEMPLATE = Path(__file__).with_suffix(".html")
PORT = 8668
LOG = logging.getLogger(__name__)
API_MAX_BYTES = 2 * 1024 * 1024
CONTENT_RANGE = re.compile(r"bytes ([0-9]{1,20})-([0-9]{1,20})/([1-9][0-9]{0,19})")


@dataclass(frozen=True)
class Video:
    bvid: str
    title: str
    cover: str
    date: str | None


_catalog_lock = Lock()
_catalog_cache: tuple[tuple[int, ...], dict[str, Video]] | None = None


def catalog(path: Path) -> dict[str, Video]:
    """本机试播的每个 Range 请求都要核对视频。只缓存最近一次成功读取的文件版本。"""
    global _catalog_cache
    with _catalog_lock, path.open("rb") as stream:
        version = file_version(os.fstat(stream.fileno()))
        if _catalog_cache is None or _catalog_cache[0] != version:
            _catalog_cache = version, _read_catalog(stream)
        # Video 不可变，复制外层即可。文件消失或损坏时不退回旧列表。
        return _catalog_cache[1].copy()


def _read_catalog(stream) -> dict[str, Video]:
    videos = {}
    tags = []
    for event, item in ElementTree.iterparse(stream, events=("start", "end")):
        if event == "start":
            tags.append(item.tag)
            continue
        tags.pop()
        if item.tag != "item" or tags != ["rss", "channel"]:
            continue
        for card in VIDEO_CARD_RE.finditer(item.findtext("description") or ""):
            bv = card["bvid"]
            if not re.fullmatch(BV, bv) or bv in videos:
                continue
            cover = html.unescape(card["cover"] or "")
            if not re.match(r"https://i\d+\.hdslb\.com/", cover):
                cover = ""
            videos[bv] = Video(bv, html.unescape(card["title"]), cover, item.findtext("pubDate"))
        item.clear()
    return videos


def trial_item(v: Video, origin: str) -> Item:
    url = f"{origin}/watch/{v.bvid}"
    body = (
        f'<iframe src="{origin}/embed/{v.bvid}" width="640" height="360" '
        'style="display:block;width:100%;height:auto;aspect-ratio:16/9;border:0" '
        'frameborder="0" allowfullscreen="true" allow="fullscreen; picture-in-picture" '
        'title="2× 试播"></iframe>'
    )
    try:
        published = parsedate_to_datetime(v.date) if v.date else None
    except (ValueError, TypeError, OverflowError, IndexError):
        published = None
    return Item(id=f"bili-preview:{v.bvid}", title=v.title, link=url, content=body, published=published)


def trial_feed(videos: dict[str, Video], origin: str) -> str:
    items = [trial_item(v, origin) for v in list(videos.values())[:5]]
    return build_rss("B 站 · 2× 试播", origin + "/", items=items, self_url=origin + "/trial.xml")


def player_page(video: Video, videos: dict[str, Video], embed: bool, token: str = "",
                mac_origin: str = "") -> str:
    links = "".join(
        f'<a href="/watch/{v.bvid}" aria-current="{str(v == video).lower()}">'
        f'<span>{index:02}</span>{html.escape(v.title)}</a>'
        for index, v in enumerate(list(videos.values())[:5], 1)
    ) if not embed and not token else ""
    values = dict(mode="embed" if embed else "watch", bvid=video.bvid, links=links,
                  query="?v=" + token if token else "", mac_origin=html.escape(mac_origin),
                  title=html.escape(video.title), cover=html.escape(video.cover))
    return re.sub(r"@@(\w+)@@", lambda m: values[m[1]], TEMPLATE.read_text(encoding="utf-8"))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def upstream(url: str, bv: str, byte_range: str = ""):
    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15",
               "Referer": VIDEO_URL + bv + "/"}
    if byte_range:
        headers["Range"] = byte_range
    return build_opener(NoRedirect).open(Request(url, headers=headers), timeout=12)


def api(endpoint: str, bv: str, **params) -> dict:
    url = "https://api.bilibili.com/x/" + endpoint + "?" + urlencode(dict(bvid=bv, **params))
    with upstream(url, bv) as response:
        raw = response.read(API_MAX_BYTES + 1)
    if len(raw) > API_MAX_BYTES:
        raise ValueError("视频接口响应过大")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("无效的视频接口响应")
    if data.get("code") != 0 or not isinstance(data.get("data"), dict) or not data["data"]:
        LOG.warning("%s %s 返回业务错误 %s", bv, endpoint, data.get("code"))
        raise ValueError("视频暂不可用")
    return data["data"]


def valid_range(value: str) -> bool:
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", value)
    if not match:
        return False
    left, right = match.groups()
    if not left:
        return bool(right) and int(right) > 0
    return not right or int(left) <= int(right)


def range_bounds(value: str, total: int) -> tuple[int, int]:
    """把已校验的单段请求换算为文件内的闭区间。起点越界时 first > last。"""
    if not value:
        return 0, total - 1
    left, right = value[6:].split("-")
    if not left:
        return max(0, total - int(right)), total - 1
    return int(left), min(int(right), total - 1) if right else total - 1


def exact_range(stream, first: int, last: int, total: int, *, require_length: bool = True) -> bool:
    length = stream.headers.get("Content-Length")
    return (stream.status == 206
            and stream.headers.get("Content-Range") == f"bytes {first}-{last}/{total}"
            and (length == str(last - first + 1) or (length is None and not require_length)))


@dataclass
class Mp4Source:
    mirrors: tuple[str, ...]
    size: int
    expired: bool = False

    def accepts(self, stream, byte_range: str, *, require_length: bool = False) -> bool:
        mime = stream.headers.get_content_type()
        if stream.status == 200:
            # 不能把忽略 Range 的整段视频发给只探测两个字节的 WebKit。
            length = stream.headers.get("Content-Length")
            return (not byte_range and mime == "video/mp4" and "Content-Range" not in stream.headers
                    and (length is None or bool(re.fullmatch(r"[0-9]{1,20}", length)))
                    and (not self.size or length is None or length == str(self.size)))
        if stream.status != 206:
            return False
        # 个别 CDN 会按片段头几个字节判断类型，WebKit 的 0-1 探测甚至会被
        # 标成二进制文件。仅放行已知 MP4 中与请求及接口文件大小完全吻合的片段。
        if mime != "video/mp4":
            if mime not in ("application/octet-stream", "image/x-icon") or not byte_range or not self.size:
                return False
            require_length = True
        total = self.size
        if not total:
            reported = stream.headers.get("Content-Range")
            if not reported:
                # 兼容无长度信息的原始流，向浏览器转发 206 时仍须校验区间。
                return not require_length and "Content-Length" not in stream.headers
            match = CONTENT_RANGE.fullmatch(reported)
            if not match:
                return False
            total = int(match[3])
        first, last = range_bounds(byte_range, total)
        # 普通 MP4 可以分块传输。误标片段、预热和拼接仍须有明确的 Content-Length。
        return first <= last and exact_range(stream, first, last, total, require_length=require_length)


def _fetch_source(bv: str, *, lite: bool = False) -> Mp4Source:
    info = api("web-interface/view", bv)
    rights = info.get("rights", {})
    if not isinstance(rights, dict) or rights.get("pay") or info.get("is_upower_exclusive"):
        raise ValueError("需要在 B 站观看")
    html5 = dict(qn=32, platform="html5")
    for options in ((html5,) if lite else (dict(qn=64), html5)):
        play = api("player/playurl", bv, cid=info["cid"], fnval=1, **options)
        parts = play.get("durl") or []
        if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], dict)
                or not str(play.get("format")).startswith("mp4")):
            continue
        part = parts[0]
        # 只在同一份 MP4 的镜像间切换，不能拼接不同清晰度的字节范围。
        backups = part.get("backup_url")
        mirrors = []
        for url in chain((part.get("url"),), backups if isinstance(backups, list) else ()):
            if (isinstance(url, str) and url not in mirrors
                    and re.fullmatch(r"https://[a-zA-Z0-9.-]+\.bilivideo\.com/[^\s]+", url)):
                mirrors.append(url)
                if len(mirrors) == 3:
                    break
        if mirrors:
            size = str(part.get("size"))
            return Mp4Source(tuple(mirrors), int(size) if re.fullmatch(r"[0-9]{1,20}", size) else 0)
    raise ValueError("没有可用的单段 MP4")


# 临时地址与视频开头只在内存中缓存，不写入订阅。
PREFIX_BYTES = 1024 * 1024
_lock = Lock()
_sources: OrderedDict[tuple[str, int, bool], Future[Mp4Source]] = OrderedDict()
_prefixes: OrderedDict[str, tuple[float, Mp4Source, bytes]] = OrderedDict()
_warming: set[str] = set()


def resolve(bv: str, period: int, *, lite: bool = False) -> Mp4Source:
    """同一五分钟窗口内，预热与播放共享正在进行的解析，网络请求不占锁。"""
    key = bv, period, lite
    with _lock:
        pending = _sources.get(key)
        if pending is not None:
            _sources.move_to_end(key)
        else:
            _sources[key] = request = Future()
            if len(_sources) > 32:
                _sources.popitem(last=False)
    if pending is not None:
        return pending.result()
    try:
        source = _fetch_source(bv, lite=lite)
    except BaseException as exc:
        with _lock:
            if _sources.get(key) is request:
                del _sources[key]
        request.set_exception(exc)
        raise
    request.set_result(source)
    return source


def _clear_sources() -> None:
    with _lock:
        _sources.clear()


resolve.cache_clear = _clear_sources  # 保留原 lru_cache 的清理接口。


def _expire_source(bv: str, period: int, source: Mp4Source, *, lite: bool = False) -> None:
    # 迟到的旧请求不能清掉已重新解析的链接和缓存。
    with _lock:
        source.expired = True
        cached = _sources.get((bv, period, lite))
        if cached and cached.done() and cached.result() is source:
            del _sources[bv, period, lite]
        if bv in _prefixes and _prefixes[bv][1] is source:
            del _prefixes[bv]


def _retry(bv: str, exc: Exception, can_retry: bool, *, host=None, next_mirror=False) -> bool:
    reason = type(exc).__name__
    redirect = False
    if isinstance(exc, HTTPError):
        if exc.fp is not None:
            exc.close()
        reason = f"HTTP {exc.code}"
        redirect = 300 <= exc.code < 400 and next_mirror
        can_retry = can_retry and (redirect or exc.code >= 500 or exc.code == 408
                                   or (exc.code == 404 and host is not None))
    LOG.warning("%s %s %s%s", bv, host or "获取播放地址", reason,
                "，稍后重试" if can_retry else "")
    if can_retry and not redirect:
        time.sleep(0.25)
    return can_retry


def open_stream(bv: str, byte_range: str, *, source: Mp4Source | None = None,
                require_length: bool = False, lite: bool = False):
    """解析最多两次，随后从首选镜像开始取流。只尝试接口已给出的同源文件镜像。"""
    period = int(time.time() // 300)
    if source is None:
        for attempt in range(2):
            try:
                source = resolve(bv, period, lite=lite)
                break
            except (OSError, HTTPException, json.JSONDecodeError) as exc:
                if not _retry(bv, exc, attempt == 0):
                    raise
    if not source or not source.mirrors:
        raise ValueError("没有可用的视频镜像")
    mirrors = source.mirrors[:3]
    attempts = max(2, len(mirrors))
    for attempt in range(attempts):
        url = mirrors[attempt % len(mirrors)]
        host = urlsplit(url).hostname
        try:
            stream = upstream(url, bv, byte_range)
            if source.accepts(stream, byte_range, require_length=require_length):
                if attempt and url != mirrors[0]:
                    # 随解析结果一起过期，后续分段直接用已成功的镜像。
                    source.mirrors = (url,) + tuple(u for u in mirrors if u != url)
                return stream
            stream.close()
            raise HTTPException("无效的视频响应")
        except (OSError, HTTPException) as exc:
            if not _retry(bv, exc, attempt + 1 < attempts, host=host,
                          next_mirror=attempt + 1 < len(mirrors)):
                if host and isinstance(exc, HTTPError) and exc.code in (403, 404, 410):
                    # 本次直接返回错误。下次用户重试时再向接口获取新地址。
                    _expire_source(bv, period, source, lite=lite)
                raise


def cached_prefix(bv: str) -> tuple[Mp4Source, bytes] | None:
    with _lock:
        now = time.monotonic()
        while _prefixes and next(iter(_prefixes.values()))[0] <= now:
            _prefixes.popitem(last=False)
        hit = _prefixes.get(bv)
        return (hit[1], hit[2]) if hit else None


def preload(bv: str) -> None:
    if cached_prefix(bv):
        return
    with _lock:
        if bv in _prefixes or bv in _warming or len(_warming) >= 2:
            return
        _warming.add(bv)
    try:
        source = resolve(bv, int(time.time() // 300))
        length = min(source.size, PREFIX_BYTES)
        if length <= 0:
            return
        with open_stream(bv, f"bytes=0-{length - 1}", source=source, require_length=True) as stream:
            if not exact_range(stream, 0, length - 1, source.size):
                return
            data = stream.read(length)
        if len(data) == length:
            with _lock:
                # 同时发起的点播可能已发现这份链接过期。
                if source.expired:
                    return
                _prefixes[bv] = (time.monotonic() + 300, source, data)
                if len(_prefixes) > 16:
                    _prefixes.popitem(last=False)
    finally:
        with _lock:
            _warming.discard(bv)


class Handler(BaseHTTPRequestHandler):
    timeout = 60  # 防止客户端连接长期闲置或停止读取后持续占用工作线程。
    feed_path: Path | None = None
    shared_video: Video | None = None
    player_key: bytes | None = None
    shared_host: str | None = None
    shared_https_host: str | None = None
    # 可选的 Mac 取流节点。只有原始页面服务器会把它发给指定设备。
    mac_origin = ""
    mac_clients: tuple[str, ...] = ()
    # 取流节点只处理来自指定页面的签名请求。
    page_origin = ""

    def end_headers(self):
        if self.page_origin and getattr(self, "headers", {}).get("Origin") == self.page_origin:
            self.send_header("Access-Control-Allow-Origin", self.page_origin)
            self.send_header("Vary", "Origin")
        super().end_headers()

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, *args):
        pass

    def send_body(self, mime, body, status=200):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def video_headers(self, status: int, length=None, content_range=None):
        self.send_response(status)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Accept-Ranges", "bytes")
        if length is not None:
            self.send_header("Content-Length", str(length))
        if content_range:
            self.send_header("Content-Range", content_range)
        self.end_headers()

    def relay_stream(self, stream) -> None:
        content_range = stream.headers.get("Content-Range")
        length = stream.headers.get("Content-Length")
        remaining = int(length) if length is not None else None
        if stream.status == 206:
            match = CONTENT_RANGE.fullmatch(content_range or "")
            if not match:
                return self.send_error(502)
            # 即使上游分块传输且未给出长度，也只能发送已验证的区间。
            remaining = int(match[2]) - int(match[1]) + 1
        self.video_headers(stream.status, remaining, content_range)
        while remaining is None or remaining > 0:
            chunk = stream.read(65536 if remaining is None else min(remaining, 65536))
            if not chunk:
                if remaining:
                    raise HTTPException("视频响应被截断")
                return
            if remaining is not None:
                chunk = chunk[:remaining]
                remaining -= len(chunk)
            self.wfile.write(chunk)

    def serve_tail(self, bv: str, source: Mp4Source, first: int, last: int) -> None:
        # 已经写出的片段不能重复。只有读到一部分后上游中断，才补一次缺失区间。
        for attempt in range(2):
            begin = first
            with open_stream(bv, f"bytes={first}-{last}", source=source, require_length=True) as tail:
                if not exact_range(tail, first, last, source.size):
                    raise HTTPException("续传范围不符")
                while first <= last:
                    try:
                        chunk = tail.read(min(65536, last - first + 1))
                    except (OSError, HTTPException) as exc:
                        if attempt or first == begin:
                            raise HTTPException("续传读取失败") from exc
                        break
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    first += len(chunk)
            if first > last:
                return
            if first == begin:
                break
        raise HTTPException("续传被截断")

    def serve_prefix(self, bv: str, byte_range: str, source: Mp4Source, data: bytes) -> bool:
        first, last = range_bounds(byte_range, source.size)
        if first > last:
            self.video_headers(416, 0, f"bytes */{source.size}")
            return True
        if first >= len(data):
            return False
        content_range = f"bytes {first}-{last}/{source.size}" if byte_range else None
        self.video_headers(206 if byte_range else 200, last - first + 1, content_range)
        try:
            self.wfile.write(memoryview(data)[first:last + 1])
            if last >= len(data):
                # 已发出响应头后不能追加错误页或另一份视频。
                self.serve_tail(bv, source, len(data), last)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, HTTPException, ValueError) as exc:
            self.close_connection = True
            with _lock:
                if bv in _prefixes and _prefixes[bv][1] is source:
                    del _prefixes[bv]
            LOG.warning("%s 续传中断 %s", bv, type(exc).__name__)
        return True

    def do_GET(self):
        host = self.headers.get("Host")
        local_host = f"127.0.0.1:{self.server.server_port}"
        if not host or host not in (local_host, self.shared_host, self.shared_https_host):
            return self.send_error(403)
        bv = None
        try:
            request = urlsplit(self.path)
            path = request.path
            peer = self.headers.get("X-Forwarded-For", "").split(",")[-1].strip()
            v = self.shared_video
            if self.page_origin:
                if (self.headers.get("Origin") != self.page_origin
                        or peer not in self.mac_clients or host != self.shared_https_host):
                    return self.send_error(403)
                if not path.startswith(("/preload/", "/stream/", "/lite/")):
                    return self.send_error(404)
                videos = {}
            else:
                videos = {v.bvid: v} if v else catalog(self.feed_path or FEED)
            if not videos and not self.page_origin:
                return self.send_body("text/plain", "订阅里暂时没有视频", 404)
            if path == "/trial.xml":
                scheme = "https" if host == self.shared_https_host else "http"
                return self.send_body("application/rss+xml", trial_feed(videos, f"{scheme}://{host}"))
            if path == "/bili.sgmodule" and v and host == self.shared_https_host:
                # 只匹配播放器主机，保留域名用于 TLS 校验。
                name = self.shared_https_host.split(":")[0]
                ip = self.shared_host.split(":")[0]
                return self.send_body("text/plain", (
                    f"#!name=Bili Player ({name.split('.')[0]})\n"
                    f"[Host]\n{name} = {ip}\n\n"
                    f"[Rule]\nDOMAIN,{name},TAILSCALE\nIP-CIDR,{ip}/32,TAILSCALE,no-resolve\n"
                ))
            if path == "/":
                path = "/watch/" + next(iter(videos))
            match = re.fullmatch(rf"/(watch|embed|stream|preload|direct|lite)/({BV})", path)
            if not match:
                return self.send_error(404)
            action, bv = match.groups()
            token = ""
            if self.player_key and request.query:
                token = request.query.removeprefix("v=")
                meta = verified_metadata(self.player_key, bv, token)
                if not meta or not request.query.startswith("v="):
                    return self.send_error(404)
                video = Video(bv, *meta, None)
            elif bv in videos:
                video = videos[bv]
            else:
                return self.send_error(404)
            if action in ("watch", "embed"):
                origin = self.mac_origin if token and peer in self.mac_clients else ""
                return self.send_body("text/html", player_page(video, videos, action == "embed", token, origin))
            if not self.page_origin and self.headers.get("Sec-Fetch-Site") == "cross-site":
                return self.send_error(403)
            if action == "lite" and not token:
                return self.send_error(403)
            if action == "direct":
                # 只给签名播放页返回已校验的公开 MP4 地址，不开放跨域读取。
                if (not token or self.command != "GET" or self.headers.get("X-Player-Direct") != "1"
                        or self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"):
                    return self.send_error(403)
                source = resolve(bv, int(time.time() // 300))
                return self.send_body("application/json", json.dumps({"url": source.mirrors[0]}))
            if action == "preload":
                if self.command != "GET" or (not self.page_origin and self.headers.get("X-Player-Preload") != "1"):
                    return self.send_error(403)
                preload(bv)
                return self.send_body("text/plain", "")
            byte_range = self.headers.get("Range", "")
            if byte_range and not valid_range(byte_range):
                return self.send_error(416)
            if self.command == "HEAD":
                return self.video_headers(200)
            # 低码率文件通过独立 URL 起播，不能与普通流共享开头或续传区间。
            lite = action == "lite"
            hit = None if lite else cached_prefix(bv)
            if hit and self.serve_prefix(bv, byte_range, *hit):
                return
            # 后续分段即使不与预热区间重叠，也要沿用同一份 MP4。
            stream = open_stream(bv, byte_range, source=hit[0] if hit else None, lite=lite)
        except HTTPError as exc:
            if exc.fp is not None:
                exc.close()
            return self.send_error(416 if exc.code == 416 else 502)
        except (OSError, HTTPException, ValueError, LookupError, ElementTree.ParseError) as exc:
            LOG.warning("%s 请求失败 %s", bv or "订阅", type(exc).__name__)
            return self.send_body("text/plain", "视频暂不可用，请打开 B 站原页", 502)

        with stream:
            try:
                self.relay_stream(stream)
            except (BrokenPipeError, ConnectionResetError):
                # 拖动进度或切换条目时，WebKit 会取消原先的请求。
                pass
            except (OSError, HTTPException) as exc:
                self.close_connection = True
                LOG.warning("%s 传输中断 %s", bv, type(exc).__name__)


def single_video_handler(video: Video, host: str, https_host: str | None = None,
                         key: bytes | None = None):
    """保留原试播链接。配置密钥后额外接受 RSS 签名的单条视频。"""
    class SingleVideoHandler(Handler):
        shared_video = video
        player_key = key
        shared_host = host
        shared_https_host = https_host
    return SingleVideoHandler


def media_handler(host: str, origin: str, key: bytes):
    """Mac 的签名取流节点，只接受指定页面的跨域媒体请求。"""
    class MediaHandler(Handler):
        shared_https_host = host
        page_origin = origin
        player_key = key
    return MediaHandler


def _https_address(value: str) -> str:
    """已校验的 HTTPS 主机或源与浏览器的 Origin 和 Host 使用相同的端口写法。"""
    prefix, _, port = value.rpartition(":")
    if not port.isdigit():
        return value
    return prefix if int(port) == 443 else f"{prefix}:{int(port)}"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--feed", type=Path, help="试播用的 RSS 文件，默认 output/bilibili-follow.xml")
    parser.add_argument("--tailnet-ip", type=IPv4Address)
    parser.add_argument("--https-host", help="Tailscale Serve 的 HTTPS 主机名，可带端口")
    parser.add_argument("--video", help="兼容原试播入口的单个 BV 号")
    parser.add_argument("--key-file", type=Path, help="验证 RSS 播放链接的密钥文件")
    parser.add_argument("--page-origin", help="仅为该 HTTPS 播放页提供签名取流，不读取本地订阅")
    parser.add_argument("--mac-origin", default=os.environ.get("BILI_MAC_ORIGIN", ""))
    parser.add_argument("--mac-clients", default=os.environ.get("BILI_MAC_CLIENTS", ""),
                        help="允许使用取流节点的 Tailscale IP，以逗号分隔")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port 超出有效端口范围")
    if args.https_host and not valid_player_host(args.https_host):
        parser.error("请提供 Tailscale Serve 的 ts.net 主机名和有效端口")
    if args.https_host:
        args.https_host = _https_address(args.https_host)
    try:
        clients = player_clients(args.mac_clients) if args.mac_clients else ()
    except ValueError:
        parser.error("--mac-clients 需要以逗号分隔的有效 IP 地址")
    handler = Handler
    if args.page_origin or args.mac_origin:
        if not args.mac_clients or not args.key_file or bool(args.page_origin) == bool(args.mac_origin):
            parser.error("请指定 --mac-clients、--key-file 及唯一的节点角色")
        if not valid_player_origin(args.page_origin or args.mac_origin):
            parser.error("节点地址需为 Tailscale Serve 的 HTTPS 地址")
    if args.key_file and not args.https_host:
        parser.error("私网签名播放需配置 --https-host")
    try:
        key = read_player_key(args.key_file) if args.key_file else None
    except OSError as exc:
        parser.error(f"无法读取播放器密钥（{type(exc).__name__}）")
    except ValueError as exc:
        parser.error(str(exc))
    if args.page_origin:
        handler = media_handler(args.https_host, _https_address(args.page_origin), key)
    elif args.tailnet_ip or args.video or args.https_host:
        if not args.tailnet_ip or not args.video:
            parser.error("私网试播需同时提供 --tailnet-ip 和订阅中存在的 --video")
        try:
            video = catalog(args.feed or FEED).get(args.video)
        except (OSError, ValueError, LookupError, ElementTree.ParseError) as exc:
            parser.error(f"无法读取试播订阅，请检查 --feed（{type(exc).__name__}）")
        if not video:
            parser.error("试播订阅里没有 --video 指定的视频")
        handler = single_video_handler(video, f"{args.tailnet_ip}:{args.port}", args.https_host, key)
        handler.mac_origin = _https_address(args.mac_origin)
    elif args.feed:
        class PreviewHandler(Handler):
            feed_path = args.feed
        handler = PreviewHandler
    if clients and handler is not Handler:
        handler.mac_clients = clients
    try:
        server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    except OSError as exc:
        parser.exit(1, f"播放器启动失败：{exc}\n")
    with server:
        if handler.shared_video and not args.port:
            handler.shared_host = f"{args.tailnet_ip}:{server.server_port}"
        role = "签名取流" if args.page_origin else "播放器"
        print(f"{role} http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")
    main()
