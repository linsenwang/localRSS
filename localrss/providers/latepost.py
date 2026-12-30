"""晚点 LatePost。读取新版静态报道列表和详情，沿用旧版数字 ID 去重。"""

from __future__ import annotations

import html
import re
import ssl
import sys
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from ..bridge import Bridge, StopRequested
from ..models import Item, sort_key
from . import register
from .base import Provider

BASE = "https://www.latepost.com"
NEWS_PAGE = f"{BASE}/zh/news/"
DETAIL_URL = f"{BASE}/news/dj_detail/{{}}/"

#: 晚点按北京时间发稿；站点没带时区，按 +08:00 解释。
CST = timezone(timedelta(hours=8))

# OpenSSL 的 X509_V_ERR_UNABLE_TO_GET_ISSUER_CERT_LOCALLY。
_MISSING_LOCAL_ISSUER = 20

#: 站点对普通 urllib UA 也放行，但带上浏览器 UA 更稳。
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

PROGRAMAS = {
    0: NEWS_PAGE,
    1: f"{BASE}/zh/type/exclusive/",
    2: f"{BASE}/zh/type/interview/",
}

_RE_TAGS = re.compile(r"<[^>]+>")
_RE_WS = re.compile(r"\s+")
_RE_TITLE = re.compile(
    r'<div class="article-header-title">(.*?)</div>', re.S
)
_RE_DATE = re.compile(r'<div class="article-header-date">(.*?)</div>', re.S)
_RE_RELEASE = re.compile(r"""\brelease_time\s*=\s*['"]([^'"]+)['"]""")
_RE_LABEL = re.compile(
    r'<(?:span|a)\b[^>]*class="[^"]*\blabel\b[^"]*"[^>]*>(.*?)</(?:span|a)>',
    re.S,
)
_RE_IMG = re.compile(r"<img\b[^>]*>", re.I)
_RE_SRC = re.compile(r'\bsrc="([^"]*)"', re.I)
_RE_ALT = re.compile(r'\balt="([^"]*)"', re.I)
#: 正文里只用来撑行距的空段落：<p><br></p>、<p><br/></p>、<p> <br> </p> …
_RE_EMPTY_P = re.compile(r"<p\b[^>]*>(?:\s|<br\s*/?>)*</p>", re.I)


def _squash(text: str) -> str:
    """去标签、反转义、把连续空白压成一个空格。"""
    text = html.unescape(_RE_TAGS.sub(" ", text or ""))
    return _RE_WS.sub(" ", text).strip()


def _abs_url(url: str) -> str:
    """把站点里的相对地址补成绝对地址；http 的图片统一提到 https。"""
    url = (url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return BASE + url
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def _div_inner(page: str, marker: str) -> str:
    """取包含 marker 的那层 <div> 的内部 HTML（按 div 配平，能处理嵌套）。"""
    pos = page.find(marker)
    if pos < 0:
        return ""
    start = page.rfind("<div", 0, pos)
    if start < 0:
        return ""
    depth = 0
    for m in re.finditer(r"<(/?)div\b[^>]*>", page[start:], re.I):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            outer = page[start:start + m.end()]
            return outer[outer.find(">") + 1:outer.rfind("</div>")]
    return ""


def _calendar_date(year: int, month: int, day: int) -> datetime | None:
    try:
        return datetime(year, month, day, tzinfo=CST)
    except ValueError:
        return None


def _parse_ymd(raw: str) -> datetime | None:
    """2026/10/19 这种详情页里的日期。"""
    m = re.fullmatch(r"(\d{4})[/-](\d{1,2})[/-](\d{1,2})", (raw or "").strip())
    if not m:
        return None
    return _calendar_date(*map(int, m.groups()))


def _parse_list_time(raw: str, now: datetime | None = None) -> datetime | None:
    """列表里的「今天 / 昨天 / 10月29日 / 2025年09月29日」。"""
    text = _squash(str(raw or ""))
    if not text:
        return None
    now = now or datetime.now(CST)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if text in ("今天", "刚刚"):
        return midnight
    if text == "昨天":
        return midnight - timedelta(days=1)

    m = re.fullmatch(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)
    if m:
        return _calendar_date(*map(int, m.groups()))

    m = re.fullmatch(r"(\d{1,2})月(\d{1,2})日", text)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = now.year
        # 列表里只有「月日」：如果这个日期比今天还晚，说明是去年发的
        # （比如 1 月看到「12月30日」）。跨年后的新文章会带「2027年01月05日」。
        # 先选年再构造日期，平年年初仍可能看到去年的 2 月 29 日。
        tomorrow = now + timedelta(days=1)
        if (year, month, day) > (tomorrow.year, tomorrow.month, tomorrow.day):
            year -= 1
        return _calendar_date(year, month, day)
    return _parse_ymd(text)


def _published_time(fragment: str) -> datetime | None:
    match = re.search(r'<time\b[^>]*\bdatetime="([^"]+)"', fragment)
    if match:
        try:
            value = datetime.fromisoformat(match[1].replace("Z", "+00:00"))
            return value.astimezone(CST) if value.tzinfo else value.replace(tzinfo=CST)
        except ValueError:
            pass
    return None


def _cards(page: str) -> list[dict]:
    cards = re.findall(r'<article\b[^>]*class="card\b[^"]*"[^>]*>(.*?)</article>', page, re.S)
    if not cards:
        raise RuntimeError("晚点列表缺少报道卡片，保留原订阅")
    rows = []
    for card in cards:
        link = re.search(r'<h2\b[^>]*>\s*<a\b[^>]*href="/news/dj_detail/([0-9]+)/?"[^>]*>(.*?)</a>', card, re.S)
        published = _published_time(card)
        if not link or not _squash(link[2]) or not published:
            raise RuntimeError("晚点报道卡片缺少文章链接、标题或时间")
        abstract = re.search(r'<p\b[^>]*>(.*?)</p>', card, re.S)
        image = _RE_IMG.search(card)
        src = _RE_SRC.search(image[0]) if image else None
        rows.append(dict(id=link[1], title=link[2], published=published,
                         abstract=abstract[1] if abstract else "",
                         cover=html.unescape(src[1]) if src else ""))
    return rows


def _parse_detail_time(page: str, fallback: datetime | None) -> datetime | None:
    """详情页的精确时间：日期取 release_time，时分取页头的「10月19日 19:10」。

    页头有时是绝对日期，有时是「今天 00:10 / 昨天 21:10」。日期始终以
    release_time 为准，页头只负责补时分。
    """
    stamp = _published_time(page.partition('class="prose"')[0])
    if stamp:
        return stamp
    base = fallback
    m = _RE_RELEASE.search(page)
    if m:
        base = _parse_ymd(m.group(1)) or base

    header = _RE_DATE.search(page)
    if not header:
        return base  # 正文中提到的时间不代表发稿时间
    text = _squash(header.group(1))
    clock = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", text)
    if base is None:
        base = _parse_list_time(text[:clock.start()] if clock else text)
    if not clock or base is None:
        return base
    try:
        return base.replace(
            hour=int(clock.group(1)), minute=int(clock.group(2)),
            second=0, microsecond=0,
        )
    except ValueError:
        return base


def _parse_author(page: str) -> str:
    """从文章头部取「文 / 编辑」，拼成 dc:creator 用的一行。"""
    byline = _div_inner(page, 'class="byline"')
    if byline:
        names = re.findall(r'<(?:a|span)\b[^>]*itemprop="(author|editor)"[^>]*>(.*?)</(?:a|span)>', byline, re.S)
        author, editor = ("、".join(_squash(n) for k, n in names if k == role)
                          for role in ("author", "editor"))
        if not editor:
            return author
        return f"{author}（编辑：{editor}）" if author else f"编辑：{editor}"
    block = _div_inner(page, 'class="article-header-author"')
    if not block:
        return ""
    authors: list[str] = []
    editors: list[str] = []
    for seg in re.split(r'<div class="author-link">', block)[1:]:
        names = [
            _squash(x) for x in _RE_LABEL.findall(seg)
        ]
        names = [n for n in names if n]
        if not names:
            continue
        if re.search(r">\s*编辑\s*<", seg):
            editors.extend(names)
        else:
            authors.extend(names)
    out = "、".join(authors)
    if editors:
        suffix = "编辑：" + "、".join(editors)
        out = f"{out}（{suffix}）" if out else suffix
    return out


def _parse_abstract(page: str) -> str:
    for marker in ('class="abstract-pic-left"', 'class="abstract-txt"'):
        inner = _div_inner(page, marker)
        text = _squash(inner)
        if text:
            return text
    return ""


def _fix_img(match: re.Match) -> str:
    tag = match.group(0)
    src = _RE_SRC.search(tag)
    url = _abs_url(html.unescape(src.group(1))) if src else ""
    if not url:
        return ""
    alt = _RE_ALT.search(tag)
    alt_text = html.unescape(alt.group(1)) if alt else ""
    return (
        f'<img src="{html.escape(url, quote=True)}"'
        f' alt="{html.escape(alt_text, quote=True)}">'
    )


def _sanitize_body(raw: str) -> str:
    """正文里只留阅读器认的 HTML，顺手把图片/链接补成绝对地址。"""
    raw = re.sub(r"<script\b.*?</script>", "", raw, flags=re.S | re.I)
    raw = re.sub(r"<style\b.*?</style>", "", raw, flags=re.S | re.I)
    raw = re.sub(r"<iframe\b.*?</iframe>", "", raw, flags=re.S | re.I)
    raw = re.sub(r"<!--.*?-->", "", raw, flags=re.S)
    raw = _RE_IMG.sub(_fix_img, raw)
    raw = re.sub(r'\s+on\w+="[^"]*"', "", raw, flags=re.I)
    raw = re.sub(
        r'([Hh][Rr][Ee][Ff])="(/[^"]*)"',
        lambda m: f'{m.group(1)}="{html.escape(_abs_url(html.unescape(m.group(2))), quote=True)}"',
        raw,
    )
    return _RE_EMPTY_P.sub("", raw).strip()


class _Http:
    """带 TLS 兜底的极简 HTTP 客户端。

    晚点现在用的是 Let's Encrypt 新一代 YR2 中间证书，根证书 ISRG Root YR
    还不在很多本机 CA 库里（macOS 自带的、Python 用的都可能是旧的），标准校验会
    报 `unable to get local issuer certificate`。这里默认 `auto`：先正常校验，
    只有本机查不到签发证书时才对这次请求退回不校验，并打一行警告。
    显式指定 ca_file 或 tls_verify: true 时严格校验。
    """

    def __init__(self, timeout: int = 30, tls_verify="auto", ca_file: str = ""):
        self.timeout = timeout
        self.verify = tls_verify
        self._auto = not ca_file and str(tls_verify).lower() == "auto"
        self._warned = False
        if tls_verify is False or str(tls_verify).lower() in ("false", "0", "no", "off"):
            self._ctx = ssl._create_unverified_context()
        else:
            self._ctx = ssl.create_default_context(cafile=ca_file or None)

    def _open(self, req: urllib.request.Request):
        try:
            return urllib.request.urlopen(
                req, timeout=self.timeout, context=self._ctx
            )
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            if (
                self._auto
                and isinstance(reason, ssl.SSLCertVerificationError)
                and getattr(reason, "verify_code", None) == _MISSING_LOCAL_ISSUER
            ):
                if not self._warned:
                    print(
                        "    [latepost] 本机未找到签发证书，本次请求跳过证书校验。"
                        "装好根证书后可把 "
                        "options.tls_verify 写成 true，或用 ca_file 指定 PEM。",
                        file=sys.stderr,
                    )
                    self._warned = True
                # 下一次请求仍先校验，不能让一次缺证书掩盖后续的过期或域名错误。
                return urllib.request.urlopen(
                    req, timeout=self.timeout, context=ssl._create_unverified_context()
                )
            raise

    def get(self, url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with self._open(req) as resp:
            return resp.read().decode("utf-8", "replace")


@register
class LatepostProvider(Provider):
    type = "latepost"
    description = "晚点LatePost（https://www.latepost.com/news，直连，不需要浏览器）"
    needs_browser = False

    def __init__(self, options: dict | None = None, common: dict | None = None):
        super().__init__(options, common)
        try:
            self.programa = int(self.opt("programa", 0) or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("latepost: options.programa 必须是 0 / 1 / 2") from exc
        if self.programa == 4:
            raise ValueError("晚点新版没有独立的长报道栏目，请调整 options.programa")
        if self.programa not in PROGRAMAS:
            raise ValueError(
                "latepost: options.programa 只能是 0（全部）、1（晚点独家）、"
                "2（人物对话）、4（长报道）"
            )
        self.limit = max(1, int(self.opt("limit", 20)))
        self.max_pages = max(1, int(self.opt("max_pages", 3)))
        self.fulltext = str(self.opt("fulltext", True)).lower() not in (
            "false", "0", "no", "off",
        )
        self.delay_s = max(0.0, float(self.opt("delay_s", 0.3)))
        self._rows: list[dict] = []
        self._next_page = 1
        self._failed_details: list[Item] = []
        self._summary_ids: set[str] = set()
        self.http = _Http(
            timeout=int(self.opt("timeout", 30)),
            tls_verify=self.opt("tls_verify", "auto"),
            ca_file=str(self.opt("ca_file", "") or ""),
        )

    # ---------- 抓取 ----------

    def page_url(self) -> str:
        return PROGRAMAS[self.programa]

    def setup(self, bridge: Bridge) -> None:
        # 直连站点，不需要切标签页。
        return None

    def trim_history(self, items: list[Item], limit: int) -> list[Item]:
        # 详情失败的文章也记在 state 里：下一轮首屏可能全都见过，翻不到原来那一页。
        # 强制重抓时若已有可见正文，不能让本轮的失败把它挤掉。
        if self._summary_ids:
            # 请求成功但页面缺正文时，同样保留已保存的完整版本。
            cached = {i.id: i for i in self.previous_items
                      if i.id in self._summary_ids and i.extra.get("fulltext")}
            for index, item in enumerate(items):
                old = cached.get(item.id)
                if old is not None:
                    items[index] = replace(old, extra=old.extra.copy())
        if self._failed_details:
            known = {i.id for i in items}
            failed = [i for i in self._failed_details if i.id not in known]
            for item in failed:
                item.extra["held"] = True
            # 列表只标日期，同日新增的失败记录要排到旧队列前，优先释放旧文。
            items[:0] = failed
        if self._failed_details or self._summary_ids:
            items.sort(key=sort_key, reverse=True)
        # --force 时旧队列中有些文章已不在本轮列表里，仍等详情补齐再发布。
        pending = [
            i.id for i in items
            if self.fulltext and i.extra.get("held") and not i.extra.get("fulltext")
            and i.id not in self._summary_ids
        ]
        # 长期故障时只给一轮完整扫描的文章排队，最旧的先发摘要，避免每轮
        # 重试请求和 state 一直增长。与详情页缺正文时一样，沿用原条目和 GUID。
        capacity = self.limit * self.max_pages
        self.held_ids = set(pending[:capacity])
        if len(pending) > capacity:
            print(f"    [latepost] 待补全文超过 {capacity} 条，"
                  f"最旧的 {len(pending) - capacity} 条改发摘要", file=sys.stderr)
        # 排队的文章不占已发布窗口。刚补齐的旧文即便已在窗口之外，也要留到
        # CLI 发布一次并摘掉 held，下一轮才能正常出窗归档。
        window = []
        for item in items:
            if item.id not in self.held_ids:
                if limit:
                    limit -= 1
                elif not item.extra.get("held"):
                    continue
            window.append(item)
        return window

    def postprocess(self, items: list[Item], bridge: Bridge) -> list[Item]:
        if self.held_ids:
            items = [i for i in items if i.id not in self.held_ids]
        # 站点正文用 <p><br></p> 撑段距，阅读器里会变成一串空行。除了抓取时
        # 清洗，存量条目也在这里过一遍 —— 改规则后不用 force 重抓全文。
        items = super().postprocess(items, bridge)
        for dropped, _ in self.dropped_items:
            dropped.extra.pop("held", None)
        for item in items:
            if item.content:
                item.content = _RE_EMPTY_P.sub("", item.content).strip()
        return items

    def _list_page(self, page: int) -> list[dict]:
        # 新站每页固定条数，与配置的 limit 无关。跨页切片，避免漏掉上一页的尾部。
        end = page * self.limit
        while self._next_page and len(self._rows) < end:
            n = self._next_page
            url = self.page_url() + (f"page/{n}/" if n > 1 else "")
            listing = self.http.get(url)
            rows = _cards(listing)
            self._rows.extend(rows)
            self._next_page = n + 1 if re.search(r'<a\b[^>]*\brel="next"', listing) else 0
        return self._rows[end - self.limit:end]

    def _detail(self, news_id: str) -> str:
        return self.http.get(DETAIL_URL.format(news_id))

    def _from_row(self, row: dict) -> Item | None:
        news_id = str(row.get("id") or "").strip()
        if not news_id:
            return None
        link = _abs_url(row.get("detail_url") or DETAIL_URL.format(news_id))
        title = _squash(row.get("title", ""))
        abstract = _squash(row.get("abstract") or row.get("intro") or "")
        cover = _abs_url(row.get("cover", ""))
        published = row.get("published") or _parse_list_time(row.get("release_time", ""))
        return Item(
            id=f"latepost:{news_id}",
            title=title or f"晚点LatePost {news_id}",
            link=link,
            published=published,
            content=self._summary_html(cover, abstract),
            extra={"news_id": news_id},
        )

    @staticmethod
    def _summary_html(cover: str, abstract: str) -> str:
        parts: list[str] = []
        if cover:
            parts.append(
                f'<p><img src="{html.escape(cover, quote=True)}" alt=""></p>'
            )
        if abstract:
            parts.append(f"<p>{html.escape(abstract)}</p>")
        return "\n".join(parts)

    def _with_fulltext(self, item: Item) -> Item:
        news_id = item.extra["news_id"]
        page = self._detail(news_id)

        current = re.search(r'<article\b[^>]*\bdata-article-id="([^"]+)"', page)
        if current and current[1] != news_id:
            raise RuntimeError("晚点详情页文章 ID 不匹配")
        title_m = re.search(r"<h1\b[^>]*>(.*?)</h1>", page, re.S) or _RE_TITLE.search(page)
        if title_m:
            title = _squash(title_m.group(1))
            if title:
                item.title = title

        published = _parse_detail_time(page, item.published)
        if published:
            item.published = published

        author = _parse_author(page)
        if author:
            item.author = author

        body = _sanitize_body(_div_inner(page, 'class="prose"') or _div_inner(page, 'id="select-main"'))
        if current and not body:
            raise RuntimeError("晚点新版文章缺少正文")
        if not body:
            abstract = _parse_abstract(page)
            print(
                f"    [latepost] {item.link} 没解析到正文，保留已有全文或使用摘要",
                file=sys.stderr,
            )
            item.content = self._summary_html("", abstract) or item.content
            return item

        # 正文里没有图时，把列表封面放在开头；有图就不重复贴。
        if "<img" not in body.lower():
            cover = ""
            m = _RE_IMG.search(item.content or "")
            if m:
                src = _RE_SRC.search(m.group(0))
                cover = html.unescape(src.group(1)) if src else ""
            if cover:
                body = (
                    f'<p><img src="{html.escape(cover, quote=True)}" alt=""></p>\n'
                    + body
                )

        item.content = body
        item.extra["fulltext"] = True
        return item

    def fetch(self, bridge: Bridge | None, known_ids: set[str]) -> list[Item]:
        items: list[Item] = []
        seen: set[str] = set()
        self._rows.clear()
        self._next_page = 1
        self._failed_details.clear()
        self._summary_ids.clear()

        for page in range(1, self.max_pages + 1):
            rows = self.retry(
                lambda p=page: self._list_page(p),
                attempts=3,
                delay_s=5.0,
                label="latepost 列表",
            )
            if not rows:
                break

            new_on_page = 0
            for row in rows:
                if not isinstance(row, dict):
                    continue
                news_id = str(row.get("id") or "").strip()
                if not news_id or news_id in seen:
                    continue
                seen.add(news_id)
                if f"latepost:{news_id}" in known_ids:
                    continue
                item = self._from_row(row)
                if item is None:
                    continue

                items.append(item)
                new_on_page += 1

            # 整页都是已有记录就停：增量轮次通常第一页就结束。
            if known_ids and new_on_page == 0:
                break
            if len(rows) < self.limit:
                break

        if not self.fulltext:
            return items

        # 独立于列表翻页重试之前失败的详情，保持上轮快照只读。
        items.extend(
            replace(i, extra=i.extra.copy()) for i in self.previous_items
            if i.id in known_ids and i.extra.get("held") and not i.extra.get("fulltext")
        )
        ready = []
        for index, item in enumerate(items):
            if index and self.delay_s:
                self.pause(self.delay_s)
            news_id = item.extra["news_id"]
            try:
                ready.append(self.retry(
                    lambda it=item: self._with_fulltext(it),
                    attempts=2,
                    delay_s=5.0,
                    label=f"latepost 详情 {news_id}",
                ))
            except StopRequested:
                raise
            except Exception as e:
                self._failed_details.append(item)
                print(f"    [latepost] 详情 {news_id} 抓取失败，下轮重试：{e}",
                      file=sys.stderr)
        if ready:
            self._summary_ids = {i.id for i in ready if not i.extra.get("fulltext")}
            total = len(ready) - len(self._summary_ids)
            print(f"    [latepost] 补了 {total} 篇全文", file=sys.stderr)
        return ready
