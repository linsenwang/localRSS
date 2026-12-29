"""B 站播放器。默认本机预览，私网部署时验证 RSS 发布端签发的视频链接。"""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import shutil
import time
from collections import OrderedDict
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from functools import lru_cache
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import IPv4Address
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree

from .feed import build_rss
from .models import Item
from .bili_video import BV, VIDEO_URL, VIDEO_CARD_RE, read_player_key, verified_metadata

FEED = Path(__file__).resolve().parents[1] / "output/bilibili-follow.xml"
TEMPLATE = Path(__file__).with_suffix(".html")
PORT = 8668
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Video:
    bvid: str
    title: str
    cover: str
    date: str | None


def catalog(path: Path) -> dict[str, Video]:
    videos = {}
    for item in ElementTree.parse(path).findall("channel/item"):
        for card in VIDEO_CARD_RE.finditer(item.findtext("description") or ""):
            bv = card["bvid"]
            if not re.fullmatch(BV, bv) or bv in videos:
                continue
            cover = html.unescape(card["cover"] or "")
            if not re.match(r"https://i\d+\.hdslb\.com/", cover):
                cover = ""
            videos[bv] = Video(bv, html.unescape(card["title"]), cover, item.findtext("pubDate"))
    return videos


def trial_item(v: Video, origin: str) -> Item:
    url = f"{origin}/watch/{v.bvid}"
    body = (
        f'<iframe src="{origin}/embed/{v.bvid}" width="640" height="360" '
        'style="display:block;width:100%;height:auto;aspect-ratio:16/9;border:0" '
        'frameborder="0" allowfullscreen="true" allow="fullscreen; picture-in-picture" '
        'title="2× 试播"></iframe>'
        f'<p><a href="{url}">独立播放</a> · '
        f'<a href="{VIDEO_URL}{v.bvid}">在 B 站观看</a></p>'
    )
    return Item(id=f"bili-preview:{v.bvid}", title=v.title, link=url, content=body,
                published=parsedate_to_datetime(v.date) if v.date else None)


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
        data = json.load(response)
    if data.get("code") != 0 or not data.get("data"):
        LOG.warning("%s %s 返回业务错误 %s", bv, endpoint, data.get("code"))
        raise ValueError("视频暂不可用")
    return data["data"]


@dataclass
class Mp4Source:
    mirrors: tuple[str, ...]
    size: int

    def accepts(self, stream, byte_range: str) -> bool:
        if stream.status not in (200, 206):
            return False
        mime = stream.headers.get_content_type()
        if mime == "video/mp4":
            return True
        # 个别 CDN 会按片段头几个字节判断类型，WebKit 的 0-1 探测甚至会被
        # 标成二进制文件。仅放行已知 MP4 中与请求及接口文件大小完全吻合的片段。
        if (mime not in ("application/octet-stream", "image/x-icon")
                or stream.status != 206 or not byte_range or self.size <= 0):
            return False
        start, end = byte_range.removeprefix("bytes=").split("-")
        first = int(start) if start else max(0, self.size - int(end))
        last = min(int(end), self.size - 1) if start and end else self.size - 1
        return (first <= last
                and stream.headers.get("Content-Range") == f"bytes {first}-{last}/{self.size}"
                and stream.headers.get("Content-Length") == str(last - first + 1))


@lru_cache(maxsize=32)
def resolve(bv: str, period: int) -> Mp4Source:
    """单段公开 MP4。按五分钟窗口缓存地址，不保存视频、凭据或签名链接到磁盘。"""
    info = api("web-interface/view", bv)
    if info.get("rights", {}).get("pay") or info.get("is_upower_exclusive"):
        raise ValueError("需要在 B 站观看")
    for options in (dict(qn=64), dict(qn=32, platform="html5")):
        play = api("player/playurl", bv, cid=info["cid"], fnval=1, **options)
        parts = play.get("durl") or []
        if len(parts) != 1 or not play.get("format", "").startswith("mp4"):
            continue
        part = parts[0]
        # 只在同一份 MP4 的镜像间切换，不能拼接不同清晰度的字节范围。
        urls = [part.get("url"), *(part.get("backup_url") or [])]
        mirrors = tuple(dict.fromkeys(
            u for u in urls if isinstance(u, str)
            and re.fullmatch(r"https://[a-zA-Z0-9.-]+\.bilivideo\.com/[^\s]+", u)
        ))
        if mirrors:
            return Mp4Source(mirrors, int(part.get("size") or 0))
    raise ValueError("没有可用的单段 MP4")


def open_stream(bv: str, byte_range: str, *, source: Mp4Source | None = None):
    """最多试三个同源文件镜像，不跟随外域重定向，不记录签名地址。"""
    period = int(time.time() // 300)
    mirrors = ()
    for attempt in range(3):
        host = None
        try:
            if source is None:
                source = resolve(bv, period)
            if not mirrors:
                mirrors = source.mirrors[:3]
            url = mirrors[attempt % len(mirrors)]
            host = urlsplit(url).hostname
            stream = upstream(url, bv, byte_range)
            if source.accepts(stream, byte_range):
                if attempt and url != mirrors[0]:
                    # 随解析结果一起过期，后续分段直接用已成功的镜像。
                    source.mirrors = (url,) + tuple(u for u in mirrors if u != url)
                return stream
            stream.close()
            raise HTTPException("无效的视频响应")
        except (OSError, HTTPException, json.JSONDecodeError) as exc:
            reason = type(exc).__name__
            retry = attempt + 1 < max(2, len(mirrors))
            redirect = False
            if isinstance(exc, HTTPError):
                exc.close()
                reason = f"HTTP {exc.code}"
                redirect = 300 <= exc.code < 400 and attempt + 1 < len(mirrors)
                retry = retry and (redirect or exc.code >= 500 or exc.code == 408
                                   or (exc.code == 404 and host is not None))
            LOG.warning("%s %s %s%s", bv, host or "获取播放地址", reason,
                        "，稍后重试" if retry else "")
            if not retry:
                raise
            if not redirect:
                time.sleep(0.25)


# 仅在 PowerLinux 内存保存开头，不在打开文章时把视频传给手机。
PREFIX_BYTES = 1024 * 1024
_prefixes: OrderedDict[str, tuple[float, Mp4Source, bytes]] = OrderedDict()
_warming: set[str] = set()
_lock = Lock()


def cached_prefix(bv: str) -> tuple[Mp4Source, bytes] | None:
    with _lock:
        now = time.monotonic()
        while _prefixes and next(iter(_prefixes.values()))[0] <= now:
            _prefixes.popitem(last=False)
        hit = _prefixes.get(bv)
        return (hit[1], hit[2]) if hit else None


def exact_range(stream, first: int, last: int, total: int) -> bool:
    return (stream.status == 206
            and stream.headers.get("Content-Range") == f"bytes {first}-{last}/{total}"
            and stream.headers.get("Content-Length") == str(last - first + 1))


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
        with open_stream(bv, f"bytes=0-{length - 1}", source=source) as stream:
            if not exact_range(stream, 0, length - 1, source.size):
                return
            data = stream.read(length)
        if len(data) == length:
            with _lock:
                _prefixes[bv] = (time.monotonic() + 300, source, data)
                if len(_prefixes) > 16:
                    _prefixes.popitem(last=False)
    finally:
        with _lock:
            _warming.discard(bv)


class Handler(BaseHTTPRequestHandler):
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

    def serve_prefix(self, bv: str, byte_range: str) -> bool:
        hit = cached_prefix(bv)
        if not hit or not byte_range or byte_range.startswith("bytes=-"):
            return False
        source, data = hit
        left, right = byte_range[6:].split("-")
        first = int(left)
        last = min(int(right) if right else source.size - 1, source.size - 1)
        if first >= len(data) or first > last:
            return False
        self.send_response(206)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        self.send_header("Content-Range", f"bytes {first}-{last}/{source.size}")
        self.end_headers()
        try:
            self.wfile.write(memoryview(data)[first:last + 1])
            if last >= len(data):
                # 固定同一版 MP4。已发出 206 后不能追加错误页或另一份视频。
                with open_stream(bv, f"bytes={len(data)}-{last}", source=source) as tail:
                    if not exact_range(tail, len(data), last, source.size):
                        raise HTTPException("续传范围不符")
                    shutil.copyfileobj(tail, self.wfile, length=65536)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (OSError, HTTPException, ValueError) as exc:
            self.close_connection = True
            with _lock:
                _prefixes.pop(bv, None)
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
                if not path.startswith(("/preload/", "/stream/")):
                    return self.send_error(404)
                videos = {}
            else:
                videos = {v.bvid: v} if v else catalog(FEED)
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
            match = re.fullmatch(rf"/(watch|embed|stream|preload)/({BV})", path)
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
            if action == "preload":
                if self.command != "GET" or (not self.page_origin and self.headers.get("X-Player-Preload") != "1"):
                    return self.send_error(403)
                preload(bv)
                return self.send_body("text/plain", "")
            byte_range = self.headers.get("Range", "")
            if byte_range and not re.fullmatch(r"bytes=(?:\d{1,20}-\d{0,20}|-\d{1,20})", byte_range):
                return self.send_error(416)
            if self.command == "HEAD":
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                return
            if self.serve_prefix(bv, byte_range):
                return
            stream = open_stream(bv, byte_range)
        except HTTPError as exc:
            exc.close()
            return self.send_error(416 if exc.code == 416 else 502)
        except (OSError, HTTPException, ValueError, KeyError, ElementTree.ParseError) as exc:
            LOG.warning("%s 请求失败 %s", bv or "订阅", type(exc).__name__)
            return self.send_body("text/plain", "视频暂不可用，请打开 B 站原页", 502)

        with stream:
            try:
                self.send_response(stream.status)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("Accept-Ranges", "bytes")
                for name in ("Content-Length", "Content-Range"):
                    if name in stream.headers:
                        self.send_header(name, stream.headers[name])
                self.end_headers()
                shutil.copyfileobj(stream, self.wfile, length=65536)
            except (BrokenPipeError, ConnectionResetError):
                # 拖动进度或切换条目时，WebKit 会取消原先的请求。
                pass
            except (OSError, HTTPException) as exc:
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


if __name__ == "__main__":
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--tailnet-ip", type=IPv4Address)
    parser.add_argument("--https-host", help="Tailscale Serve 的 HTTPS 主机名，可带端口")
    parser.add_argument("--video", help="兼容原试播入口的单个 BV 号")
    parser.add_argument("--key-file", type=Path, help="验证 RSS 播放链接的密钥文件")
    parser.add_argument("--page-origin", help="仅为该 HTTPS 播放页提供签名取流，不读取本地订阅")
    parser.add_argument("--mac-origin", default=os.environ.get("BILI_MAC_ORIGIN", ""))
    parser.add_argument("--mac-clients", default=os.environ.get("BILI_MAC_CLIENTS", ""),
                        help="允许使用取流节点的 Tailscale IP，以逗号分隔")
    args = parser.parse_args()
    handler = Handler
    if args.page_origin or args.mac_origin:
        if not args.mac_clients or not args.key_file or bool(args.page_origin) == bool(args.mac_origin):
            parser.error("请指定 --mac-clients、--key-file 及唯一的节点角色")
        if not re.fullmatch(r"https://[a-z0-9.-]+\.ts\.net(:[0-9]{1,5})?", args.page_origin or args.mac_origin):
            parser.error("节点地址需为 Tailscale Serve 的 HTTPS 地址")
    if args.key_file and not args.https_host:
        parser.error("私网签名播放需配置 --https-host")
    if args.page_origin:
        handler = media_handler(args.https_host, args.page_origin, read_player_key(args.key_file))
    elif args.tailnet_ip or args.video or args.https_host:
        video = catalog(FEED).get(args.video)
        if not args.tailnet_ip or not video:
            parser.error("私网试播需同时提供 --tailnet-ip 和订阅中存在的 --video")
        if args.https_host and not re.fullmatch(r"[a-z0-9.-]+\.ts\.net(:[0-9]{1,5})?", args.https_host):
            parser.error("请提供 Tailscale Serve 的 ts.net 主机名")
        key = read_player_key(args.key_file) if args.key_file else None
        handler = single_video_handler(video, f"{args.tailnet_ip}:{args.port}", args.https_host, key)
        handler.mac_origin = args.mac_origin
    if args.mac_clients:
        handler.mac_clients = tuple(args.mac_clients.split(","))
    with ThreadingHTTPServer(("127.0.0.1", args.port), handler) as server:
        role = "签名取流" if args.page_origin else "播放器"
        print(f"{role} http://127.0.0.1:{args.port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
