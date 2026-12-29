"""WebSub 发布端：内容更新后通知 hub。

我们是 publisher（发布端），只做两件事：

1. 在 RSS 里声明 hub 地址（`<atom:link rel="hub">`，见 feed.py）；
2. 内容有更新时向 hub 发一个 publish 通知，hub 再来抓 feed 并推给所有订阅者
   （FreshRSS 等阅读器）。

要不要配 hub 是可选功能，`hub_url` 留空就等于关掉。

⚠️ hub 必须**能自己抓到 feed**：它收到通知后会去 fetch feed URL 来取内容。
所以 feed 的订阅地址对 hub 要可达 —— 公共 hub 意味着 feed 得能从公网访问，
自建 hub 才可能走内网/tailnet。详见 README 的「WebSub」一节。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from . import hub
from .atomic import atomic_write_text, file_version
from .store import publication_lock


class WebSubError(Exception):
    pass


def ping(hub_url: str, feed_url: str, timeout: float = 15.0) -> int:
    """通知 hub：feed_url 有更新。返回 hub 的 HTTP 状态码（正常情况下是 2xx）。

    WebSub 规范里发布端的通知就是一次 form 表单 POST：
    `hub.mode=publish` + `hub.url=<feed 地址>`。hub 收到后返回 204 No Content
    居多，也有返回 202 / 200 的实现。
    """
    body = urllib.parse.urlencode(
        [("hub.mode", "publish"), ("hub.url", feed_url)]
    ).encode("utf-8")
    try:
        # 与 Hub 共用直连和重定向规则，防止 POST 被改成 GET 后误认登录页 200。
        headers = {"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "local_rss"}
        with hub._request(hub_url, data=body, method="POST", headers=headers, timeout=timeout) as resp:
            if not 200 <= resp.status < 300:
                raise WebSubError(f"hub 返回 HTTP {resp.status}")
            return resp.status
    except urllib.error.HTTPError as e:
        e.close()
        raise WebSubError(f"hub 返回 HTTP {e.code} {e.reason}") from e
    except urllib.error.URLError as e:
        raise WebSubError(f"连不上 hub：{e.reason}") from e
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise WebSubError(f"通知 hub 失败：{e}") from e


@dataclass(frozen=True)
class _Receipts:
    version: tuple[int, ...]
    checked: float
    expires: float
    live: dict[str, str | None]


_receipts: _Receipts | None = None
_receipts_lock = threading.Lock()


def _read_receipts(hub_state: dict, version: tuple[int, ...], now: float) -> _Receipts:
    if hub_state == {}:
        return _Receipts(version, now, math.inf, {})
    if not isinstance(hub_state, dict) or not isinstance(hub_state.get("subscriptions"), dict):
        raise ValueError("缺少有效的 subscriptions")
    digests = hub_state.get("digests", {})
    if not isinstance(digests, dict) or not all(isinstance(d, str) for d in digests.values()):
        raise ValueError("digests 格式错误")
    live = {}
    expires = math.inf
    for topic, subs in hub_state["subscriptions"].items():
        if not isinstance(subs, list):
            raise ValueError("订阅列表格式错误")
        current = set()
        for sub in subs:
            if (not isinstance(sub, dict) or type(sub.get("lease_end")) not in (float, int)
                    or not math.isfinite(sub["lease_end"])
                    or not isinstance(sub.get("digest", ""), str)):
                raise ValueError("订阅租期或摘要格式错误")
            if sub["lease_end"] > now:
                # 旧 Hub 只有汇总摘要。新格式中，刚过期的订阅未必已从磁盘移除。
                current.add(sub.get("digest", digests.get(topic)))
                expires = min(expires, sub["lease_end"])
        if current:
            live[topic] = current.pop() if len(current) == 1 else None
    return _Receipts(version, now, expires, live)


def live_digests(state: Path, *, strict: bool = False) -> dict[str, str | None]:
    """返回当前有订阅者的 topic。缺少摘要表示本地 Hub 还未完成投递。"""
    global _receipts
    try:
        with _receipts_lock:
            version = file_version(state.stat())
            now = time.time()
            # 每个源都要查回执。只复用汇总结果，租期到达、时钟回拨或文件更新即失效。
            if (_receipts is None or _receipts.version != version
                    or not _receipts.checked <= now < _receipts.expires):
                with state.open(encoding="utf-8") as stream:
                    # stat 和 open 之间也可能发布了新文件，记录真正读到的版本。
                    version = file_version(os.fstat(stream.fileno()))
                    _receipts = _read_receipts(json.load(stream), version, now)
            return _receipts.live.copy()
    except FileNotFoundError:
        return {}  # 使用远端 Hub，或者尚无订阅记录。
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        if strict:
            raise ValueError("本地 Hub 状态暂不可读") from exc
        return {}


class Delivery:
    """每个源最多保留一个待通知版本。新版本直接替换它，补投不重复发桌面提醒。"""

    def __init__(self, state_dir: Path, feed_id: str, topic: str):
        self.path = state_dir / ".pending" / f"{feed_id}.websub"
        self.state_path = state_dir / f"{feed_id}.json"
        self.hub_state = state_dir / "hub.json"
        self.feed_id = feed_id
        self.topic = topic

    def remember(self, digest: str) -> None:
        try:
            with publication_lock(self.state_path):
                atomic_write_text(self.path, digest, mode=0o600)
        except OSError as exc:
            print(f"[{self.feed_id}] 无法保存 WebSub 重试标记：{exc}", file=sys.stderr)

    def pending(self, output: Path) -> str | None:
        # 手动 --ping 不持有全局刷新锁，不能在新标记已落盘、XML 尚未替换时校正它。
        try:
            if not self.path.exists() and not self.hub_state.exists():
                return None
            with publication_lock(self.state_path):
                return self._pending(output)
        except OSError as exc:
            print(f"[{self.feed_id}] WebSub 暂缓补投：{exc}", file=sys.stderr)
            return None

    def _pending(self, output: Path) -> str | None:
        live = live_digests(self.hub_state)
        try:
            digest = self.path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            # 首次订阅的推送或写标记失败时，也可凭本地 Hub 的确认记录补投。
            if self.topic not in live or not output.exists():
                return None
            digest = None
        except UnicodeDecodeError:
            digest = ""  # 标记损坏时仍能用磁盘上的 XML 重建。
        # XML 已提交但重试标记可能因停机而落后。以 Hub 真能取到的版本为准。
        checksum = hashlib.sha256()
        with output.open("rb") as stream:
            while block := stream.read(128 * 1024):
                checksum.update(block)
        actual = checksum.hexdigest()
        if live.get(self.topic) == actual:
            if digest is not None:
                self.path.unlink(missing_ok=True)
            return None
        if actual != digest:
            self.remember(actual)
        return actual

    def accepted(self, digest: str) -> None:
        # 远端 Hub 只能确认 HTTP 接收。本地还有活跃订阅时可在下一轮核对实际投递。
        try:
            live = live_digests(self.hub_state, strict=True)
        except ValueError as exc:
            print(f"[{self.feed_id}] {exc}，保留重试标记", file=sys.stderr)
            return
        if self.topic not in live or live[self.topic] == digest:
            self._clear(digest)

    def _clear(self, digest: str) -> None:
        try:
            with publication_lock(self.state_path):
                if self.path.read_text(encoding="ascii").strip() == digest:
                    self.path.unlink()
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            print(f"[{self.feed_id}] WebSub 重试标记清理失败：{exc}", file=sys.stderr)
