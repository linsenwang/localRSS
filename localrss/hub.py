"""一个极简的 WebSub hub（发布端和订阅端之间的中转站）。

为什么要自己跑一个：WebSub 里 hub 必须**同时够得到发布端和订阅端**。公共 hub
（websubhub.com、pubsubhubbub.appspot.com）都在公网上，抓不到只绑在 tailnet 上的
feed，所以这套环境只能自建。

三方关系（hub 跑在本机时）：

    FreshRSS ──①POST hub.mode=subscribe──▶ 本机 hub
       ▲                                      │
       │                              ②GET 回调地址验签（回显 challenge）
       │                                      │
       └──③POST 推送 feed 内容─────────────────┘

只实现规范里必须的三件事：

  hub.mode=publish       发布端通知「这个 feed 更新了」→ 抓 feed，内容有变化就推给订阅者
  hub.mode=subscribe     订阅端要订阅 → 同步验签（FreshRSS 发 hub.verify=sync）→ 记下订阅，
                         并按惯例立刻推一次当前内容
  hub.mode=unsubscribe   退订 → 同样验签 → 删掉订阅

订阅关系和各回调最后确认的摘要保存在 state/hub.json。发布请求的 204 表示已接收，
推送在后台完成。若部分回调重试后仍失败，下次收到同一内容的通知时只补投未确认者。
只用标准库，不需要任何第三方包。
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.client
import ipaddress
import json
import math
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from functools import lru_cache
from http.server import BaseHTTPRequestHandler
from pathlib import Path

if __package__:
    from .atomic import atomic_write_text
    from .http_server import BoundedHTTPServer
else:  # 兼容直接运行 python3 localrss/hub.py
    from atomic import atomic_write_text
    from http_server import BoundedHTTPServer

DEFAULT_PORT = 8667
DEFAULT_HOST = "127.0.0.1"
DEFAULT_STATE = "state/hub.json"
DEFAULT_LEASE = 7 * 24 * 3600  # 订阅租期，7 天
FETCH_TIMEOUT = 20.0
# 推送要把整个 feed 传上去，FreshRSS 收下后还要更新数据库，比抓一次 feed 慢得多。
# 20 秒在链路抖一下、或几篇大 feed 同时到的时候很容易不够（见 2026-11-20 的
# 连续三次 timed out），所以单独给推送更长的超时。
PUSH_TIMEOUT = 45.0
PUSH_ATTEMPTS = 3
PUSH_RETRY_DELAY = 3.0
VERIFY_TIMEOUT = 10.0
PUBLISH_WORKERS = 4
MAX_CONNECTIONS = 32
MAX_FEED_BYTES = 32 * 1024 * 1024
MAX_FORM_BYTES = 64 * 1024
UA = "local-rss-hub"


class _RedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib 会把部分 POST 重定向改成 GET。登录页的 200 不代表订阅端收到了正文。
        if req.get_method() == "POST" or not _http_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


@lru_cache(maxsize=2)
def _opener(direct: bool):
    # 本机、局域网和 tailnet 不绕代理，公网仍按环境设置。reader 只导入常量时
    # 不必加载系统代理设置或为 HTTP 初始化 HTTPS 上下文。
    proxy = urllib.request.ProxyHandler({} if direct else None)
    return urllib.request.build_opener(proxy, _RedirectHandler)


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _redact_query(text: str) -> str:
    # FreshRSS 的回调查询串带有访问令牌，不应出现在日志和状态页上。
    return text.partition("?")[0]


def _http_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        return (parts.scheme in ("http", "https") and bool(parts.hostname)
                and parts.port != 0 and parts.username is None and "#" not in url
                and not any(ord(c) <= 32 or ord(c) == 127 for c in url))
    except ValueError:
        return False


def _is_local_url(url: str) -> bool:
    host = urllib.parse.urlsplit(url).hostname or ""
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False  # 域名交给环境里的代理规则


def _request(url: str, *, data: bytes | None = None, headers: dict | None = None,
             method: str | None = None, timeout: float = FETCH_TIMEOUT):
    if not _http_url(url):
        raise ValueError("需要有效的 HTTP(S) 地址")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    return _opener(_is_local_url(url)).open(req, timeout=timeout)


def verify_callback(callback: str, mode: str, topic: str, verify_token: str,
                    lease_seconds: int = DEFAULT_LEASE) -> bool:
    """意图验证：把 challenge 发给回调地址，对方必须原样回显才算数。

    这一步是防「别人替你订阅」的 —— 订阅动作必须是回调地址的主人自己同意的。
    FreshRSS 的 p/api/pshb.php 就是收到这个 GET 后把 hub_challenge 原样返回。
    """
    challenge = secrets.token_hex(20)
    params = {"hub.mode": mode, "hub.topic": topic, "hub.challenge": challenge}
    if mode == "subscribe":
        params["hub.lease_seconds"] = str(lease_seconds)
    if verify_token:
        params["hub.verify_token"] = verify_token
    sep = "&" if "?" in callback else "?"
    url = callback + sep + urllib.parse.urlencode(params)
    label = _redact_query(callback)

    try:
        with _request(url, headers={"User-Agent": UA}, timeout=VERIFY_TIMEOUT) as r:
            body = r.read(4097)
            ok = 200 <= r.status < 300 and len(body) <= 4096 and body.strip() == challenge.encode()
    except urllib.error.HTTPError as e:
        e.close()
        _log(f"验签  {label} -> HTTP {e.code} {_redact_query(str(e.reason))}，拒绝")
        return False
    except (OSError, ValueError, http.client.HTTPException) as e:
        _log(f"验签  {label} 连不上：{_redact_query(str(e))}，拒绝")
        return False

    _log(f"验签  {label} -> {'通过' if ok else 'challenge 回显不对，拒绝'}")
    return ok


class Hub:
    """按订阅记录成功投递的摘要。相同 topic 的通知排队合并，避免旧内容后到。"""

    def __init__(self, state_path: Path, lease_seconds: int = DEFAULT_LEASE):
        self.state_path = state_path
        self.lease_seconds = lease_seconds
        self._lock = threading.Lock()
        # 同一阅读器同时收几个大 feed 容易超时。按回调站点串行，互不相关的站点可并行。
        self._push_locks = weakref.WeakValueDictionary()
        self._subs: dict[str, list[dict]] = {}
        self._active: set[str] = set()
        self._pending: dict[str, bool] = {}  # topic -> force，按先后顺序出队
        self._load()

    # ---- 持久化 ----------------------------------------------------------

    def _load(self) -> None:
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("状态文件的根节点需要是对象")
            if raw and "subscriptions" not in raw:
                raise ValueError("缺少 subscriptions，可能不是 Hub 状态文件")
            subs = raw.get("subscriptions", {})
            digests = raw.get("digests", {})
            if (not isinstance(subs, dict) or not isinstance(digests, dict)
                    or not all(isinstance(d, str) for d in digests.values())):
                raise ValueError("subscriptions 和 digests 需要是对象")
            for topic, items in subs.items():
                if not isinstance(items, list):
                    raise ValueError("订阅列表格式不正确")
                for sub in items:
                    if (not isinstance(sub, dict) or not isinstance(sub.get("callback"), str)
                            or not isinstance(sub.get("secret", ""), str)
                            or not isinstance(sub.get("digest", digests.get(topic, "")), str)
                            or type(sub.get("lease_end")) not in (float, int)
                            or not math.isfinite(sub["lease_end"])):
                        raise ValueError("订阅记录格式不正确")
                    # 老状态只有按 topic 汇总的摘要，升级时沿用，避免全部重推。
                    if topic in digests:
                        sub.setdefault("digest", digests[topic])
            self._subs = subs
        except FileNotFoundError:
            return
        except (OSError, ValueError, OverflowError, RecursionError) as e:
            # 不能在读失败后以空状态覆盖原有订阅。
            raise ValueError(f"无法读取 {self.state_path}，请检查订阅状态文件：{e}") from e

    def _save_topic_locked(self, topic: str, items: list[dict]) -> None:
        # 写盘成功后再替换内存状态。只有同一订阅的租期可以原地延期。
        now = time.time()
        subs = {}
        digests = {}
        for url, records in {**self._subs, topic: items}.items():
            alive = [s for s in records if s["lease_end"] > now]
            if not alive:
                continue
            subs[url] = alive
            # reader.wait_for_pushes 仍读取旧的 digests。所有有效回调都确认后再标记该源。
            digest = alive[0].get("digest")
            if digest and all(s.get("digest") == digest for s in alive):
                digests[url] = digest
        payload = {"subscriptions": subs, "digests": digests}
        atomic_write_text(self.state_path, json.dumps(payload, ensure_ascii=False, indent=2),
                          mode=0o600)
        self._subs = subs
        for expired in self._pending.keys() - subs.keys():
            del self._pending[expired]

    # ---- 订阅 ------------------------------------------------------------

    def subscribe(self, topic: str, callback: str, secret: str) -> None:
        with self._lock:
            now = time.time()
            current = self._subs.get(topic, [])
            active = next((s for s in current if s["callback"] == callback
                           and s.get("secret", "") == secret and s["lease_end"] > now), None)
            if active is not None:
                # 正常续期保留摘要和对象身份，正在途中的请求仍然可以确认。
                previous = active["lease_end"]
                active["lease_end"] = now + self.lease_seconds
                try:
                    self._save_topic_locked(topic, current)
                except BaseException:
                    active["lease_end"] = previous
                    raise
            else:
                subs = [s for s in current if s["callback"] != callback]
                subs.append({"callback": callback, "secret": secret, "lease_end": now + self.lease_seconds})
                self._save_topic_locked(topic, subs)
        _log(f"订阅  {_redact_query(topic)}\n      -> {_redact_query(callback)}（租期 {self.lease_seconds}s）")

    def unsubscribe(self, topic: str, callback: str) -> None:
        with self._lock:
            current = self._subs.get(topic, [])
            subs = [s for s in current if s["callback"] != callback]
            if len(subs) != len(current):
                self._save_topic_locked(topic, subs)
        _log(f"退订  {_redact_query(topic)} -> {_redact_query(callback)}")

    def _live_records(self, topic: str) -> list[dict]:
        """该 topic 还没过期的订阅，顺手清掉过期的。"""
        with self._lock:
            all_subs = self._subs.get(topic, [])
            now = time.time()
            alive = [s for s in all_subs if s["lease_end"] > now]
            if len(alive) != len(all_subs):
                self._save_topic_locked(topic, alive)
            return alive

    def live_subscriptions(self, topic: str) -> list[dict]:
        return [s.copy() for s in self._live_records(topic)]

    def snapshot(self) -> dict[str, list[dict]]:
        with self._lock:
            now = time.time()
            result = {}
            for topic, subs in self._subs.items():
                alive = [s.copy() for s in subs if s["lease_end"] > now]
                if alive:
                    result[topic] = alive
            return result

    # ---- 发布 ------------------------------------------------------------

    def publish(self, topic: str, force: bool = False, *, background: bool = False) -> None:
        """空闲时直接推送。HTTP 通知和并发更新排队，每个已订阅的源至多排一次。"""
        with self._lock:
            if topic not in self._subs:
                return
            # 抓取或投递期间发生的更新要再抓一次，以免漏掉最新版本。
            self._pending[topic] = self._pending.get(topic, False) or force
            task = self._claim_locked()
        if task is None:
            return
        if not background:
            return self._drain(task)
        try:
            threading.Thread(target=self._drain, args=(task,), daemon=True).start()
        except RuntimeError:
            url, forced = task
            with self._lock:
                self._active.remove(url)
                if url in self._subs:
                    self._pending[url] = self._pending.get(url, False) or forced
            raise

    def _claim_locked(self) -> tuple[str, bool] | None:
        if len(self._active) >= PUBLISH_WORKERS:
            return None
        topic = next((t for t in self._pending if t not in self._active), None)
        if topic is None:
            return None
        self._active.add(topic)
        return topic, self._pending.pop(topic)

    def _drain(self, task: tuple[str, bool] | None) -> None:
        # 同一轮多个源更新时复用工作线程，队列清空后退出。
        while task is not None:
            topic, force = task
            try:
                self._deliver(topic, force)
            except OSError as e:
                _log(f"错误  {_redact_query(topic)} —— 保存投递状态失败：{e}")
            except Exception as e:
                # 后台工作线程还要处理队列里已经返回 204 的其余通知。
                _log(f"错误  {_redact_query(topic)} —— 投递异常（{type(e).__name__}）")
            finally:
                with self._lock:
                    self._active.remove(topic)
            with self._lock:
                task = self._claim_locked()

    def _deliver(self, topic: str, force: bool) -> None:
        subs = self._live_records(topic)
        if not subs:
            return
        body = self._fetch(topic)
        if body is None:
            return

        digest = hashlib.sha256(body).hexdigest()
        targets = [s for s in subs if force or s.get("digest") != digest]
        label = _redact_query(topic)
        if not targets:
            _log(f"通知  {label} —— 内容和上次推的一样，不推")
            return

        pushed = 0
        for sub in targets:
            try:
                success = self._push(sub, body, topic=topic)
            except Exception as exc:
                # 订阅数据异常不影响同一源的其他阅读器，也不记录可能带凭据的异常正文。
                _log(f"错误  {label} —— 单个回调异常（{type(exc).__name__}）")
                continue
            if not success:
                continue
            pushed += 1
            try:
                self._confirm(topic, sub, digest)
            except OSError as e:
                _log(f"错误  {label} —— 确认投递失败，继续推送其余订阅：{e}")

        _log(f"通知  {label} —— 推给 {pushed}/{len(targets)} 个订阅者（{len(body)} 字节）")

    def _confirm(self, topic: str, sub: dict, digest: str) -> None:
        # 推送期间可能已退订或换了密钥，不能把旧请求的结果写给新订阅。
        with self._lock:
            current = self._subs.get(topic, [])
            if sub.get("digest") != digest and any(s is sub for s in current):
                records = [dict(s, digest=digest) if s is sub else s for s in current]
                self._save_topic_locked(topic, records)

    def _fetch(self, url: str) -> bytes | None:
        label = _redact_query(url)
        try:
            with _request(url, headers={"User-Agent": UA}) as r:
                if r.status != 200:
                    raise ValueError(f"需要完整 feed，收到 HTTP {r.status}")
                mime = r.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                if mime in {"text/html", "application/xhtml+xml"}:
                    raise ValueError("收到 HTML 网页，可能需要登录")
                value = r.headers.get("Content-Length")
                size = int(value) if value is not None else None
                if size is not None and not 0 < size <= MAX_FEED_BYTES:
                    raise ValueError(f"异常 feed 大小 {size} 字节")
                body = r.read(MAX_FEED_BYTES + 1)
                # 指定读取长度后，HTTPResponse 在连接提前关闭时可能直接返回半截数据。
                if not body or len(body) > MAX_FEED_BYTES or (size and len(body) != size):
                    raise ValueError(f"feed 为空、超限或不完整（收到 {len(body)} 字节）")
                prefix = body[:256].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
                if prefix.startswith((b"<!doctype html", b"<html")):
                    raise ValueError("收到 HTML 网页，未推送")
                return body
        except urllib.error.HTTPError as e:
            e.close()
            _log(f"错误  抓 feed {label} 失败：HTTP {e.code} {_redact_query(str(e.reason))}")
        except (OSError, ValueError, http.client.HTTPException) as e:
            _log(f"错误  抓 feed {label} 失败：{_redact_query(str(e))}")
        return None

    def _reader_lock(self, callback: str):
        url = urllib.parse.urlsplit(callback)
        origin = (url.scheme, url.hostname, url.port or (443 if url.scheme == "https" else 80))
        with self._lock:
            # 等待和持锁的线程都离开后，弱引用自动移除。不为旧订阅永久占用锁。
            return self._push_locks.setdefault(origin, threading.Lock())

    def _push(self, sub: dict, body: bytes, *, topic: str | None = None) -> bool:
        headers = {
            "Content-Type": "application/rss+xml; charset=utf-8",
            "User-Agent": UA,
        }
        secret = sub.get("secret") or ""
        if secret:
            mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha1).hexdigest()
            headers["X-Hub-Signature"] = f"sha1={mac}"

        label = _redact_query(sub["callback"])
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            delay = PUSH_RETRY_DELAY * attempt
            try:
                with self._reader_lock(sub["callback"]):
                    # 可能在排队或等待重试时退订、续订、过期。
                    if topic is not None:
                        with self._lock:
                            if (sub["lease_end"] <= time.time()
                                    or not any(s is sub for s in self._subs.get(topic, []))):
                                return False
                    with _request(
                        sub["callback"],
                        data=body,
                        headers=headers,
                        method="POST",
                        timeout=PUSH_TIMEOUT,
                    ) as r:
                        _log(f"推送  {label} -> HTTP {r.status}")
                        return 200 <= r.status < 300
            except urllib.error.HTTPError as e:
                e.close()
                reason = f"HTTP {e.code} {_redact_query(str(e.reason))}"
                retry = e.code in (408, 429) or e.code >= 500
                wait = (e.headers or {}).get("Retry-After", "")
                if wait.isdecimal() and len(wait) <= 6:
                    delay = min(60, max(delay, int(wait)))
            except (OSError, http.client.HTTPException) as e:
                reason, retry = _redact_query(str(e)), True
            except ValueError as e:
                reason, retry = _redact_query(str(e)), False
            if not retry or attempt == PUSH_ATTEMPTS:
                _log(f"错误  推送 {label} 失败：{reason}")
                return False
            _log(f"重试  推送 {label}：{reason}（第 {attempt}/{PUSH_ATTEMPTS} 次）")
            time.sleep(delay)
        return False


def _pairs(query: str) -> list[tuple[str, str]]:
    return urllib.parse.parse_qsl(query, keep_blank_values=True, max_num_fields=256, errors="strict")


def make_handler(hub: Hub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = UA
        protocol_version = "HTTP/1.1"
        timeout = 15

        def handle(self) -> None:
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError):
                pass  # 客户端提前结束连接，不影响已入队的通知。

        def _reply(self, code: int, text: str = "") -> None:
            body = text.encode("utf-8")
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            """给个能直接看的页面，方便确认订阅有没有登记上。"""
            path = self.path.partition("?")[0]
            if path not in ("/", "/index.html"):
                return self._reply(404, "not found\n")

            subs = hub.snapshot()
            now = time.time()
            lines = [
                "local_rss WebSub hub",
                "",
                f"订阅 {sum(len(v) for v in subs.values())} 个：",
            ]
            for topic, items in subs.items():
                lines.append(f"  {_redact_query(topic)}")
                for sub in items:
                    left = int(sub.get("lease_end", 0) - now)
                    lines.append(f"    -> {_redact_query(sub['callback'])}（租期还剩 {left}s）")
            self._reply(200, "\n".join(lines) + "\n")

        def _read_form(self) -> list[tuple[str, str]] | None:
            lengths = self.headers.get_all("Content-Length") or ["0"]
            value = lengths[0].strip()
            if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                    or not value.isascii() or not value.isdecimal()):
                self.close_connection = True
                return self._reply(400, "需要有效的 Content-Length\n")
            if len(value) > 10 or int(value) > MAX_FORM_BYTES:
                self.close_connection = True
                return self._reply(413, "请求过大\n")
            length = int(value)
            raw = self.rfile.read(length) if length else b""
            if len(raw) != length:
                self.close_connection = True
                return self._reply(400, "请求不完整\n")
            try:
                # body 是标准的 form，query 一起兼容掉。
                return _pairs(raw.decode("utf-8")) + _pairs(self.path.partition("?")[2])
            except ValueError:
                return self._reply(400, "表单内容无效或字段过多\n")

        def do_POST(self) -> None:
            pairs = self._read_form()
            if pairs is None:
                return
            p = dict(pairs)
            mode = p.get("hub.mode", "")

            if mode == "publish":
                # 发布端通知：hub.url 可以重复出现，一次通知多个 topic
                topics = dict.fromkeys(v for k, v in pairs if k == "hub.url" and v)
                if not topics or not all(map(_http_url, topics)):
                    return self._reply(400, "缺少或无效的 hub.url\n")
                try:
                    for topic in topics:
                        hub.publish(topic, background=True)
                except RuntimeError as e:
                    _log(f"错误  启动推送失败：{e}")
                    return self._reply(503, "启动推送失败\n")
                return self._reply(204)

            if mode in ("subscribe", "unsubscribe"):
                topic = p.get("hub.topic", "")
                callback = p.get("hub.callback", "")
                if not _http_url(topic) or not _http_url(callback):
                    return self._reply(400, "缺少或无效的 hub.topic 或 hub.callback\n")
                # FreshRSS 发的是 hub.verify=sync：验证要在这次请求里做完，
                # 响应码本身就代表订阅成没成。
                if not verify_callback(callback, mode, topic, p.get("hub.verify_token", ""),
                                       hub.lease_seconds):
                    return self._reply(422, "callback 验证失败\n")

                try:
                    if mode == "subscribe":
                        hub.subscribe(topic, callback, p.get("hub.secret", ""))
                        # 新订阅没有摘要，会立即收到当前内容。其他已确认的订阅无需重推。
                        hub.publish(topic, background=True)
                    else:
                        hub.unsubscribe(topic, callback)
                except (OSError, RuntimeError) as e:
                    _log(f"错误  处理订阅失败：{e}")
                    return self._reply(503, "处理订阅失败\n")
                return self._reply(204)

            self._reply(400, f"不认识的 hub.mode：{mode!r}\n")

        def log_message(self, fmt: str, *args) -> None:
            _log(f"HTTP  {self.address_string()} {_redact_query(fmt % args)}")

    return Handler


class HubServer(BoundedHTTPServer):
    """限制同时读取表单、同步验签和等待 Keep-Alive 的连接数。"""

    def __init__(self, address, handler):
        super().__init__(address, handler, max_connections=MAX_CONNECTIONS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rss-hub.py",
        description="local_rss 自用的极简 WebSub hub（标准库实现，无第三方依赖）",
    )
    parser.add_argument(
        "-b", "--bind", default=os.environ.get("HUB_HOST") or DEFAULT_HOST,
        help=f"绑定地址，默认 {DEFAULT_HOST}（只本机；给 tailnet 用见 hub.sh）",
    )
    parser.add_argument(
        "-p", "--port", type=int, default=os.environ.get("HUB_PORT") or DEFAULT_PORT,
        help=f"端口，默认 {DEFAULT_PORT}，填 0 自动分配",
    )
    parser.add_argument(
        "-s", "--state", default=os.environ.get("HUB_STATE") or DEFAULT_STATE,
        help=f"订阅状态文件，默认 {DEFAULT_STATE}",
    )
    parser.add_argument(
        "--lease", type=int, default=DEFAULT_LEASE,
        help=f"订阅租期秒数，默认 {DEFAULT_LEASE}（过期自动清理）",
    )
    args = parser.parse_args(argv)

    if not 0 <= args.port <= 65535:
        parser.error("--port 超出有效端口范围")
    if args.lease <= 0:
        parser.error("--lease 必须为正数")
    try:
        hub = Hub(Path(args.state), lease_seconds=args.lease)
        server = HubServer((args.bind, args.port), make_handler(hub))
    except (OSError, ValueError) as e:
        print(f"[hub] 启动失败：{e}", file=sys.stderr)
        return 1

    subs = hub.snapshot()
    _log(f"WebSub hub 监听 {server.origin}/（状态文件 {args.state}）")
    _log(f"已加载 {sum(len(v) for v in subs.values())} 个订阅，覆盖 {len(subs)} 个 feed")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        _log("收到停止信号，退出")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
