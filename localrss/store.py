"""每个源一份本地状态文件（JSON），用于去重和滚动的 RSS 窗口。

除了条目本身，还存一份**跨窗口的正文指纹表**（`seen_content`）：
条目会被 `history` 裁掉，这份表不会。用它去重的理由是「这条正文已经发出去过」，
不能随着条目滚出窗口就忘掉 —— 详见 providers/zhihu.py 的 `_dedupe_by_content`。
Store 只负责读写这份表，谁往里登记、怎么用由 provider 决定。
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from io import BytesIO
from pathlib import Path

from .atomic import atomic_write_bytes, file_version
from .models import Item, sort_key

_local = threading.local()


@contextmanager
def publication_lock(state_path: Path):
    """按源串行提交状态、XML 和投递标记。JSON 自身会被替换，锁使用稳定的独立文件。"""
    # 提交时会嵌套调用 save 和 remember，同一线程复用锁避免自锁。
    held = getattr(_local, "held", None)
    if held is None:
        held = _local.held = set()
    key = (os.getpid(), os.path.abspath(state_path))
    if key in held:
        yield
        return
    locks = state_path.parent / ".locks"
    locks.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (locks / state_path.name).open("ab") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        held.add(key)
        try:
            yield
        finally:
            held.remove(key)


def _check_payload(data: object) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("缺少 items 数组")
    ids = set()
    for n, row in enumerate(data["items"]):
        if not Item.valid_record(row):
            raise ValueError(f"items[{n}] 格式不正确")
        if row["id"] in ids:
            raise ValueError(f"items[{n}] 的 id 重复")
        ids.add(row["id"])
    seen = data.get("seen_content", {})
    if not isinstance(seen, dict) or not all(isinstance(v, str) for v in seen.values()):
        raise ValueError("seen_content 指纹表格式不正确")


class Store:
    def __init__(self, path: Path, history: int = 300):
        self.path = Path(path)
        self.history = max(1, int(history))
        #: 跨窗口的正文指纹表 {指纹: "首次发布时间|发布它的条目 id"}，见 set_seen_content
        self._seen: dict[str, str] = {}
        self._seen_loaded = False
        self._version: tuple[int, ...] | None = None

    def _read_payload(self) -> dict:
        try:
            with self.path.open(encoding="utf-8") as stream:
                version = file_version(os.fstat(stream.fileno()))
                data = json.load(stream)
            _check_payload(data)
        except FileNotFoundError:
            self._version = None
            return {}
        except (ValueError, RecursionError) as error:
            # 读不出来时按新源继续，会用本次抓到的一小批条目覆盖历史全文和指纹。
            raise ValueError(f"状态文件 {self.path} 无法解析，请检查或从备份恢复：{error}") from error
        self._version = version
        return data

    def _ensure_seen(self) -> None:
        """保证指纹表这份数据从文件里读过一遍。

        没读过就写盘会把它整份抹掉，所以 save() 之前也得确认一下
        （直接 new 一个 Store 然后 save(items) 的用法不能把表写没了）。
        """
        if not self._seen_loaded:
            self._seen = dict(self._read_payload().get("seen_content") or {})
            self._seen_loaded = True

    def seen_content(self) -> dict[str, str]:
        """跨窗口的正文指纹表（副本）。"""
        self._ensure_seen()
        return dict(self._seen)

    def set_seen_content(self, seen: dict[str, str]) -> None:
        """整份替换指纹表；落盘由 save() 负责。"""
        self._ensure_seen()
        self._seen = dict(seen or {})

    def load(self) -> list[Item]:
        data = self._read_payload()
        self._seen = dict(data.get("seen_content") or {})
        self._seen_loaded = True
        return [Item.from_dict(d) for d in data.get("items", [])]

    def known_ids(self) -> set[str]:
        return {i.id for i in self.load()}

    def merge(self, new_items: list[Item]) -> tuple[list[Item], int]:
        """保留直接合并并保存的接口。"""
        with publication_lock(self.path):
            items, added = self.merge_items(self.load(), new_items)
            self._commit(self._serialize(items))
        return items, added

    @staticmethod
    def merge_version(old: Item, item: Item) -> Item:
        """把已存的全文和后处理标记带入新版本，归档和窗口内条目走相同规则。"""
        # 老条目的 extra 里有我们**后处理攒下的状态**（全文标记、
        # content_locked、去重指纹、合集成员表…），而抓取侧给的新条目只有
        # type/verb/updated 这几个。必须并回来：条目的 id 只要还挂在接口上
        # （知乎动态、B 站动态都这样），它每轮都会被当成「新条目」重抓一次，
        # 不并的话这些标记就一轮一轮地丢 —— 比如知乎那条「没有页面选择器」
        # 的残条会每轮重新判定、重打一次日志；扣住没发的条目也会忘记自己
        # 扣过，放出来时没人通知 hub。
        old_locked = bool(old.extra.get("content_locked"))
        new_locked = bool(item.extra.get("content_locked"))
        item = replace(item, extra={**old.extra, **item.extra})
        if old_locked and not new_locked:
            # 老条目的 content 是花代价抓来的（比如知乎全文），
            # 别让本次重新渲染出来的裸摘要把它覆盖回去。
            item.content = old.content
            item.extra["content_locked"] = True
        return item

    def merge_items(self, before: list[Item], new_items: list[Item], *,
                    trim_history=None) -> tuple[list[Item], int]:
        """复用本轮快照，后处理完成后再保存。隔离可变字段以保留归档原文。"""
        existing = {i.id: i for i in before}
        added = 0
        for item in new_items:
            if not item.id:
                continue
            old = existing.get(item.id)
            if old is None:
                added += 1
            else:
                item = self.merge_version(old, item)
            existing[item.id] = item

        items = sorted(existing.values(), key=sort_key, reverse=True)
        if trim_history is None:
            items = items[:self.history]
        # 字符串和 datetime 都不可变，只有 extra（含嵌套的合集成员等）需要深拷贝。
        # 自定义 trim_history 也可能原地改标记，所以必须在调用它之前隔离。
        window = [item.detached() for item in items]
        if trim_history is not None:
            window = trim_history(window, self.history)
        return window, added

    def _serialize(self, items: list[Item]) -> bytes:
        payload = {
            "updated": datetime.now().isoformat(timespec="seconds"),
            # 跨窗口去重用的正文指纹：条目会被 history 裁掉，这份表不会被裁
            "seen_content": self._seen,
            "items": [i.to_dict() for i in items],
        }
        _check_payload(payload)
        # 沿用原来的 JSON 结构。每篇全文单独编码，避免一处表情扩大整份文件的字符宽度。
        encode = json.JSONEncoder(ensure_ascii=False).encode
        data = BytesIO()
        data.write(b'{\n  "updated": ')
        data.write(encode(payload["updated"]).encode("utf-8"))
        data.write(b',\n  "seen_content": ')
        data.write(encode(payload["seen_content"]).encode("utf-8"))
        data.write(b',\n  "items": [')
        for index, row in enumerate(payload["items"]):
            data.write(b",\n    " if index else b"\n    ")
            data.write(encode(row).encode("utf-8"))
        data.write(b"\n  ]\n}\n")
        return data.getvalue()

    @contextmanager
    def publication(self):
        """提交期间锁住同源写者。即使本轮状态未变，旧快照也不能覆盖更新的 XML。"""
        with publication_lock(self.path):
            self._ensure_seen()
            self._check_version()
            yield

    def _check_version(self) -> None:
        try:
            current = file_version(self.path.stat())
        except FileNotFoundError:
            current = None
        if current != self._version:
            raise RuntimeError(f"状态文件 {self.path} 已被其他进程更新，跳过本次覆盖，请重试")

    def _commit(self, data: bytes) -> None:
        self._check_version()
        atomic_write_bytes(self.path, data, mode=0o600)
        self._version = file_version(self.path.stat())

    def save(self, items: list[Item]) -> None:
        self._ensure_seen()
        data = self._serialize(items)
        with publication_lock(self.path):
            self._commit(data)
