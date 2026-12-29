"""B 站动态 provider。

两种模式（options.mode）：
  - feed  : 关注动态（对应 https://t.bilibili.com/ 首页），默认
  - space : 指定 UP 主的空间动态（需要 options.uid）

接口走 api.bilibili.com 的 polymer 动态接口，在浏览器里带 cookie 请求。
"""

from __future__ import annotations

import hashlib
import html
import re
import sys
import time
from dataclasses import replace
from datetime import datetime
from itertools import islice
from pathlib import Path
from urllib.parse import quote

from ..bili_video import (
    BV, VIDEO_CARD_RE as _VIDEO_CARD_RE, VIDEO_URL, read_player_key, valid_player_origin, video_token,
)
from ..bridge import Bridge, BridgeError
from ..models import Item, sort_key
from . import register
from .base import Provider

API_FEED = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/all"
API_SPACE = "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space"

# 图文动态（MAJOR_TYPE_DRAW）现在有两套返回格式：不带这个参数时接口只回 major.draw
# （纯图片、没有正文），带上之后按网页版的新格式回 major.opus —— 正文在
# major.opus.summary.text 里，图片在 major.opus.pics 里。
# 不带参数的后果就是实测里那些「发布了 N 张图片」的条目：动态其实都有正文，全被接口吃掉了。
OPUS_FEATURES = "features=itemOpusStyle"
DYNAMIC_URL = "https://t.bilibili.com/"
BILIBILI_LIGHT_URL = "https://www.bilibili.com/robots.txt"
PLAYER_URL = "https://player.bilibili.com/player.html"
# 移动版播放页：用另一套播放器（mplayer.js），喂渐进式 mp4，iOS 能播；
# 代价是它在 <video> 上写死了 playsinline，iOS 拿不到原生全屏入口。
MOBILE_PLAYER_URL = "https://www.bilibili.com/blackboard/html5mobileplayer.html"
# 网页版播放器（MSE/DASH）。不带 playsinline，但 iOS 对 MSE 支持不全。
#   实测 html5player 能完整加载（readyState 4、拿到时长）
HTML5_PLAYER_URL = "https://www.bilibili.com/blackboard/html5player.html"
# 实测这个卡在「播放器初始化...」出不来，留作对照
NEW_PLAYER_URL = "https://www.bilibili.com/blackboard/player.html"

#: embed_player 可选值 -> URL 模板
#: desktop 严格按官方文档的参数来（https://player.bilibili.com/player.html）：
#: 只使用文档列出的 bvid / p / autoplay / danmaku / poster，不用未文档化的 high_quality
PLAYER_STYLES = {
    # 移动页用参数是否为非空字符串判断自动播放，连 "0" 都会开启。
    # html5player 在移动设备上可能跳转到该页，所以两者都省略 autoplay。
    "mobile": MOBILE_PLAYER_URL + "?bvid={bvid}&page=1&as_wide=1&high_quality=1&danmaku=0",
    "desktop": PLAYER_URL + "?bvid={bvid}&p=1&autoplay=0&danmaku=0&poster=1",
    "html5player": HTML5_PLAYER_URL + "?bvid={bvid}&page=1&as_wide=1&high_quality=1&danmaku=0",
    "newplayer": NEW_PLAYER_URL + "?bvid={bvid}&page=1&as_wide=1&high_quality=1&danmaku=0&autoplay=0",
}

# 在页面里把接口返回的动态压成扁平结构，避免把上百 KB 的原始 JSON 搬回来。
EXTRACT_JS = r"""
(async () => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 20000);
  try {
    const r = await fetch('__URL__', { credentials: 'include', signal: ctrl.signal });
    if (!r.ok) return { ok: false, status: r.status, error: 'HTTP ' + r.status };
    const j = await r.json();
    if (j.code !== 0) { return { ok: false, code: j.code, message: j.message }; }
    const d = j.data || {};
    const out = (d.items || []).map(pack);
    return { ok: true, has_more: !!d.has_more, offset: d.offset || null, items: out };
  } catch (e) {
    return { ok: false, error: String(e) };
  } finally {
    clearTimeout(timer);
  }

  function pack(x) {
    const mods = x.modules || {};
    const a = mods.module_author || {};
    const dyn = mods.module_dynamic || {};
    const major = dyn.major || {};
    const o = {
      id: x.id_str || '',
      type: x.type || '',
      name: a.name || '',
      mid: a.mid || 0,
      face: a.face || '',
      ts: parseInt(a.pub_ts || '0', 10),
      text: (dyn.desc && dyn.desc.text) || '',
      mt: major.type || '',
      season: '',  // 合集更新的徽标文字（major.ugc_season 才有）
      archive: null, draw: null, article: null, opus: null, common: null, orig: null
    };
    if (major.archive) {
      o.archive = {
        title: major.archive.title || '',
        bvid: major.archive.bvid || '',
        cover: major.archive.cover || '',
        desc: major.archive.desc || ''
      };
    }
    // 「更新了合集」（MAJOR_TYPE_UGC_SEASON）：结构就是一个刚更新的视频 + 合集徽标，
    // 所以并进 archive 走同一套渲染（标题取视频标题、正文带播放器），
    // 只额外记下徽标文字，正文里那行写成「合集更新：」。
    if (major.ugc_season) {
      const s = major.ugc_season;
      o.season = (s.badge && s.badge.text) || '合集';
      o.archive = {
        title: s.title || '',
        bvid: s.bvid || '',
        cover: s.cover || '',
        desc: s.desc || ''
      };
    }
    if (major.draw && major.draw.items) {
      o.draw = major.draw.items.map(function (i) { return i.src || ''; }).filter(Boolean);
    }
    if (major.article) {
      o.article = {
        title: major.article.title || '',
        desc: major.article.desc || '',
        covers: major.article.covers || [],
        jump: major.article.jump_url || ''
      };
    }
    if (major.opus) {
      o.opus = {
        title: major.opus.title || '',
        summary: (major.opus.summary && major.opus.summary.text) || '',
        jump: major.opus.jump_url || '',
        pics: (major.opus.pics || []).map(function (p) { return p.url || ''; }).filter(Boolean)
      };
    }
    if (major.common) {
      o.common = {
        title: major.common.title || '',
        desc: major.common.desc || '',
        cover: major.common.cover || '',
        jump: major.common.jump_url || ''
      };
    }
    o.orig = x.orig ? pack(x.orig) : null;
    return o;
  }
})()
"""


# ---------- 全文 ----------
#
# 动态接口给的正文是**截断**的：opus 内容超过约 300 字就只回开头一段，末尾补一个
# "..."。全文在 opus 页里，而那个页面是服务端渲染的 —— 实测直接 fetch 就能拿到
# 54 KB HTML，`.opus-module-content` 里就是完整正文。所以不用像知乎那样开页面等渲染，
# 一个 fetch + DOMParser 就够（跨域也没问题，在 t.bilibili.com 上实测读得到）。

OPUS_URL = "https://www.bilibili.com/opus/"

#: 正文里嵌的 opus 链接：顶层就是它自己的，转发里嵌的是原动态的
_OPUS_HREF_RE = re.compile(r'href="[^"]*?/opus/(\d+)"')
#: 一个段落。摘要里的换行在接口那层已经变成 <br> 了，p 里没有嵌套的 p。
_PARA_RE = re.compile(r"<p>([\s\S]*?)</p>")
#: 被平台截断的段落：以 "..." 结尾（前面可能跟着一个 <br>）
_TRUNCATED_RE = re.compile(r"(?:<br\s*/?>)?\.\.\.\s*$")
#: 「这条动态自己就是一篇 opus」的类型。AV / 合集更新的正文是视频简介，
#: 接口给的就是全文，不需要补。
OPUS_TYPES = {"DYNAMIC_TYPE_DRAW", "DYNAMIC_TYPE_ARTICLE"}

FULLTEXT_JS = r"""
(async () => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 20000);
  try {
    const r = await fetch('__URL__', { credentials: 'include', signal: ctrl.signal });
    if (!r.ok) return { ok: false, status: r.status, error: 'HTTP ' + r.status };
    const html = await r.text();
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const el = doc.querySelector('.opus-module-content');
    if (!el || !el.innerHTML.trim()) {
      return { ok: false, status: r.status, error: '页面上没有 .opus-module-content' };
    }
    return { ok: true, status: r.status, html: el.innerHTML };
  } catch (e) {
    return { ok: false, error: String(e) };
  } finally {
    clearTimeout(timer);
  }
})()
"""


def _text_of_html(s: str) -> str:
    """统一摘要和 opus 页的文本表示，仅用于比较，保留发布时的原始富文本。"""
    # 摘要中的 [表情名] 在页面上是图片，直接去标签会把正文算短。
    s = re.sub(r"""<img\b[^>]*?\salt=(["'])(\[[^"'<>\[\]]+\])\1[^>]*>""",
               r"\2", s or "", flags=re.I)
    # 商品链接末尾常有零宽空格，接口摘要里没有。
    return re.sub(r"[\s\u200b]+", "", html.unescape(re.sub(r"<[^>]+>", "", s)))


def _same_source(old: Item, fresh: Item) -> bool:
    """比较补全文、加头像和播放器之前的正文，包含转发语和引用的原文。"""
    previous = old.extra.get("source_text_hash")
    if previous:
        return previous == fresh.extra.get("source_text_hash")
    # 旧版 state 没存指纹。不要因为升级就重新请求所有已补全的 opus。
    if old.title != fresh.title:
        return False
    text = _text_of_html(fresh.content).replace("[图片]", "")
    known = _text_of_html(old.content)
    if old.extra.get("content_locked") and _truncated_para(fresh):
        return all(part in known for part in text.split("...") if part)
    return text == known


def _drop_empty_styles(s: str) -> str:
    """去掉 `style="background:;color:;"` 这种空壳样式（opus 正文里到处都是）。"""
    def repl(m: re.Match) -> str:
        decls = [d for d in m.group(1).split(";") if d.strip()]
        if decls and all(d.split(":", 1)[-1].strip() == "" for d in decls):
            return ""
        return m.group(0)

    return re.sub(r'\s*style="([^"]*)"', repl, s)


def _clean_opus_html(s: str) -> str:
    """把 opus 页里取来的正文 HTML 收拾成能塞进 RSS 的样子。"""
    s = re.sub(r"<(script|style)\b.*?</\1>", "", s, flags=re.S | re.I)
    s = _drop_empty_styles(s)
    # 页面里的链接/图片地址有相对写法（`/opus/xxx`、`//i0.hdslb.com/...`），
    # 阅读器多半在别的域下打开，不补全就点不动、显示不出来。
    return re.sub(r'(src|href)="([^"]*)"',
                  lambda m: f'{m.group(1)}="{_abs_url(m.group(2))}"', s).strip()


def _truncated_para(item: Item) -> tuple[re.Match, str] | None:
    """找出正文里第一个被平台截断的段落，以及该去哪儿取它的全文。

    URL 的取法：段落**前面最近**的那个 opus 链接 —— 顶层是这条动态自己的，转发里
    嵌的那个是原动态的；没有链接时，如果这条动态自己就是一篇 opus（图文 / 文章），
    用 `opus/<动态号>`（实测 opus 号就是动态号）。

    返回 None = 没有可补的：要么没被截断，要么那个 "..." 是作者自己写的
    （视频简介里很常见），要么这条动态的正文根本不在 opus 页上。
    """
    content = item.content or ""
    link = ""
    quoted = content.find("<blockquote>")
    for m in _PARA_RE.finditer(content):
        hrefs = _OPUS_HREF_RE.findall(m.group(1))
        if hrefs:
            link = OPUS_URL + hrefs[0]
        if not _TRUNCATED_RE.search(m.group(1)):
            continue
        if link:
            return m, link
        if quoted >= 0 and m.start() > quoted and item.extra.get("orig_opus_id"):
            return m, OPUS_URL + quote(item.extra["orig_opus_id"], safe="")
        if item.extra.get("type") in OPUS_TYPES:
            return m, OPUS_URL + quote(item.id.split(":", 1)[-1], safe="")
        # 作者自己的转发语也可能以省略号结尾，继续检查引用中的原文。
    return None


def _abs_url(u: str) -> str:
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return "https://www.bilibili.com" + u
    if u.startswith("http://"):
        # 阅读器页面多半是 https，http 图片会被浏览器当混合内容拦掉
        return "https://" + u[len("http://"):]
    return u


def _published(ts) -> datetime | None:
    """接口正常返回 Unix 秒。坏时间戳不应让同页其他动态或通知一起丢失。"""
    try:
        seconds = int(ts or 0)
        return datetime.fromtimestamp(seconds) if seconds else None
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _img_tag(url: str) -> str:
    return f'<img src="{_esc(_abs_url(url))}">'


# 只合并连续的原图段落，遇到正文、转发边界或合集的作者行就另起一组。
_IMAGE_RUN_RE = re.compile(r'(?:<p><img src="https://[^"]+"></p>){2,}')
_DYNAMIC_PHOTO_RE = re.compile(
    r'https://i\d+\.hdslb\.com/bfs/(?:new_dyn|dynamic)/[\w-]+\.(?:jpe?g|png)', re.I
)


def _image_grid(match: re.Match) -> str:
    # src 在生成段落时已转义，原样用作原图链接。带查询参数或已有变换的地址不改写。
    urls = re.findall(r'src="([^"]+)"', match[0])
    columns = 2 if len(urls) in (2, 4) else 3
    width = columns * 144 + (columns - 1) * 4
    parts = [
        f'<div style="display:grid;grid-template-columns:repeat({columns},minmax(0,1fr));'
        f'gap:4px;width:min(100%,{width}px);margin:0.75em 0">'
    ]
    for index, url in enumerate(urls, 1):
        thumb = url + "@320w_320h_1c.webp" if _DYNAMIC_PHOTO_RE.fullmatch(url) else url
        # NetNewsWire 会移除 aspect-ratio 并强制图片高度自适应，按格子宽度约束长图。
        parts.append(
            f'<a href="{url}" style="container-type:inline-size">'
            f'<img src="{thumb}" alt="图片 {index}/{len(urls)}" loading="lazy"'
            ' width="144" height="144" style="display:block;width:100%;height:100cqw!important;'
            'object-fit:cover;border-radius:6px"></a>'
        )
    return "".join(parts) + "</div>"


def _player_style(value) -> str:
    """把 embed_player 配置归一成 PLAYER_STYLES 里的键，或 '' 表示关闭。"""
    if value is False or value is None:
        return ""
    text = str(value).strip().lower()
    if text in ("false", "off", "none", "0", ""):
        return ""
    if text in ("true", "on", "1"):
        return "mobile"
    alias = {"player": "desktop", "html5": "html5player", "new": "newplayer"}
    text = alias.get(text, text)
    return text if text in PLAYER_STYLES or text == "self_hosted" else "mobile"


def _player_iframe(bvid: str, style: str = "mobile", title: str = "") -> str:
    """B 站官方嵌入式播放器，让阅读器里能直接播。

    保留数字宽高供过滤内联样式的阅读器使用。跨域全屏同时声明权限和旧属性，
    兼容 WKWebView。
    """
    template = PLAYER_STYLES.get(style) or PLAYER_STYLES["mobile"]
    src = template.format(bvid=bvid)
    return (
        f'<iframe src="{_esc(src)}" width="640" height="360" frameborder="0"'
        f' title="{_esc(title or "哔哩哔哩视频")}" loading="lazy"'
        ' style="display:block;width:100%;height:auto;aspect-ratio:16/9;border:0"'
        ' allow="autoplay \'none\'; fullscreen; encrypted-media; picture-in-picture"'
        ' allowfullscreen="true" scrolling="no"></iframe>'
    )


def _esc(s: str) -> str:
    return html.escape(s or "")


def _text_html(s: str) -> str:
    return _esc(s).replace("\n", "<br>")


def _avatar_html(o: dict) -> str:
    """UP 主头像。RSS 没有「每条一个图标」的字段，只能放进正文里。"""
    face = o.get("face")
    if not face:
        return ""
    return (
        f'<p><img src="{_esc(_abs_url(face))}" width="32" height="32"'
        f' alt="{_esc(o.get("name", ""))}"></p>'
    )


def _bvids(o: dict) -> list[str]:
    """条目里出现的所有视频 BV 号（含转发原动态里的）。"""
    out = []
    a = (o.get("archive") or {}).get("bvid")
    if a:
        out.append(a)
    if o.get("orig"):
        out.extend(_bvids(o["orig"]))
    return out


# 已经渲染过的头像段 / 播放器 iframe，重复处理时先摘掉再按当前开关重新加
_AVATAR_RE = re.compile(r'<p><img src="https://i\d\.hdslb\.com/bfs/face/[^"]*"[^>]*></p>')
# 四种播放器都要能认出来：player.bilibili.com（desktop）+ blackboard/ 下的
# html5player / html5mobileplayer / player。之前只写了 player.bilibili.com 和
# html5mobileplayer，结果是配 html5player 时摘不掉旧的，每跑一次就多插一个 iframe。
_PLAYER_RE = re.compile(
    r'<iframe[^>]*\bsrc="[^"]*(?:player\.bilibili\.com|bilibili\.com/blackboard/)[^"]*"'
    r"[^>]*></iframe>"
)
# 在 state 里保留原封面，切换回官方播放器或关闭嵌入时可还原卡片。
_HOSTED_PLAYER_RE = re.compile(
    r'<iframe data-bili-cover="(?P<cover>[^"]*)" [^>]*></iframe>'
    # 旧版缓存还带一行播放链接，重新渲染时一并清掉。
    r'(?:<p><a href="[^"]*">独立播放</a> · <a href="[^"]*">在 B 站观看</a></p>)?'
)


def _apply_avatar(item: Item, enabled: bool) -> None:
    content = _AVATAR_RE.sub("", item.content or "")
    if enabled and item.extra.get("face"):
        content = _avatar_html({"face": item.extra["face"], "name": item.author}) + content
    item.content = content


def _apply_player(item: Item, style: str, origin: str = "", key: bytes = b"") -> None:
    def embed(card: re.Match) -> str:
        body = card["body"]
        cover = card["cover"]  # 已在 _content_html 中转义
        if not style:
            return body + (f'<p><img src="{cover}"></p>' if cover else "")
        if style == "self_hosted" and key and re.fullmatch(BV, card["bvid"]):
            bv = card["bvid"]
            token = video_token(key, bv, html.unescape(card["title"]), html.unescape(cover or ""))
            link = f"{bv}?v={token}"
            return (
                body + f'<iframe data-bili-cover="{cover or ""}" src="{origin}/embed/{link}" '
                f'title="{card["title"]}" width="640" height="360" frameborder="0" '
                'style="display:block;width:100%;height:auto;aspect-ratio:16/9;border:0" '
                'allow="fullscreen; picture-in-picture" allowfullscreen="true"></iframe>'
            )
        if cover:
            # 阅读器拦截 iframe 或播放器留白时，点封面也能直接去视频页。
            body += (
                f'<p><a href="{card["url"]}"><img src="{cover}" alt="在哔哩哔哩观看"'
                ' loading="lazy" style="display:block;max-width:100%;height:auto"></a></p>'
            )
        return body + _player_iframe(card["bvid"], style, html.unescape(card["title"]))

    content = _HOSTED_PLAYER_RE.sub(
        lambda m: f'<p><img src="{m["cover"]}"></p>' if m["cover"] else "", item.content or ""
    )
    content = _PLAYER_RE.sub("", content)
    item.content = _VIDEO_CARD_RE.sub(embed, content)


def _dynamic_text(o: dict) -> str:
    """动态的正文。两套格式：老的在 module_dynamic.desc.text，新的（opus）在 major.opus.summary.text。"""
    return o.get("text") or (o.get("opus") or {}).get("summary", "") or ""


def _pic_urls(o: dict) -> list[str]:
    """动态里的图片。老的（major.draw）在 draw 里，新的（major.opus）在 opus.pics 里。"""
    if o.get("draw"):
        return list(o["draw"])
    return list((o.get("opus") or {}).get("pics") or [])


def _is_meaningful(o: dict) -> bool:
    if _dynamic_text(o):
        return True
    if any(o.get(k) for k in ("archive", "draw", "article", "opus", "common")):
        return True
    return _is_meaningful(o["orig"]) if o.get("orig") else False


def _page_rows(rows: list, boundary: dict) -> tuple[dict[str, dict], bool]:
    """保留本页各动态的首个副本，补查时只取旧边界之后的动态。"""
    selected = {}
    reached = False
    until = boundary.get("until", 0)
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or not _is_meaningful(row):
            continue
        item_id = f"bilibili:{row['id']}"
        if boundary:
            # 旧 ID 可能已被删除或滚出 state，同一秒发布的动态仍按 ID 判断。
            published = _published(row.get("ts"))
            stamp = published.timestamp() if published else None
            if item_id == boundary["id"] or (stamp is not None and stamp < until):
                reached = True
                # 旧记录可能没有时间，本页再次见到该 ID 时优先使用它的时间。
                if not until and stamp:
                    until = stamp
                continue
            if reached:
                # 老动态也可能被置顶并在多页重复出现，页面后面仍有更新时不能停。
                if not until or stamp is None or stamp <= until:
                    continue
                reached = False
        selected.setdefault(item_id, row)
    return selected, reached


def _history_stamp(item: Item | None) -> int:
    """旧状态的时间缺失或超出本机时间戳范围时，只按动态 ID 接续。"""
    try:
        return max(0, int(item.published.timestamp())) if item and item.published else 0
    except (ValueError, OSError, OverflowError):
        return 0


def _is_image_only(o: dict) -> bool:
    """纯图动态：只有图片，没有正文，也没有视频/文章/转发等其他内容。

    注意 opus 格式下「有正文」是看 opus.summary，不是 desc —— 只认 desc 的话，
    带正文的图文动态会被误判成纯图。
    """
    if _dynamic_text(o):
        return False
    if not _pic_urls(o):
        return False
    if (o.get("opus") or {}).get("title"):
        return False  # 有标题的图文作品，不是随手发的图
    return not any(o.get(k) for k in ("archive", "article", "common", "orig"))


def _item_is_image_only(item: Item) -> bool:
    flag = item.extra.get("image_only")
    if flag is not None:
        return bool(flag)
    # 兼容早期状态文件：正文里除了图片段没有别的留下来的东西
    content = item.content or ""
    if "<img " not in content:
        return False
    return not re.sub(r"<p><img [^>]*></p>", "", content).strip()


def _item_is_digestable(item: Item) -> bool:
    """是不是要收进合集的动态：发图（`DYNAMIC_TYPE_DRAW`）+ 转发（`DYNAMIC_TYPE_FORWARD`）。

    判定用接口给的动态类型，所以 state 里存下来的老条目也认得出 —— 不看
    `image_only` 标记（那个只看「有没有正文」，带正文的图文会被漏掉；
    `--force` 重抓把它刷新一遍也不影响这里）。
    """
    kind = item.extra.get("type")
    if kind:
        return kind in DIGEST_DYNAMIC_TYPES
    # 早期状态文件可能没存 type，那就只认「纯图」这种最保守的情况
    return _item_is_image_only(item)


def _is_self_repost(o: dict) -> bool:
    """判断是不是「转发自 @自己」的回环转发。"""
    orig = o.get("orig")
    if not orig:
        return False
    mid, orig_mid = o.get("mid"), orig.get("mid")
    if mid and orig_mid:
        return str(mid) == str(orig_mid)
    name = o.get("name")
    return bool(name) and name == orig.get("name")


def _item_is_self_repost(item: Item) -> bool:
    flag = item.extra.get("self_repost")
    if flag is not None:
        return bool(flag)
    # 兼容早期状态文件：当时没存这个标记，就从渲染好的正文里认
    m = re.search(r"转发自 @([^<]*)", item.content or "")
    return bool(m) and bool(item.author) and m.group(1).strip() == item.author.strip()


# ---------- 动态合集（image_digest_size）----------
#
# 「图片动态」和「转发」单发一条 RSS 提示太吵 —— 实测关注流两天 118 条里，
# DYNAMIC_TYPE_DRAW 41 条（每天约 19）、DYNAMIC_TYPE_FORWARD 14 条。攒够 N 条
# 合成一条「合集」，内容一条不落（作者 / 时间 / 正文 / 图片 / 原动态链接都在，
# 转发里的视频播放器也照样嵌），只是不再单条刷屏。
#
# 合集本身是个普通条目（id 稳定、内容生成时定死），会跟别的条目一样存进 state，
# 并且把「合成过哪几条」记在自己的 extra.digest_ids 里 —— 不需要额外的队列文件，
# 反复运行 / --force 重抓都不会重复合成。

#: 合集条目的 extra.kind，用来把它和真实动态区分开
IMAGE_DIGEST_KIND = "image_digest"

#: 会被收进合集的动态类型
DRAW_DYNAMIC_TYPE = "DYNAMIC_TYPE_DRAW"
FORWARD_DYNAMIC_TYPE = "DYNAMIC_TYPE_FORWARD"
DIGEST_DYNAMIC_TYPES = (DRAW_DYNAMIC_TYPE, FORWARD_DYNAMIC_TYPE)


def _oldest_age(pending: list[Item]) -> float:
    """最早一条已经等了多久。缺少发布时间的动态按首次入队计时。"""
    now = time.time()
    return now - min(
        i.published.timestamp() if i.published else i.extra.get("digest_pending_since", now)
        for i in pending
    )


def _digested_ids(items: list[Item]) -> set[str]:
    """已经并进合集的条目 id（从合集条目自己的 extra.digest_ids 推出来）。"""
    out: set[str] = set()
    for i in items:
        if i.extra.get("kind") == IMAGE_DIGEST_KIND:
            out.update(i.extra.get("digest_ids") or [])
    return out


def _digest_title(batch: list[Item]) -> str:
    """合集标题：`动态合集 <作者…>`（同一批发过言的作者全列出来，去重、从新到旧）。"""
    names: list[str] = []
    for i in reversed(batch):
        if i.author and i.author not in names:
            names.append(i.author)
    return f"动态合集 {'、'.join(names)}" if names else "动态合集"


def _digest_entry_html(item: Item, show_avatar: bool) -> str:
    head: list[str] = []
    face = item.extra.get("face")
    if show_avatar and face:
        head.append(
            f'<img src="{_esc(_abs_url(face))}" width="32" height="32"'
            f' alt="{_esc(item.author)}">'
        )
    who = _esc(item.author)
    head.append(f'<a href="{_esc(item.link)}">{who}</a>' if item.link else who)
    if item.published:
        head.append(item.published.strftime("%Y-%m-%d %H:%M"))
    # content 就是这条动态渲染好的正文（文字 + 图片）；如果之前渲染过头像，先摘掉，
    # 合集里由头行统一表示。
    body = _AVATAR_RE.sub("", item.content or "")
    return "<p>" + " · ".join(h for h in head if h) + "</p>" + body


#: 合集里每条动态的头行（头像可选、作者链接可选、时间是 `YYYY-MM-DD HH:MM`）。
#: 用它把旧合集正文切回一条条动态，好把「从旧到新」的老内容改成「从新到旧」。
_DIGEST_HEAD_SPLIT_RE = re.compile(
    r'(?=<p>(?:<img [^>]*>)?(?:<a href="[^"]*">)?[^<]*?(?:</a>)?'
    r' · \d{4}-\d{2}-\d{2} \d{2}:\d{2}</p>)'
)


def _reorder_digest_content(content: str, count: int) -> str | None:
    """把老合集（从旧到新）的正文反转成从新到旧；切不出 count 段就不动。"""
    blocks = [b for b in _DIGEST_HEAD_SPLIT_RE.split(content or "") if b]
    if len(blocks) != count:
        return None
    return "".join(reversed(blocks))


def _build_digest(batch: list[Item], show_avatar: bool) -> Item:
    """把一批图片动态（batch 按时间从旧到新）合成一个条目。

    条目正文与标题作者都按**从新到旧**排；batch 保持从旧到新只是为了分批和
    取 id/link（第一批先发旧的，剩下的继续等）。
    """
    newest = batch[-1]
    local = batch[0].id.split(":", 1)[-1]  # bilibili:<动态id> -> <动态id>
    for i in batch:
        # 成员自己留个标记：万一条目被 history 裁掉、成员还在窗口里，
        # 下一轮认得出它已经进过合集，不会拿它再合成一条「单条合集」。
        i.extra["digest_member"] = True
        i.extra.pop("held", None)  # 成员的全文已经随合集发出，不再单独等待
    return Item(
        id=f"bilibili:imgdigest:{local}",
        title=_digest_title(batch),
        link=newest.link or DYNAMIC_URL,
        published=newest.published,
        content="".join(_digest_entry_html(i, show_avatar) for i in reversed(batch)),
        extra={
            "kind": IMAGE_DIGEST_KIND,
            "digest_ids": [i.id for i in batch],
            "newest_first": True,
        },
    )


def _content_html(o: dict) -> str:
    parts: list[str] = []
    if o.get("text"):
        parts.append(f"<p>{_text_html(o['text'])}</p>")

    if o.get("archive"):
        a = o["archive"]
        link = VIDEO_URL + a["bvid"] if a.get("bvid") else ""
        title = _esc(a.get("title", ""))
        # 合集更新和普通投稿一样是个视频卡片，只是正文里那行说明不同
        label = "合集更新" if o.get("season") else "投稿视频"
        parts.append(f'<p>{label}：<a href="{_esc(link)}">{title}</a></p>' if link
                     else f"<p>{label}：{title}</p>")
        if a.get("desc"):
            parts.append(f"<p>{_text_html(a['desc'])}</p>")
        if a.get("cover"):
            parts.append(f"<p>{_img_tag(a['cover'])}</p>")

    if o.get("draw"):
        parts.extend(f"<p>{_img_tag(src)}</p>" for src in o["draw"])

    if o.get("article"):
        a = o["article"]
        link = _abs_url(a.get("jump", ""))
        title = _esc(a.get("title", ""))
        parts.append(f'<p>文章：<a href="{_esc(link)}">{title}</a></p>' if link
                     else f"<p>文章：{title}</p>")
        if a.get("desc"):
            parts.append(f"<p>{_text_html(a['desc'])}</p>")
        parts.extend(f"<p>{_img_tag(c)}</p>" for c in a.get("covers") or [])

    if o.get("opus"):
        a = o["opus"]
        if a.get("title"):
            link = _abs_url(a.get("jump", ""))
            title = _esc(a["title"])
            parts.append(f'<p><a href="{_esc(link)}">{title}</a></p>' if link else f"<p>{title}</p>")
        if a.get("summary"):
            parts.append(f"<p>{_text_html(a['summary'])}</p>")
        parts.extend(f"<p>{_img_tag(p)}</p>" for p in a.get("pics") or [])

    if o.get("common"):
        a = o["common"]
        link = _abs_url(a.get("jump", ""))
        title = _esc(a.get("title", ""))
        if title:
            parts.append(f'<p><a href="{_esc(link)}">{title}</a></p>' if link else f"<p>{title}</p>")
        if a.get("desc"):
            parts.append(f"<p>{_text_html(a['desc'])}</p>")
        if a.get("cover"):
            parts.append(f"<p>{_img_tag(a['cover'])}</p>")

    if o.get("orig"):
        name = _esc(o["orig"].get("name", ""))
        inner = _content_html(o["orig"])
        parts.append(
            f"<blockquote><p>转发自 @{name}</p>{inner}</blockquote>"
        )
    return "".join(parts)


def _first_line(s: str, limit: int = 80) -> str:
    for line in (s or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""


def _title(o: dict) -> str:
    archive = o.get("archive") or {}
    article = o.get("article") or {}
    opus = o.get("opus") or {}
    common = o.get("common") or {}
    if archive.get("title"):
        # 投稿视频：标题直接是「作者 + 空格 + 视频标题」，不带动作前缀
        return f"{o.get('name', '')} {archive['title']}".strip()
    if article.get("title"):
        return "发布了文章：" + article["title"]
    if opus.get("title"):
        return opus["title"]
    if common.get("title"):
        return common["title"]
    line = _first_line(_dynamic_text(o))
    if line:
        return line
    pics = _pic_urls(o)
    if pics:
        return f"发布了 {len(pics)} 张图片"
    if o.get("orig"):
        orig_line = _first_line(_dynamic_text(o["orig"]))
        if orig_line:
            return "转发：" + orig_line
        return "转发自 @" + (o["orig"].get("name") or "未知")
    return "动态"


@register
class BilibiliProvider(Provider):
    type = "bilibili"
    browser_group = "www.bilibili.com"
    lightweight_url = BILIBILI_LIGHT_URL
    description = "B 站动态（关注动态 / UP 主空间）"

    def __init__(self, options=None, common=None):
        super().__init__(options, common)
        # Store 合并时会用上轮锁定的全文覆盖摘要。保留本轮未合并的版本，
        # 仅当源文本真的编辑过时取回摘要，以它为准重新匹配全文。
        self._incoming: dict[str, Item] = {}
        self._gap_update: dict | None = None
        self._force_cursor: tuple[int, str] | None = None

    def _space_uid(self) -> str:
        mode = self.opt("mode", "feed")
        if mode == "feed":
            return ""
        if mode != "space":
            raise ValueError("bilibili: options.mode 需要是 feed 或 space")
        uid = str(self.require("uid")).strip()
        if not re.fullmatch(r"[1-9][0-9]*", uid):
            raise ValueError("bilibili: options.uid 需要是正整数")
        return uid

    def _player_origin(self) -> str:
        origin = str(self.opt("player_origin", "")).rstrip("/")
        if not valid_player_origin(origin):
            raise ValueError("player_origin 需配置 Tailscale Serve 的 HTTPS 地址")
        return origin

    def validate_options(self) -> None:
        self._space_uid()
        if _player_style(self.opt("embed_player", "mobile")) == "self_hosted":
            self._player_origin()

    def page_url(self) -> str:
        uid = self._space_uid()
        return f"https://space.bilibili.com/{uid}/dynamic" if uid else "https://t.bilibili.com/"

    def _page_url(self, page: int, offset: str | None) -> str:
        if uid := self._space_uid():
            url = f"{API_SPACE}?host_mid={uid}&timezone_offset=-480&{OPUS_FEATURES}"
        else:
            url = f"{API_FEED}?timezone_offset=-480&type=all&page={page}&{OPUS_FEATURES}"
        if offset:
            url += "&offset=" + quote(offset, safe="")
        return url

    def _saved_gap(self, marker: Item | None) -> dict:
        gap = marker.extra.get("scan_gap") if marker else None
        if not (isinstance(gap, dict) and gap.get("uid") == self._space_uid()
                and type(gap.get("until")) is int and gap["until"] >= 0
                and isinstance(gap.get("id"), str) and gap["id"].startswith("bilibili:")):
            return {}
        if (isinstance(gap.get("offset"), str) and gap["offset"]
                and type(gap.get("page")) is int and gap["page"] > 1):
            return gap
        # 游标损坏仍可保留边界，从本轮首页自然翻页重新取得游标。
        return {key: gap[key] for key in ("uid", "until", "id")}

    def fetch(self, bridge: Bridge, known_ids: set[str]) -> list[Item]:
        self._incoming.clear()
        self._gap_update = None
        self._force_cursor = None
        max_pages = int(self.opt("max_pages", 3))
        items: list[Item] = []
        history = [i for i in self.previous_items
                   if i.id in known_ids and i.extra.get("kind") != IMAGE_DIGEST_KIND]
        head = history[0] if history else None
        # 强刷可能带回新头条，未完成的游标仍在上一次正常刷新的头条上。
        marker = next((i for i in history if i.extra.get("scan_gap")), None)
        gap = self._saved_gap(marker)
        until = _history_stamp(head)
        fallback = None
        connected = backfill = False
        page = 1
        offset: str | None = None
        offsets: set[str] = set()

        for request in range(1, max_pages + 1):
            if offset:
                offsets.add(offset)
            code = EXTRACT_JS.replace("__URL__", self._page_url(page, offset))
            result = self._evaluate_list(bridge, code)
            if not isinstance(result, dict):
                raise RuntimeError(f"B 站动态列表格式不正确（第 {page} 页）")
            if not result.get("ok"):
                if fallback and (result.get("code") == -400 or result.get("status") == 400):
                    gap = fallback
                    break
                detail = result.get("message") or result.get("error") or result
                raise RuntimeError(f"B 站接口返回异常（第 {page} 页）: {detail}")

            raw_items = result.get("items")
            if not isinstance(raw_items, list):
                raise RuntimeError(f"B 站动态列表格式不正确（第 {page} 页）")
            if not raw_items:
                if backfill and not result.get("has_more"):
                    gap = {}
                elif fallback:
                    gap = fallback
                elif head and offset and not connected and result.get("has_more"):
                    raise RuntimeError("B 站动态翻页返回空页，尚未接上历史，保留上轮状态")
                break

            # 翻页时可能遇到相同的置顶或重叠记录。保留靠前的新版本，
            # 但仍返回已在 state 中的动态，才能刷新正文和卡片。
            rows, reached = _page_rows(raw_items, gap if backfill else {})
            last_id = next(reversed(rows), "")
            unseen = [row for key, row in rows.items() if key not in self._incoming]
            items.extend(self._to_item(row) for row in unseen)
            if reached or not result.get("has_more"):
                gap = {}
                break
            tail_stamp = _history_stamp(self._incoming.get(last_id))
            # 窗口小于一页时，页尾可能早已滚出 state，仍可通过上轮头条衔接。
            # 如果页尾比该头条还新，说明头条很可能被置顶，不能跳过中间页。
            connected |= last_id in known_ids or bool(
                head and head.id in rows and (tail_stamp == until or 0 < tail_stamp < until)
            )
            next_offset = str(result.get("offset") or "")
            if fallback and (not next_offset or next_offset in offsets
                             or (not unseen and next_offset == fallback["offset"])):
                # 服务端忽略旧游标或原地打转，回到本次首页提供的游标。
                gap = fallback
                break
            fallback = None
            if not backfill and gap and connected:
                # 每轮先取新动态，接上上轮头部后才把剩余页数用于补查。
                # offset 是不透明游标，feed 接口还需要接续上次的页码。
                if request == max_pages:
                    break
                page += 1
                offset = next_offset
                if gap.get("offset") and gap["offset"] not in offsets:
                    if next_offset and gap["offset"] != next_offset:
                        fallback = dict(gap, page=page, offset=next_offset)
                    page, offset = gap["page"], gap["offset"]
                if not offset or offset in offsets:
                    break
                backfill = True
                continue
            if not gap and rows and rows.keys() <= known_ids:
                break
            offset = next_offset
            if not offset or offset in offsets:
                if head and not connected:
                    raise RuntimeError("B 站动态翻页游标无效，尚未接上历史，保留上轮状态")
                break
            page += 1
            if request == max_pages and items:
                if not head:
                    # --force 抓取时看不到历史，在 postprocess 恢复旧状态后处理。
                    self._force_cursor = (page, offset)
                    break
                if backfill:
                    gap = dict(gap, page=page, offset=offset)
                elif not connected and (max_pages > 1 or gap):
                    # 又有一批新内容挤满窗口时从较新的缺口接着补，保留最早的边界。
                    if not tail_stamp or tail_stamp >= until:
                        gap = dict(gap or {"uid": self._space_uid(), "until": until, "id": head.id},
                                   page=page, offset=offset)

        if items and (gap or marker):
            self._gap_update = gap
            if marker and marker.id in self._incoming:
                self._incoming[marker.id].extra["scan_gap"] = None
            items[0].extra["scan_gap"] = gap or None
        return items

    def _place_gap(self, merged: list[Item]) -> None:
        if self._force_cursor and self.previous_items:
            # 强刷只接续此前未完成的缺口，不额外扩大历史范围。若新动态已
            # 挤满强刷的全部页数，不能沿用更老的游标跳过中间这段。
            marker = next((i for i in self.previous_items if i.extra.get("scan_gap")), None)
            if gap := self._saved_gap(marker):
                page, offset = self._force_cursor
                tail = next(reversed(self._incoming.values()))
                if all(i.id != tail.id for i in self.previous_items):
                    gap = dict(gap, page=page, offset=offset)
                self._gap_update = gap
        if self._gap_update is not None:
            # 合并后重新定位最新真实动态，避免置顶、合集或回退旧版使游标丢失。
            for item in merged:
                item.extra.pop("scan_gap", None)
            head = next((i for i in merged if i.extra.get("kind") != IMAGE_DIGEST_KIND), None)
            if head and self._gap_update:
                head.extra["scan_gap"] = self._gap_update

    def _to_item(self, o: dict) -> Item:
        item = Item(
            id=f"bilibili:{o.get('id')}",
            title=_title(o),
            link=DYNAMIC_URL + str(o.get("id", "")),
            author=o.get("name", ""),
            published=_published(o.get("ts")),
            content=_content_html(o),
            extra={
                "type": o.get("type", ""),
                "mid": o.get("mid", 0),
                "face": o.get("face", ""),
                "bvids": _bvids(o),
                "self_repost": _is_self_repost(o),
                "image_only": _is_image_only(o),
            },
        )
        # 无标题的转发原文没有 <a href="/opus/…">，不能用转发本身的动态号补全文。
        orig = o.get("orig") or {}
        if (orig.get("type") in OPUS_TYPES and orig.get("id")
                and _dynamic_text(orig).rstrip().endswith("...")):
            item.extra["orig_opus_id"] = str(orig["id"])
        # 链接和图片 CDN 主机变化不会误触发全文重抓，保留正文里的空格和换行。
        text = html.unescape(re.sub(r"<[^>]+>", "\n", item.content))
        item.extra["source_text_hash"] = hashlib.sha256(text.encode()).hexdigest()
        self._incoming[item.id] = item
        return item

    def _digest_max_age_s(self) -> float:
        """图片动态攒不满 size 时的兜底有效期（小时），0 = 不兜底（一直攒着）。"""
        try:
            hours = float(self.opt("image_digest_max_age_hours", 24))
        except (TypeError, ValueError):
            hours = 24.0
        return max(0.0, hours) * 3600

    def _digest_size(self) -> int:
        try:
            return max(0, int(self.opt("image_digest_size", 0)))
        except (TypeError, ValueError, OverflowError):
            return 0

    def trim_history(self, items: list[Item], limit: int) -> list[Item]:
        """尚未发出的合集队列最多额外保留 size - 1 条，防止被新动态挤掉。"""
        size = self._digest_size()
        if len(items) <= limit:
            return items
        if not size:
            # 先合并旧记录再按时间稳定排序时，同秒或都缺时间的旧头条会一直
            # 占住小窗口。只有裁剪处时间并列时，才参考接口本身从新到旧的顺序。
            if self._incoming and sort_key(items[limit - 1]) == sort_key(items[limit]):
                order = {key: n for n, key in enumerate(self._incoming)}
                items = sorted(items, key=lambda i: (-sort_key(i), order.get(i.id, len(order))))
            return items[:limit]
        window = []
        kept = set()
        slots = size - 1
        for item in items:
            # 同秒发布或缺失时间时，排序会把已有成员放在新动态前面。
            # 已排队的成员不能占掉新动态的位置，否则队列永远攒不满。
            if slots and "digest_pending_since" in item.extra:
                window.append(item)
                slots -= 1
            elif len(kept) < limit:
                window.append(item)
                kept.add(item.id)
            elif (item.extra.get("kind") == IMAGE_DIGEST_KIND
                  and kept.intersection(item.extra.get("digest_ids") or [])):
                # 合集与最新成员同一时间。如果裁剪线刚好落在二者之间，
                # 只留已隐藏的成员会让这篇合集在下一次无变化刷新时消失。
                window.append(item)
        return window

    def _apply_image_digest(
        self, items: list[Item], size: int, max_age_s: float, show_avatar: bool
    ) -> tuple[list[Item], list[Item], int, list[Item], list[Item]]:
        """把图片动态/转发攒成合集。

        返回（可见列表，本次新建的合集条目，收进合集的条数，还没发出去的存货，
        兜底时只有 1 条、改成按单条发出的那些）。

        - 这些条目自己不进 RSS（没并进合集的在里面等着，并过的也不单独出现）；
        - 攒够 size 条就出一批（先出旧的，合集内部再按从新到旧渲染）；
        - 不足 size 但最旧那条超过 max_age_s：有 2 条以上就照样出一批，
          只剩 1 条则按普通单条发出 —— 一条的「合集」没有意义，也避免读者看到
          「动态合集」里孤零零一条；
        - 第四个返回值是发完这批之后还在攒的那些，调用方用来报告队列状态。
        """
        image_items = [i for i in items if _item_is_digestable(i)]
        alone = [i for i in image_items if i.extra.get("digest_alone")]
        visible = [i for i in items if not _item_is_digestable(i)] + alone
        pending = sorted(
            (
                i for i in image_items
                if not i.extra.get("digest_member")
                and not i.extra.get("digest_alone")
            ),
            key=sort_key,
        )

        end = len(pending) // size * size
        new = [_build_digest(pending[n:n + size], show_avatar) for n in range(0, end, size)]
        pending = pending[end:]
        lone: list[Item] = []
        if pending and max_age_s > 0 and _oldest_age(pending) >= max_age_s:
            if len(pending) == 1:
                # 一条不值得叫「合集」：按普通单条发出去，下轮不再当成在攒的。
                pending[0].extra["digest_alone"] = True
                if "digest_pending_since" in pending[0].extra:
                    pending[0].extra["held"] = True  # CLI 将本次首次发布计为新增
                lone.append(pending[0])
                visible.append(pending[0])
            else:
                new.append(_build_digest(pending, show_avatar))
            pending = []  # 这批发完了（或者这条单发了），不再是「在攒」
        grouped = len(image_items) - len(alone) - len(lone)
        return visible + new, new, grouped, pending, lone

    # ---------- 全文 ----------

    def _filter_dynamics(self, items: list[Item], bridge: Bridge) -> list[Item]:
        items = super().postprocess(items, bridge)
        if self.opt("filter_self_repost", True):
            items = self.drop_unless(
                items, lambda i: not _item_is_self_repost(i), "转发自本人（filter_self_repost）"
            )
        return items

    def _prepare_edits(self, items: list[Item], grouped: bool) -> dict[str, Item]:
        """同一动态换了正文就重新补全。返回更新失败时可继续发布的旧版本。"""
        previous = {i.id: i for i in self.previous_items}
        fallback = {}
        for index, item in enumerate(items):
            old = previous.get(item.id)
            if not old:
                continue
            pending = item.extra.pop("edit_retry", None)
            fresh = self._incoming.get(item.id)
            # 上次没补上，动态可能已不在这轮的增量页中，仍要继续处理。
            if fresh is None and Item.valid_record(pending) and pending["id"] == item.id:
                fresh = Item.from_dict(pending)
            if fresh is None or _same_source(old, fresh):
                continue

            candidate = fresh.detached()
            candidate.extra.pop("scan_gap", None)
            if not old.extra.get("held") and "digest_pending_since" not in old.extra:
                snapshot = old.detached()
                snapshot.extra["edit_retry"] = candidate.to_dict()
                if grouped and item.extra.get("digest_member"):
                    # 已发布的合集是快照。保持成员与已有合集一致，不反复补全文，
                    # 关闭合集后仍可恢复编辑过的新版本。
                    snapshot.extra["digest_member"] = True
                    items[index] = snapshot
                    continue
                fallback[item.id] = snapshot
            # 只清理上一版的全文缓存，保留 GUID、单发标记和合集排队时间。
            for key in ("fulltext", "content_locked", "orig_opus_id"):
                item.extra.pop(key, None)
            candidate.extra = {**item.extra, **candidate.extra}
            items[index] = candidate
        return fallback

    def _enrich_fulltext(
        self, items: list[Item], bridge: Bridge, *, skip_members: bool = False,
        fallback: dict[str, Item] | None = None,
    ) -> list[Item]:
        """同篇 opus 的多个转发只请求一次，逐条核对摘要，只替换截断的段落。

        还在重试的条目必须在合成前扣下。合集内容一经发布就不会重新生成，
        此时把半截摘要放进去，以后即使成员自己补全了也无法更新阅读器。
        """
        budget = int(self.opt("max_fulltext_per_run", 30))
        if budget <= 0:
            return items
        todo: dict[str, list[tuple[Item, re.Match]]] = {}
        for item in items:
            if item.extra.get("fulltext") or item.extra.get("kind"):
                continue
            if skip_members and item.extra.get("digest_member"):
                continue
            found = _truncated_para(item)
            if found:
                para, url = found
                todo.setdefault(url, []).append((item, para))
        if not todo:
            return items

        total = min(len(todo), budget)
        print(f"    [全文] 待补 {len(todo)} 篇，本次最多处理 {total} 篇")
        for n, (url, rows) in enumerate(islice(todo.items(), budget), 1):
            try:
                result = bridge.evaluate(FULLTEXT_JS.replace("__URL__", url))
            except BridgeError as exc:
                print(f"    [全文] WebBridge 不可用，余下的留待下轮：{exc}", file=sys.stderr)
                break
            if not isinstance(result, dict) or not result.get("ok"):
                detail = result.get("error") if isinstance(result, dict) else None
                print(f"    [全文] 失败 {url}: {detail or result}", file=sys.stderr)
                # 页面确实没有正文或已经删除才发摘要。网络超时、限流、
                # 服务端故障均不能说明没有全文，仍保留重试机会。
                if isinstance(result, dict) and result.get("status") in (200, 404, 410):
                    for item, _ in rows:
                        item.extra["fulltext"] = True
                continue
            if not isinstance(result.get("html"), str):
                print(f"    [全文] 失败 {url}: 正文格式不正确", file=sys.stderr)
                continue
            body = _clean_opus_html(result["html"])
            text = _text_of_html(body)
            for item, para in rows:
                # 摘要在图片位置带 [图片]，页面 SSR 正文没有这个占位符。
                head = _text_of_html(para.group(1)).replace("[图片]", "").removesuffix("...")
                # 编辑可能只发生在摘要后半段，旧版缓存的前 80 字也会吻合。
                prefix = head if fallback and item.id in fallback else head[:80]
                if head and len(text) >= len(head) and text.startswith(prefix):
                    item.content = item.content[:para.start()] + body + item.content[para.end():]
                    item.extra["fulltext"] = True
                    item.extra["content_locked"] = True
                    got = f"{len(body)} 字符"
                else:
                    got = "页面正文对不上，原样保留（下轮重试）"
                print(f"    [全文] {n}/{total} {item.id} ({got})")

        hidden = set()
        for rows in todo.values():
            for item, _ in rows:
                if fallback and item.id in fallback and not item.extra.get("content_locked"):
                    # 未拿到编辑版的完整正文，标题和正文一起回退。下次继续尝试，
                    # 不把已发布文章从 RSS 撤下，也不把编辑当成新条目提醒。
                    old = fallback[item.id]
                    item.title, item.link, item.author = old.title, old.link, old.author
                    item.published, item.content, item.extra = old.published, old.content, old.extra
                    # 新稿通过筛选并不代表旧稿也符合当前规则。
                    if not self._filter_dynamics([item], bridge):
                        hidden.add(item.id)
                elif not item.extra.get("fulltext"):
                    item.extra["held"] = True
                    self.held_ids.add(item.id)
        if self.held_ids:
            print(f"    [全文] {len(self.held_ids)} 条正文还是截断的，本轮先不发（补上再发）")
        if hidden or self.held_ids:
            hidden.update(self.held_ids)
            return [i for i in items if i.id not in hidden]
        return items

    def absorbed_ids(self, items: list[Item]) -> set[str]:
        """合集成员的正文已经在合集条目里了，它们滚出窗口时不用再单独归档一份。"""
        # digest_member 是为了「合集被裁掉、成员还在」的情况：内容已经在（归档里的）
        # 合集条目中，这里也不该再单独归档一份。
        # 这轮滚出窗口的成员已经不在 items 里，必须从上一轮快照认出来。
        return _digested_ids(items) | _digested_ids(self.previous_items) | {
            i.id for batch in (self.previous_items, items) for i in batch
            if i.extra.get("digest_member")
        }

    def postprocess(self, items: list[Item], bridge: Bridge) -> list[Item]:
        # items 是 cli 之后要落盘的那个列表（store.save(merged)），
        # 新建的合集必须留在里面，否则下次运行看不到 digest_ids，同一批图片会被重复合成。
        merged = items
        digest_size = self._digest_size()
        if digest_size:
            # 老合集还没写 digest_member。已发布的成员无需再补全文或参与分批。
            digested = _digested_ids(merged)
            for item in merged:
                if item.id in digested:
                    item.extra["digest_member"] = True
        fallback = self._prepare_edits(merged, bool(digest_size))
        items = self._filter_dynamics(items, bridge)

        self.held_ids.clear()
        if self.opt("fulltext", True):
            items = self._enrich_fulltext(items, bridge, skip_members=bool(digest_size),
                                          fallback=fallback)

        show_avatar = bool(self.opt("show_avatar", True))
        self.grouped_items = 0
        new_digests: list[Item] = []
        pending: list[Item] = []
        lone: list[Item] = []
        max_age_s = self._digest_max_age_s()
        if digest_size > 0:
            # 开了合集：图片动态和转发一律进合集，filter_image_only 不再参与
            (
                items, new_digests, self.grouped_items, pending, lone
            ) = self._apply_image_digest(items, digest_size, max_age_s, show_avatar)
        elif self.opt("filter_image_only", True):
            items = self.drop_unless(
                items, lambda i: not _item_is_image_only(i), "纯图动态（filter_image_only）"
            )

        # 只保留实际待发成员的排队时间。已合成、已单发或被新规则过滤的
        # 条目不再占队列位置，下一轮可以正常滚出 history。
        queued = {i.id for i in pending}
        now = int(time.time())
        for item in merged:
            if item.id in queued:
                # 全文已就绪，由合集队列接管。超时单发时再标记首次发布。
                item.extra.pop("held", None)
                item.extra.setdefault("digest_pending_since", now)
            else:
                item.extra.pop("digest_pending_since", None)

        self.derived_items = len(new_digests)
        if new_digests:
            merged.extend(new_digests)
            merged.sort(key=sort_key, reverse=True)
            for d in new_digests:
                print(f"    [动态合集] 合成 {len(d.extra['digest_ids'])} 条：{d.title}")

        for i in lone:
            print(f"    [动态合集] 只剩 1 条，按单条发出：{i.author or i.title}")

        # 老合集是「从旧到新」渲染的：切回一条条动态反转一次，之后不再动。
        for item in items:
            if item.extra.get("kind") != IMAGE_DIGEST_KIND or item.extra.get("newest_first"):
                continue
            reordered = _reorder_digest_content(
                item.content, len(item.extra.get("digest_ids") or [])
            )
            if reordered is not None:
                item.content = reordered
                item.extra["newest_first"] = True

        if digest_size > 0 and pending:
            # 有在攒的才报队列：合集是「攒够才发」，有队列就该看得见；攒空时没啥可说的
            note = f"在攒 {len(pending)}/{digest_size} 条"
            note += f"（还差 {digest_size - len(pending)} 条）"
            hours = _oldest_age(pending) / 3600
            note += f"；最旧一条 {hours:.1f}h 前"
            note += (f"，满 {max_age_s / 3600:g}h 也会照样发"
                     if max_age_s > 0 else "，不兜底（攒满才发）")
            print(f"    [动态合集] {note}")

        # 头像和播放器在这里加/摘，而不是抓取时定死 —— 这样改开关立刻生效，
        # 不用重抓（两个操作都是幂等的：先摘掉旧的，再按当前开关加回去）。
        # 合集条目也照走一遍：它正文里那些「作者 · 时间」头行不会被 _AVATAR_RE 匹配
        # （那个正则要求 <p> 里只有头像），播放器则会按正文里的视频链接补进转发条目。
        style = _player_style(self.opt("embed_player", "mobile"))
        origin, key = "", b""
        if style == "self_hosted":
            origin = self._player_origin()
            key = read_player_key(Path(self.opt("player_key_file", "~/.config/localrss/bili-player.key")))
        for item in items:
            _apply_avatar(item, show_avatar)
            _apply_player(item, style, origin, key)

        self._place_gap(merged)

        # 只在 RSS 输出时排版，旧合集也能生效。state 保留原图段落供过滤、合成和归档。
        visible = sorted(items, key=sort_key, reverse=True)
        for index, item in enumerate(visible):
            content, count = _IMAGE_RUN_RE.subn(_image_grid, item.content)
            if count:
                visible[index] = replace(item, content=content)
        return visible
