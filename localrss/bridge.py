"""Kimi WebBridge 客户端。

所有抓取都在用户真实的浏览器里执行（通过本地 daemon 控制），
因此可以直接复用登录态，并且不受跨域以外的限制。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

DEFAULT_URL = "http://127.0.0.1:10086/command"
#: 默认自动打开的浏览器（macOS 应用名），见 check_bridge
DEFAULT_BROWSER = "Google Chrome"
#: 开完浏览器后等扩展连上的上限（秒）
CONNECT_TIMEOUT_S = 30
# 探活和清理都只需和本地 daemon 通信，不应沿用网站抓取的 120 秒超时。
_PROBE_TIMEOUT_S = 5
_STARTUP_LOCKS = WeakValueDictionary()
_STARTUP_GUARD = threading.Lock()


def same_page(a: str, b: str) -> bool:
    """两个 URL 是不是同一个页面（同站点 + 同路径；query/hash/结尾斜杠忽略）。"""
    try:
        pa, pb = urlsplit(a or ""), urlsplit(b or "")
    except ValueError:
        return False
    if not pa.netloc or pa.netloc != pb.netloc:
        return False
    return pa.path.rstrip("/") == pb.path.rstrip("/")


def _error_detail(e: urllib.error.HTTPError) -> str:
    """从 daemon 的错误响应里取出那句话（形如 {"error": {"message": …}}）。"""
    try:
        body = json.loads(e.read().decode("utf-8", "replace"))
    except (OSError, HTTPException, ValueError, RecursionError):
        return f"HTTP {e.code}"
    error = body.get("error") if isinstance(body, dict) else None
    message = error.get("message") if isinstance(error, dict) else error
    return message if isinstance(message, str) and message else f"HTTP {e.code}"


class BridgeError(RuntimeError):
    """WebBridge 调用失败。"""


class StopRequested(RuntimeError):
    """收到停止信号，且此刻不在 WebBridge 调用中途 —— 可以安全地中断。

    由 Bridge 在「下一次调用开工之前」抛出，见 Bridge.try_call。
    """


class Bridge:
    def __init__(
        self,
        url: str = DEFAULT_URL,
        session: str = "local-rss",
        timeout: int = 120,
        browser: str = "",
        stop=None,
    ):
        self.url = url
        self.session = session
        self.timeout = timeout
        #: 浏览器没窗口（扩展掉线）时自动打开的应用名，空字符串 = 不自动开
        self.browser = browser
        #: 返回 True = 该收工了（定时任务收到 SIGINT/SIGTERM 时置位）。
        #: 只在调用**开工前**检查它，这样已经发出去的调用能正常收尾，见 try_call。
        self.stop = stop
        self._local = threading.local()

    @property
    def cleaning(self) -> bool:
        """只允许执行收尾的线程忽略停止标志，不能让其他线程趁机新开标签页。"""
        return getattr(self._local, "cleaning", False)

    @cleaning.setter
    def cleaning(self, value: bool) -> None:
        self._local.cleaning = value

    # ---------- 底层调用 ----------

    def _check_stop(self) -> None:
        if self.stop is not None and self.stop():
            raise StopRequested()

    def try_call(self, action: str, args: dict | None = None, *,
                 timeout: float | None = None) -> dict | None:
        """daemon 回报 ok=false 时返回 None；通信或协议错误抛 BridgeError。"""
        # 停止信号只在**调用与调用之间**生效：已经发出去的调用必须等它回来。
        # 半路把调用丢下不管的话，浏览器那边照样会把标签页开出来，但 daemon
        # 没把它记进 session —— 之后 close_session 永远够不着，就成了手动才能
        # 关掉的残留页面（复现过程见 README「标签页清理」）。
        if not self.cleaning:
            self._check_stop()
        payload = json.dumps(
            {"action": action, "args": args or {}, "session": self.session}
        ).encode("utf-8")
        timeout = self.timeout if timeout is None else min(self.timeout, timeout)
        try:
            req = urllib.request.Request(
                self.url, data=payload, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                try:
                    body = json.load(resp)
                except (ValueError, RecursionError) as e:
                    raise BridgeError(f"WebBridge 返回无效 JSON: {action} —— {e}") from e
        except urllib.error.HTTPError as e:
            # daemon 用 HTTP 状态码表达错误，body 里仍是 {"ok": false, "error": {…}}
            # （比如 session 里一个标签页都还没有时，evaluate 回的就是 502，说的是
            # 「has no tab — navigate or find_tab first」）。当成「连不上 daemon」
            # 会把人带偏，所以把 body 里那句话取出来。
            with e:
                detail = _error_detail(e)
            raise BridgeError(f"WebBridge 调用失败: {action} —— {detail}") from e
        except (OSError, HTTPException, ValueError) as e:
            raise BridgeError(f"无法连接 WebBridge daemon ({self.url}): {e}") from e

        # find_tab 的 None 会触发新开标签页，不能把损坏的响应当作「没找到」。
        if not isinstance(body, dict) or not isinstance(body.get("ok"), bool):
            raise BridgeError(f"WebBridge 返回格式异常: {action}")
        if not body["ok"]:
            return None
        data = body.get("data")
        if data is not None and not isinstance(data, dict):
            raise BridgeError(f"WebBridge 返回 data 格式异常: {action}")
        return data or {}

    def call(self, action: str, args: dict | None = None) -> dict:
        data = self.try_call(action, args)
        if data is None:
            raise BridgeError(f"WebBridge 调用失败: {action}")
        return data

    # ---------- 常用动作 ----------

    def _try_list_tabs(self, timeout: float = _PROBE_TIMEOUT_S) -> list[dict] | None:
        """区分空 session 和读取失败，避免回读时误报清理成功。"""
        data = self.try_call("list_tabs", timeout=timeout)
        if data is None:
            return None
        tabs = data.get("tabs")
        if tabs is None:
            return []
        if not isinstance(tabs, list) or not all(isinstance(tab, dict) for tab in tabs):
            raise BridgeError("WebBridge 返回的标签页列表格式异常")
        return tabs

    def ping(self, *, timeout: float = _PROBE_TIMEOUT_S) -> bool:
        """daemon 可用**且**扩展连着。"""
        try:
            return self._try_list_tabs(timeout) is not None
        except BridgeError:
            return False

    def daemon_status(self, *, timeout: float = _PROBE_TIMEOUT_S) -> dict | None:
        """daemon 的 /status（含 extension_connected）；连不上或不是这个 daemon 时返回 None。"""
        url = self.url.rsplit("/", 1)[0] + "/status"
        try:
            with urllib.request.urlopen(url, timeout=min(self.timeout, timeout)) as resp:
                data = json.load(resp)
                return data if isinstance(data, dict) else None
        except urllib.error.HTTPError as e:
            e.close()
            return None
        except (OSError, HTTPException, ValueError, RecursionError):
            return None

    def open_browser(self, app: str) -> bool:
        """在后台打开浏览器窗口（macOS 的 `open -g -a`），返回是否成功。

        浏览器进程在「最后一个窗口被关掉」之后还会留在后台，但扩展的连接跟着
        窗口一起没了、且不会自己重连 —— 开个窗口是让它回来的唯一办法。
        浏览器根本没在跑时，这一下也会把它启动起来。
        """
        try:
            proc = subprocess.run(
                ["open", "-g", "-a", app], capture_output=True, text=True, errors="replace",
                stdin=subprocess.DEVNULL, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as e:
            print(f"打开浏览器 {app!r} 失败：{e}", file=sys.stderr)
            return False
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip() or f"退出码 {proc.returncode}"
            print(f"打开浏览器 {app!r} 失败：{detail}", file=sys.stderr)
            return False
        return True

    def ensure_tab(self, url: str, group_title: str | None = None) -> None:
        """确保当前标签页是 url；本 session 已有该标签页则复用，否则新开。

        single-tab 类工具（evaluate/snapshot/...）都作用于“当前标签页”，
        所以每次在某个站点上执行 JS 前都必须先把标签页切过去。

        注意 find_tab 是**按站点**匹配的（官方文档：`kimi.com` 也能命中
        `www.kimi.com`，路径直接忽略），所以「命中」不等于当前标签页就在 url 上：
        同一个站点的别的页面（上一个源留下的、上一轮遗留的）也算命中，这时必须
        自己导航过去。不导航的话后面所有 evaluate 都落在那一页上 —— 跨站时 fetch
        带不上登录 cookie（接口只会回一句含糊的「参数异常」，见 providers/zhihu.py
        的 PAGE_CHECK_JS），同站时抓到的是别的页面的数据。
        """
        data = self.try_call("find_tab", {"url": url})
        args: dict = {"url": url}
        if group_title:
            args["group_title"] = group_title
        if data is None:
            # 本 session 里根本没有这个站点的标签页：新开一个，不动用户自己的页面
            print(f"    [标签页] 新开 {url}", file=sys.stderr)
            args["newTab"] = True
            self.call("navigate", args)
            return
        current = str(data.get("url") or "")
        if same_page(current, url):
            return
        print(f"    [标签页] 从同站的 {current} 导航到 {url}", file=sys.stderr)
        self.call("navigate", args)

    def evaluate(self, code: str):
        """在当前标签页执行 JS，返回其结果。"""
        data = self.call("evaluate", {"code": code})
        return data.get("value")

    def session_tabs(self) -> list[dict]:
        """本 session 登记着的标签页；还没开过就是空列表。"""
        return self._try_list_tabs() or []

    def current_page(self) -> dict:
        """当前标签页的 location（href + hostname）。

        本 session 里一个标签页都还没有时返回空 dict：daemon 对空的 session 跑
        evaluate 会直接报错（`session "…" has no tab — navigate or find_tab first`，
        HTTP 502），而不是回个空结果 —— 所以先问一下 list_tabs，别拿它当「页面不对」。
        """
        if not self.session_tabs():
            return {}
        return self.evaluate("({href: location.href, host: location.hostname})") or {}

    def fetch_json(self, url: str, timeout_ms: int = 45000) -> dict:
        """在页面里 fetch 一个 JSON 接口（带 cookie）。"""
        # fetch 只等响应头。读取正文同样可能卡住，失败路径也要回收定时器。
        code = f"""
        (async () => {{
            let timer;
            try {{
                const controller = new AbortController();
                timer = setTimeout(() => controller.abort(), {int(timeout_ms)});
                const r = await fetch({json.dumps(url)}, {{ credentials: 'include', signal: controller.signal }});
                const text = await r.text();
                let body = null;
                try {{ body = JSON.parse(text); }} catch (e) {{ body = null; }}
                return {{ ok: r.ok, status: r.status, body: body, text: body ? '' : text.slice(0, 300) }};
            }} catch (e) {{
                return {{ ok: false, error: String(e) }};
            }} finally {{
                clearTimeout(timer);
            }}
        }})()
        """
        return self.evaluate(code) or {"ok": False, "error": "空返回"}

    def close_session(
        self, verify_attempts: int = 3, delay_s: float = 2.0
    ) -> tuple[int, list[dict]]:
        """关掉本 session 打开的全部标签页（不影响用户自己的标签），并回读确认。

        返回 (关掉的数量, 回读时还挂着的标签页)。daemon 不在线时静默跳过，返回 (0, [])。

        收尾专用，比「关一次就走」多做两件事：
          * 置上 cleaning，让收尾期间的调用不受停止信号影响；
          * 关完用 list_tabs 回读，还有剩的就隔 delay_s 再来一遍 —— 刚被打断的
            那次调用可能才刚落进 session。注意 daemon 这个接口看不见**没记进
            session 的孤儿标签页**，那种只能手动关。
        """
        closed = 0
        left: list[dict] = []
        previous = self.cleaning
        self.cleaning = True
        try:
            for attempt in range(1, verify_attempts + 1):
                data = self.try_call("close_session", timeout=_PROBE_TIMEOUT_S)
                try:
                    closed += int((data or {}).get("closed") or 0)
                except (ValueError, TypeError, OverflowError):
                    pass  # 计数异常时仍需回读并清理剩余标签页。
                tabs = self._try_list_tabs()
                if tabs is None:
                    break
                left = tabs
                if not left or attempt == verify_attempts:
                    break
                time.sleep(delay_s)
        except BridgeError:
            pass
        finally:
            self.cleaning = previous
        return closed, left


def _wait_for(bridge: Bridge, probe, timeout_s: float, interval_s: float) -> bool:
    """第一次立即探测。后续请求及轮询间隔均以剩余时间为限。"""
    deadline = time.monotonic() + timeout_s
    while True:
        bridge._check_stop()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        ready = probe(timeout=min(_PROBE_TIMEOUT_S, remaining))
        bridge._check_stop()
        if ready:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(interval_s, remaining))


def _start_daemon(bridge: Bridge, binary: str) -> None:
    """仅 run.sh 提供启动命令。子进程不能继承刷新锁或输出管道。"""
    print("WebBridge daemon 未运行，正在启动...", file=sys.stderr)
    try:
        subprocess.run([binary, "start"], close_fds=True, timeout=15, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BridgeError(f"启动 WebBridge daemon 失败：{e}") from e

    # 同时有其他程序启动 daemon 时，start 可能非零，以实际服务状态为准。
    def running(timeout: float) -> bool:
        return bridge.daemon_status(timeout=timeout) is not None

    if not _wait_for(bridge, running, 15, 0.25):
        raise BridgeError(f"启动后仍连不上 WebBridge daemon ({bridge.url})")


def check_bridge(bridge: Bridge) -> None:
    """确保 WebBridge 可用；浏览器没窗口（扩展掉线）时先自己开一个。

    扩展的连接是随浏览器「最后一个窗口」一起消失的：macOS 上关掉全部窗口后
    浏览器进程还在后台跑，`kimi-webbridge status` 也照旧说 running，但每个调用
    都会回 "no extension connected" —— 定时任务最容易踩这个，没人手动开窗口的话
    那一轮就白跑了。所以这里补一步：打开窗口，再等扩展自己连回来。
    """
    # 同一 daemon 只允许一个 session 做启动/开窗口。不同地址和实际抓取互不等待。
    with _STARTUP_GUARD:
        lock = _STARTUP_LOCKS.setdefault(bridge.url, threading.Lock())
    while not lock.acquire(timeout=0.1):
        bridge._check_stop()
    try:
        _ensure_ready(bridge)
    finally:
        lock.release()


def _ensure_ready(bridge: Bridge) -> None:
    if bridge.ping():
        return

    bridge._check_stop()
    status = bridge.daemon_status()
    bridge._check_stop()
    binary = os.environ.get("LOCAL_RSS_WEBBRIDGE_BIN")
    if status is None and binary:
        _start_daemon(bridge, binary)
        if bridge.ping():
            return
    elif status is None:
        raise BridgeError(
            f"连不上 Kimi WebBridge daemon ({bridge.url})。请先启动它：\n"
            "  ~/.kimi-webbridge/bin/kimi-webbridge start\n"
            "详情见 https://www.kimi.com/products/kimi-webbridge"
        )
    elif status.get("extension_connected") is True and bridge.ping():
        # 首次探测可能只是一次超时，或扩展恰好已经重新连上。
        return

    # daemon 在，那就是扩展没连上：多半是浏览器没窗口
    hint = "浏览器扩展未连接"
    if bridge.browser:
        bridge._check_stop()
        print(f"浏览器扩展未连接，打开 {bridge.browser} ...", file=sys.stderr)
        if bridge.open_browser(bridge.browser):
            if _wait_for(bridge, bridge.ping, CONNECT_TIMEOUT_S, 1):
                print("浏览器扩展已连接，继续。", file=sys.stderr)
                return
            hint = f"打开 {bridge.browser} 后等了 {CONNECT_TIMEOUT_S} 秒，扩展仍未连接"
        else:
            hint = f"打开 {bridge.browser} 失败"

    raise BridgeError(
        f"Kimi WebBridge 未就绪：{hint}。请确认：\n"
        "  1. daemon 已启动（~/.kimi-webbridge/bin/kimi-webbridge start）\n"
        "  2. 浏览器已打开且 Kimi Browser Extension 已连接\n"
        "     （浏览器没窗口时扩展会掉线；config.yaml 的 bridge.browser 配成\n"
        "      浏览器应用名就会自动开窗口，留空则不自动开）\n"
        "详情见 https://www.kimi.com/products/kimi-webbridge"
    )
