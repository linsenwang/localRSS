"""RSS 2.0 生成。"""

from __future__ import annotations

import re
from datetime import datetime
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

from .models import Item

# XML 1.0 只允许这些字符：\t \n \r、#x20-#xD7FF、#xE000-#xFFFD、#x10000-#x10FFFF。
# 抓来的正文里偶尔混着 \x0b 之类的控制字符（B 站动态里就有），解析器会直接报错。
_INVALID_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(text: str) -> str:
    return _INVALID_XML.sub("", text or "")


def _esc(text: str) -> str:
    return escape(_xml_text(text))


def _cdata(text: str) -> str:
    # CDATA 里不能出现 "]]>"，拆开拼接即可
    return "<![CDATA[" + _xml_text(text).replace("]]>", "]]]]><![CDATA[>") + "]]>"


def _rfc822(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # 视作本地时间
    return format_datetime(dt)


def _stable_header(header: bytes) -> bytes:
    """忽略构建时间和知乎同一头像轮换的 CDN 域名。正文仍逐字节比较。"""
    header = re.sub(rb"<lastBuildDate>[^<]*</lastBuildDate>", b"", header, count=1)
    return re.sub(rb"(<image>\n<url>https://)pic[0-9ax]+\.zhimg\.com/",
                  rb"\1pic.zhimg.com/", header, count=1)


def write_if_changed(path: Path, rss: str) -> bool:
    """只有订阅内容发生变化时才原子替换，保留未变化文件的 Last-Modified。"""
    data = rss.encode("utf-8")
    try:
        old = path.read_bytes()
    except FileNotFoundError:
        pass
    else:
        old_header, _, old_body = old.partition(b"<item>")
        header, _, body = data.partition(b"<item>")
        if old_body == body and _stable_header(old_header) == _stable_header(header):
            return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True


def publication_date(item: Item) -> datetime | None:
    """静默更新沿用首次对外展示的时间，避免旧文在阅读器里重新置顶。"""
    if item.extra.get("rss_pubdate"):
        return datetime.fromisoformat(item.extra["rss_pubdate"])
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
) -> str:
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
            f'<atom:link href="{_esc(self_url)}" rel="self" type="application/rss+xml"/>'
        )
    # WebSub：告诉阅读器「这个 feed 的更新由哪个 hub 转发」。阅读器订阅时会把
    # 自己的回调地址注册到这个 hub，之后我们 ping 一次 hub，它就来抓 feed 并推给订阅者。
    if hub_url:
        out.append(f'<atom:link href="{_esc(hub_url)}" rel="hub"/>')
    # 源图标（NetNewsWire 7.0.5+ 会拿它当 feed 头像）。<title>/<link> 是 RSS 规范
    # 要求必填的，阅读器实际只用 <url>。不写的话阅读器会去抓站点首页找图标，
    # 知乎首页那个抓不到，四个人的源就都成了空白/地球。
    if image_url:
        out.append("<image>")
        out.append(f"<url>{_esc(image_url)}</url>")
        out.append(f"<title>{_esc(title)}</title>")
        out.append(f"<link>{_esc(link)}</link>")
        out.append("</image>")

    for item in items or []:
        out.append("<item>")
        out.append(f"<title>{_esc(item.title or '(无标题)')}</title>")
        if item.link:
            out.append(f"<link>{_esc(item.link)}</link>")
        if item.author:
            out.append(f"<dc:creator>{_esc(item.author)}</dc:creator>")
        out.append(f'<guid isPermaLink="false">{_esc(item.rss_guid)}</guid>')
        # pubDate 取「原发布时间」和「内容最后编辑时间」里较晚的那个：阅读器大多按
        # 它排序和提醒，编辑过的条目还用原发布时间的话，新版本收下来也埋在原来的
        # 位置里，等于白收。注意 feed 里条目的**顺序**、`history` 裁剪、去重
        # 「留早的那条」仍然按 `item.published` 走，两者不必一致 —— 见 models.sort_key。
        published = _rfc822(publication_date(item))
        if published:
            out.append(f"<pubDate>{published}</pubDate>")
        # 正文为空的源（公众号推送只有标题和链接）就不写这个空壳，
        # 免得阅读器里每条都多一行空白。
        if item.content:
            out.append(f"<description>{_cdata(item.content)}</description>")
        out.append("</item>")

    out.append("</channel>")
    out.append("</rss>")
    return "\n".join(out) + "\n"
