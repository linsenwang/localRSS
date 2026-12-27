"""每个源一份本地状态文件（JSON），用于去重和滚动的 RSS 窗口。

除了条目本身，还存一份**跨窗口的正文指纹表**（`seen_content`）：
条目会被 `history` 裁掉，这份表不会。用它去重的理由是「这条正文已经发出去过」，
不能随着条目滚出窗口就忘掉 —— 详见 providers/zhihu.py 的 `_dedupe_by_content`。
Store 只负责读写这份表，谁往里登记、怎么用由 provider 决定。
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path

from .models import Item, sort_key


class Store:
    def __init__(self, path: Path, history: int = 300):
        self.path = Path(path)
        self.history = max(1, int(history))
        #: 跨窗口的正文指纹表 {指纹: "首次发布时间|发布它的条目 id"}，见 set_seen_content
        self._seen: dict[str, str] = {}
        self._seen_loaded = False

    def _read_payload(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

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
        self._seen = dict(seen or {})
        self._seen_loaded = True

    def load(self) -> list[Item]:
        data = self._read_payload()
        self._seen = dict(data.get("seen_content") or {})
        self._seen_loaded = True
        return [Item.from_dict(d) for d in data.get("items", [])]

    def known_ids(self) -> set[str]:
        return {i.id for i in self.load()}

    def merge(self, new_items: list[Item]) -> tuple[list[Item], int]:
        """保留直接合并并保存的接口。"""
        items, added = self.merge_items(self.load(), new_items)
        self.save(items)
        return items, added

    def merge_items(self, before: list[Item], new_items: list[Item], *,
                    trim_history=None) -> tuple[list[Item], int]:
        """复用本轮快照，后处理完成后再保存。隔离可变字段以保留归档原文。"""
        existing = {i.id: i for i in deepcopy(before)}
        added = 0
        for item in new_items:
            if not item.id:
                continue
            old = existing.get(item.id)
            if old is None:
                added += 1
            else:
                # 老条目的 extra 里有我们**后处理攒下的状态**（全文标记、
                # content_locked、去重指纹、合集成员表…），而抓取侧给的新条目只有
                # type/verb/updated 这几个。必须并回来：条目的 id 只要还挂在接口上
                # （知乎动态、B 站动态都这样），它每轮都会被当成「新条目」重抓一次，
                # 不并的话这些标记就一轮一轮地丢 —— 比如知乎那条「没有页面选择器」
                # 的残条会每轮重新判定、重打一次日志；扣住没发的条目也会忘记自己
                # 扣过，放出来时没人通知 hub。
                old_locked = bool(old.extra.get("content_locked"))
                new_locked = bool(item.extra.get("content_locked"))
                item.extra = {**old.extra, **item.extra}
                if old_locked and not new_locked:
                    # 老条目的 content 是花代价抓来的（比如知乎全文），
                    # 别让本次重新渲染出来的裸摘要把它覆盖回去。
                    item.content = old.content
            existing[item.id] = item

        items = sorted(existing.values(), key=sort_key, reverse=True)
        window = trim_history(items, self.history) if trim_history else items[:self.history]
        return window, added

    def save(self, items: list[Item]) -> None:
        self._ensure_seen()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated": datetime.now().isoformat(timespec="seconds"),
            # 跨窗口去重用的正文指纹：条目会被 history 裁掉，这份表不会被裁
            "seen_content": self._seen,
            "items": [i.to_dict() for i in items],
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp.replace(self.path)
