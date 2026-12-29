"""RSS 2.0 生成。"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from email.utils import format_datetime
from io import BytesIO
from pathlib import Path
from typing import BinaryIO
from xml.sax.saxutils import escape, quoteattr

from .atomic import atomic_write_bytes
from .models import Item

# XML 1.0 只允许这些字符：\t \n \r、#x20-#xD7FF、#xE000-#xFFFD、#x10000-#x10FFFF。
# 抓来的正文里偶尔混着 \x0b 之类的控制字符（B 站动态里就有），解析器会直接报错。
_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(text: str) -> str:
    return _INVALID_XML.sub("", text or "")


def _esc(text: str) -> str:
    return escape(_xml_text(text))


def _item_description(text: str) -> str:
    # CDATA 里不能出现 "]]>"，拆开拼接即可
    content = _xml_text(text).replace("]]>", "]]]]><![CDATA[>")
    return f"<description><![CDATA[{content}]]></description>" if content else ""


def _rfc822(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    try:
        if dt.tzinfo is None:
            dt = dt.astimezone()  # 视作本地时间
        return format_datetime(dt)
    except (ValueError, OSError, OverflowError):
        # 极端日期可能能解析，却超出系统时区转换范围。pubDate 是可选字段。
        return None


def _stable_header(header: bytes | bytearray) -> bytes:
    """忽略构建时间和知乎同一头像轮换的 CDN 域名。正文仍逐字节比较。"""
    header = re.sub(rb"<lastBuildDate>[^<]*</lastBuildDate>", b"", header, count=1)
    return re.sub(rb"(<image>\n<url>https://)pic[0-9ax]+\.zhimg\.com/",
                  rb"\1pic.zhimg.com/", header, count=1)


def _same_content(previous: BinaryIO, data: bytes) -> bool:
    """只缓存旧文件的频道头。含全文的大订阅逐块对比，避免复制两份正文。"""
    offset = data.find(b"<item>")
    header = bytearray()
    for line in previous:
        start = line.find(b"<item>")
        if start >= 0:
            header.extend(line[:start])
            block = line[start:]
            break
        header.extend(line)
    else:
        # 没有任何条目时，整个文件都是频道头。
        return offset < 0 and _stable_header(header) == _stable_header(data)

    if offset < 0 or _stable_header(header) != _stable_header(data[:offset]):
        return False
    while block:
        if not data.startswith(block, offset):
            return False
        offset += len(block)
        block = previous.read(32 * 1024)
    return offset == len(data)


def write_if_changed(
    path: Path, rss: str | bytes, *, before_replace: Callable[[], None] | None = None,
) -> bool:
    """只有订阅内容发生变化时才原子替换，保留未变化文件的 Last-Modified。"""
    data = rss.encode("utf-8") if isinstance(rss, str) else rss
    try:
        with path.open("rb") as previous:
            if _same_content(previous, data):
                return False
    except FileNotFoundError:
        pass
    atomic_write_bytes(path, data, before_replace=before_replace)
    return True


def publication_date(item: Item) -> datetime | None:
    """静默更新沿用首次对外展示的时间，避免旧文在阅读器里重新置顶。"""
    cached = item.extra.get("rss_pubdate")
    if cached:
        try:
            return datetime.fromisoformat(cached)
        except (TypeError, ValueError):
            # 单条历史记录里的日期损坏时，沿用普通条目的选时规则。
            pass
    return _updated_at(item) or item.published


def _updated_at(item: Item) -> datetime | None:
    """条目内容的最后编辑时间（provider 塞在 `extra.updated` 的 unix 时间戳）。

    只有比发布时间**晚**才算数：回答被编辑过之后又被赞同/收藏，那条动态的时间比
    编辑时间还晚（先编辑、后点赞），pubDate 用编辑时间会往回跳，所以那种情况返回
    None，让调用方退回 `item.published`。没编辑过时两者相等，同样返回 None。

    目前只有知乎会填这个字段，别的站点没有，取到 None。
    """
    ts = item.extra.get("updated") if isinstance(item.extra, dict) else None
    if not ts:
        return None
    try:
        ts = int(ts)
        if item.published and ts <= int(item.published.timestamp()):
            return None
        return datetime.fromtimestamp(ts).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def build_rss(
    title: str,
    link: str,
    description: str = "",
    items: list[Item] | None = None,
    self_url: str = "",
    hub_url: str = "",
    language: str = "zh-CN",
    image_url: str = "",
    *,
    as_bytes: bool = False,
) -> str | bytes:
    """默认返回文本。发布端按条目编码，避免单个表情让整份 XML 使用四字节字符。"""
    data = BytesIO() if as_bytes else None
    out: list[str] = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/">',
        "<channel>",
        f"<title>{_esc(title)}</title>",
        f"<link>{_esc(link)}</link>",
        f"<description>{_esc(description)}</description>",
        f"<language>{_esc(language)}</language>",
        f"<lastBuildDate>{format_datetime(datetime.now().astimezone())}</lastBuildDate>",
        "<generator>local_rss</generator>",
    ]
    if self_url:
        out.append(
            f'<atom:link href={quoteattr(_xml_text(self_url))} rel="self" type="application/rss+xml"/>'
        )
    # WebSub：告诉阅读器「这个 feed 的更新由哪个 hub 转发」。阅读器订阅时会把
    # 自己的回调地址注册到这个 hub，之后我们 ping 一次 hub，它就来抓 feed 并推给订阅者。
    if hub_url:
        out.append(f'<atom:link href={quoteattr(_xml_text(hub_url))} rel="hub"/>')
    # 源图标（NetNewsWire 7.0.5+ 会拿它当 feed 头像）。<title>/<link> 是 RSS 规范
    # 要求必填的，阅读器实际只用 <url>。不写的话阅读器会去抓站点首页找图标，
    # 知乎首页那个抓不到，四个人的源就都成了空白/地球。
    if image_url:
        out.append("<image>")
        out.append(f"<url>{_esc(image_url)}</url>")
        out.append(f"<title>{_esc(title)}</title>")
        out.append(f"<link>{_esc(link)}</link>")
        out.append("</image>")

    guids = set()
    for item in items or []:
        # 去掉不合法的 XML 字符、解析器归一化换行之后，原本不同的版本也可能同名。
        # 不让这个窗口替换最后一份有效的订阅，诊断里也不直接打印私有标识。
        guid = _xml_text(item.rss_guid)
        identity = guid.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not identity or identity in guids:
            raise ValueError(f"RSS 第 {len(guids) + 1} 条的 guid 为空或重复")
        guids.add(identity)
        out.append("<item>")
        item_title = _esc(item.title)
        out.append(f"<title>{item_title if item_title.strip() else '(无标题)'}</title>")
        if item.link:
            out.append(f"<link>{_esc(item.link)}</link>")
        if item.author:
            out.append(f"<dc:creator>{_esc(item.author)}</dc:creator>")
        out.append(f'<guid isPermaLink="false">{escape(guid)}</guid>')
        # 静默编辑保留首次展示时间，其余取发布与编辑时间中较晚者。
        # feed 顺序、history 裁剪和去重仍按 item.published 走，见 models.sort_key。
        published = _rfc822(publication_date(item))
        if published:
            out.append(f"<pubDate>{published}</pubDate>")
        # 正文为空的源（公众号推送只有标题和链接）就不写这个空壳，
        # 免得阅读器里每条都多一行空白。
        if item.content and (body := _item_description(item.content)):
            out.append(body)
        out.append("</item>")
        if data is not None:
            data.write("\n".join(out).encode("utf-8"))
            data.write(b"\n")
            out.clear()

    out.append("</channel>")
    out.append("</rss>\n")
    tail = "\n".join(out)
    if data is not None:
        data.write(tail.encode("utf-8"))
        return data.getvalue()
    return tail
