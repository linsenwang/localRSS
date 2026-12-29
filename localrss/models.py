"""统一的条目数据结构，所有 provider 都产出 Item。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone

_ATOMIC = frozenset((str, int, float, bool, type(None)))


def _copy_metadata(value):
    """状态元数据是 JSON 树，只复制容器。兼容 provider 在保存前使用的临时对象。"""
    kind = type(value)
    if kind in _ATOMIC:
        return value
    if kind is dict:
        return {key: _copy_metadata(child) for key, child in value.items()}
    if kind is list:
        return [_copy_metadata(child) for child in value]
    return deepcopy(value)


@dataclass
class Item:
    """一条动态，字段与具体站点无关。"""

    id: str  # 稳定唯一 ID（用于去重）
    title: str = ""
    link: str = ""
    author: str = ""
    published: datetime | None = None
    content: str = ""  # RSS description，允许内嵌 HTML
    extra: dict = field(default_factory=dict)

    def detached(self) -> "Item":
        """隔离后处理使用的版本，避免集合改写、全文补全等操作修改原始快照。"""
        return Item(self.id, self.title, self.link, self.author, self.published,
                    self.content, _copy_metadata(self.extra))

    @property
    def rss_guid(self) -> str:
        """对外发布的稳定标识；抓取和归档仍然使用各版本自己的 id。"""
        guid = self.extra.get("rss_guid")
        return guid if isinstance(guid, str) and guid.strip() else self.id

    @property
    def pending_scans(self) -> int:
        """还没接上旧记录的分页数。窗口中已没有条目的通知分类会借用首条记录保存进度。"""
        pending = self.extra.get("pending_entries")
        count = sum(bool(gap) for gap in pending.values()) if isinstance(pending, dict) else 0
        return count + bool(self.extra.get("scan_gap"))

    def to_dict(self) -> dict:
        d = {
            "id": self.id,
            "title": self.title,
            "link": self.link,
            "author": self.author,
            "content": self.content,
            "extra": self.extra,
        }
        d["published"] = self.published.isoformat() if self.published else None
        return d

    @staticmethod
    def valid_record(d: object) -> bool:
        """校验持久化字段的类型。旧条目可以没有可选字段，extra 内部由各源解释。"""
        if not isinstance(d, dict) or not isinstance(d.get("id"), str) or not d["id"].strip():
            return False
        for key in ("title", "link", "author", "content", "published"):
            field_value = d.get(key)
            if field_value is not None and not isinstance(field_value, str):
                return False
        return d.get("extra") is None or isinstance(d["extra"], dict)

    @staticmethod
    def published_from_dict(d: dict) -> datetime | None:
        """归档统计只需取时间，可跳过构造完整条目。"""
        raw = d.get("published")
        if isinstance(raw, str) and raw:
            try:
                return datetime.fromisoformat(raw)
            except ValueError:
                pass
        return None

    @classmethod
    def from_dict(cls, d: dict) -> "Item":
        return cls(
            id=d.get("id", ""),
            title=d.get("title") or "",
            link=d.get("link") or "",
            author=d.get("author") or "",
            published=cls.published_from_dict(d),
            content=d.get("content") or "",
            extra=d.get("extra") or {},
        )


def sort_key(item: Item) -> float:
    """按发布时间倒序排序用的键；没有时间的排到最后。"""
    return published_key(item.published)


def published_key(dt: datetime | None) -> float:
    if dt is None:
        return float("-inf")
    try:
        # B 站和知乎用 fromtimestamp 存下本地时间，与 RSS 的 pubDate 按同一时区解释。
        return dt.timestamp()
    except (ValueError, OverflowError, OSError):
        # 极端年份可能超出平台本地时间范围，仍需保证窗口能排序、归档能读取。
        return dt.replace(tzinfo=timezone.utc).timestamp()
