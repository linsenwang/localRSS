"""只读订阅服务。只提供公开的订阅文件，按文件版本处理条件请求和 gzip。"""

from __future__ import annotations

import argparse
import gzip
import html
import os
import secrets
import stat
import sys
import threading
import xml.etree.ElementTree as ET
from collections import OrderedDict
from concurrent.futures import Future
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from string import Template
from typing import BinaryIO
from urllib.parse import quote, unquote

if __package__:
    from .http_server import BoundedHTTPServer
else:  # serve.sh 直接运行 localrss/serve.py
    from http_server import BoundedHTTPServer

SUFFIXES = (".xml", ".rss", ".atom")
MAX_GZIP_SIZE = 4 * 1024 * 1024
CACHE_ENTRIES = 16
CACHE_BYTES = 8 * 1024 * 1024
MAX_COMPRESSIONS = 2


def _public_name(name: str) -> bool:
    return (bool(name) and not name.startswith(".") and "\\" not in name
            and all(ch >= " " and not "\ud800" <= ch <= "\udfff" for ch in name))


def _open_feed(root: Path, path: str) -> tuple[BinaryIO, os.stat_result]:
    # 每级目录都禁止跟随符号链接。检查和打开用同一描述符，避免路径被并发替换。
    parts = path.removeprefix("/").split("/")
    if (not path.startswith("/") or not path.lower().endswith(SUFFIXES)
            or not all(map(_public_name, parts))):
        raise FileNotFoundError
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise FileNotFoundError
        return os.fdopen(fd, "rb"), info
    except BaseException:
        os.close(fd)
        raise


def _accepts_gzip(value: str) -> bool:
    for part in value.lower().split(","):
        encoding, *params = part.strip().split(";")
        if encoding.strip() != "gzip":
            continue
        for param in params:
            key, _, quality = param.partition("=")
            if key.strip() == "q":
                try:
                    return 0 < float(quality) <= 1
                except ValueError:
                    return False
        return True
    return False


def _feed_title(source: BinaryIO) -> str:
    """只读频道头。缺失、截断或格式未知时用文件名，不用首篇文章的标题。"""
    prefix = source.read(8192).decode("utf-8-sig", errors="replace")
    if "<!DOCTYPE" in prefix or "\0" in prefix:
        return ""
    parser = ET.XMLPullParser(events=("start", "end"))
    tags = []
    try:
        parser.feed(prefix)
        for event, node in parser.read_events():
            tag = node.tag.rsplit("}", 1)[-1]
            if event == "start":
                if tag in {"item", "entry"}:
                    break
                tags.append(tag)
            else:
                if tags in (["rss", "channel", "title"], ["feed", "title"]):
                    return " ".join("".join(node.itertext()).split())[:240]
                tags.pop()
    except (ET.ParseError, ValueError, LookupError):
        pass
    return ""


def _feed_row(name: str, title: str, info: os.stat_result) -> str:
    size = info.st_size
    if size >= 1024 * 1024:
        display_size = f"{size / (1024 * 1024):.1f} MiB"
    elif size >= 1024:
        display_size = f"{size / 1024:.0f} KiB"
    else:
        display_size = f"{size} B"
    when = datetime.fromtimestamp(info.st_mtime).astimezone()
    return (
        f'<li><a href="{quote(name)}"><strong>{html.escape(title or Path(name).stem)}</strong>'
        f'<span>{html.escape(name)}</span></a>'
        f'<time title="订阅文件更新时间" datetime="{when.isoformat(timespec="seconds")}">{when:%Y-%m-%d %H:%M}</time>'
        f'<span class="size">{display_size}</span>'
        '<button hidden type="button"><svg aria-hidden="true"><use href="#copy"/></svg>'
        '复制地址</button></li>'
    )


def _not_modified(headers, etag: str, modified: float) -> bool:
    # 先比较 ETag。HTTP 日期只有秒级精度，单独用日期会漏掉同一秒里的第二次更新。
    if "If-None-Match" in headers:
        return any(tag.strip().removeprefix("W/") in ("*", etag)
                   for line in headers.get_all("If-None-Match") for tag in line.split(","))
    if "If-Modified-Since" in headers:
        try:
            dt = parsedate_to_datetime(headers["If-Modified-Since"])
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(modified) <= dt.timestamp()
        except (ValueError, TypeError, IndexError, OverflowError, OSError):
            pass
    return False


class FeedServer(BoundedHTTPServer):
    def __init__(self, address: tuple[str, int], directory: Path, *, max_connections: int = 32):
        self.directory = Path(directory).resolve()
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._lock = threading.Lock()
        self._inflight: dict[str, Future] = {}
        self._compressions = threading.BoundedSemaphore(MAX_COMPRESSIONS)
        super().__init__(address, FeedHandler, max_connections=max_connections)

    def feeds(self) -> list[str]:
        try:
            return sorted(self._feed_names())
        except FileNotFoundError:
            return []  # 整个输出目录被移走，首次刷新时会重新生成。

    def _feed_names(self):
        for folder, dirs, files, fd in os.fwalk(self.directory):
            dirs[:] = [d for d in dirs if _public_name(d)]
            for name in files:
                if not _public_name(name) or not name.lower().endswith(SUFFIXES):
                    continue
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    yield str((Path(folder) / name).relative_to(self.directory))

    def compressed(self, etag: str, source: BinaryIO, size: int) -> bytes:
        # 只在登记任务和调整缓存时持锁。同一版本共享结果，其他源可直接命中缓存。
        with self._lock:
            if etag in self._cache:
                self._cache.move_to_end(etag)
                return self._cache[etag]
            job = self._inflight.get(etag)
            owner = job is None
            if owner:
                job = self._inflight[etag] = Future()
        if not owner:
            return job.result()
        try:
            # 限制同时驻留的未压缩正文，避免阅读器一次拉取多个大订阅时内存陡增。
            with self._compressions:
                raw = source.read(size)
                if len(raw) != size:
                    raise OSError("订阅文件未完整读取")
                body = gzip.compress(raw, compresslevel=3, mtime=0)
            with self._lock:
                self._cache[etag] = body
                while (len(self._cache) > CACHE_ENTRIES
                       or sum(map(len, self._cache.values())) > CACHE_BYTES):
                    self._cache.popitem(last=False)
            job.set_result(body)
            return body
        except BaseException as exc:
            job.set_exception(exc)
            raise
        finally:
            with self._lock:
                del self._inflight[etag]


class FeedHandler(BaseHTTPRequestHandler):
    server: FeedServer
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True
    timeout = 20

    def log_request(self, code="-", size="-") -> None:
        # 查询串可能含阅读器的私有参数。
        path = getattr(self, "path", "").partition("?")[0]
        self.log_message('"%s %s %s" %s %s', self.command, path, self.request_version, code, size)

    def _index(self) -> None:
        rows = []
        for name in self.server.feeds():
            try:
                source, info = _open_feed(self.server.directory, "/" + name)
                with source:
                    rows.append(_feed_row(name, _feed_title(source), info))
            except (OSError, OverflowError, ValueError):
                continue  # 刚被移除的文件不影响其他订阅源
        nonce = secrets.token_urlsafe(16)
        template = Template(Path(__file__).with_name("feed_index.html").read_text(encoding="utf-8"))
        body = template.substitute(nonce=nonce, count=len(rows), rows="\n".join(rows)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)

    def _send(self) -> None:
        uri = self.path.partition("?")[0]
        if uri == "/":
            return self._index()
        try:
            path = unquote(uri, errors="strict")
            source, info = _open_feed(self.server.directory, path)
        except (OSError, UnicodeError):
            self.send_error(404, "Feed not found")
            return

        with source:
            use_gzip = (1024 <= info.st_size <= MAX_GZIP_SIZE
                        and _accepts_gzip(",".join(self.headers.get_all("Accept-Encoding", []))))
            # 输出文件用原子替换发布。版本、响应头和正文都来自同一份已打开的文件。
            etag = (f'"{info.st_dev:x}-{info.st_ino:x}-{info.st_mtime_ns:x}-'
                    f'{info.st_ctime_ns:x}-{info.st_size:x}-{int(use_gzip)}"')
            fresh = _not_modified(self.headers, etag, info.st_mtime)
            body = None
            if use_gzip and not fresh:
                try:
                    body = self.server.compressed(etag, source, info.st_size)
                except OSError:
                    self.send_response(503)
                    self.send_header("Retry-After", "1")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(304 if fresh else 200)
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", self.date_time_string(info.st_mtime))
            self.send_header("Vary", "Accept-Encoding")
            self.send_header("Cache-Control", "private, no-cache")
            if not fresh:
                kind = "atom" if path.lower().endswith(".atom") else "rss"
                self.send_header("Content-Type", f"application/{kind}+xml; charset=utf-8")
                if body is not None:
                    self.send_header("Content-Encoding", "gzip")
                length = len(body) if body is not None else info.st_size
                self.send_header("Content-Length", str(length))
            self.end_headers()
            if fresh or self.command == "HEAD":
                return
            if body is not None:
                self.wfile.write(body)
            elif info.st_size and self.connection.sendfile(source, count=info.st_size) != info.st_size:
                self.close_connection = True

    def do_GET(self) -> None:
        try:
            # 同一连接可连续拉取多个订阅。不要把不支持的请求体当成下一条请求。
            if ("Transfer-Encoding" in self.headers
                    or any(v.strip() != "0" for v in self.headers.get_all("Content-Length", []))):
                self.send_error(400, "Request body not supported")
                return
            self._send()
        except (ConnectionError, TimeoutError):
            self.close_connection = True

    do_HEAD = do_GET


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="serve.sh", description=__doc__)
    parser.add_argument("-b", "--bind", default=os.environ.get("HOST") or "127.0.0.1",
                        help="绑定地址，默认 127.0.0.1")
    parser.add_argument("-p", "--port", type=int, default=os.environ.get("PORT") or 8666,
                        help="端口，默认 8666，填 0 自动分配")
    parser.add_argument("-d", "--directory", type=Path, help="订阅目录，默认项目的 output/",
                        default=os.environ.get("RSS_OUTPUT_DIR") or Path(__file__).resolve().parents[1] / "output")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port 超出有效端口范围")
    try:
        args.directory.mkdir(parents=True, exist_ok=True)
        server = FeedServer((args.bind, args.port), args.directory)
    except (OSError, ValueError) as exc:
        print(f"[serve] 启动失败：{exc}", file=sys.stderr)
        return 1
    with server:
        origin = server.origin + "/"
        print(f"[serve] {origin}  ->  {server.directory}", flush=True)
        for name in server.feeds():
            print(f"[serve]   {origin}{quote(name)}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
