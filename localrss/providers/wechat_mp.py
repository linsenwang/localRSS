"""微信公众号推送 provider（读本地微信数据库，不需要浏览器）。

数据来自 WeChat 4.x 解密后的 `wechat_decrypted/message/biz_message_*.db`：
每个公众号在库里是一张 `Msg_<md5(username)>` 表，图文消息的 `message_content`
是 zstd 压缩的 appmsg XML，标题和文章链接都在里面。
新版订阅号信息流有些文章只有聚合摘要，另从微信公开合集、分享缓存和
微信进程内存里的订阅号信息流补齐。

默认还会用文章链接抓一次正文（`options.fulltext`），正文缓存在 state 里，
每条只抓一次。`options.db_dir` 指向解密的 wechat 目录。
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

from ..bridge import Bridge
from ..models import Item, sort_key
from . import _wechat_albums as albums
from . import register
from .base import Provider

#: local_type 的低 32 位是消息大类，49 = appmsg（公众号图文/链接卡片）。
#: 高位是微信自己塞的标志位，直接比 49 会漏掉全部图文消息。
APP_MSG_TYPE = 49

_RE_APPMSG = re.compile(r"<appmsg\b.*?</appmsg>", re.S)
_RE_TITLE = re.compile(r"<title><!\[CDATA\[(.*?)\]\]></title>", re.S)
_RE_TITLE_PLAIN = re.compile(r"<title>(.*?)</title>", re.S)
_RE_URL = re.compile(
    r"<url><!\[CDATA\[(https?://mp\.weixin\.qq\.com/[^\]]+)\]\]>", re.S
)
_RE_WS = re.compile(r"\s+")
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

#: 抓正文时用的 UA：默认的 Python-urllib 会被微信拦。
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

#: 正文里直接丢掉整个子树的标签（脚本、视频播放器这类阅读器也不认）。
_SKIP_TAGS = {
    "script", "style", "iframe", "video", "audio", "svg", "button",
    "form", "noscript", "mpvoice", "mpvideo", "qqmusic",
}
#: 保留的标签；其余（section/div/span 等排版壳）拆掉，只留里面的文字。
_KEEP_TAGS = {
    "p", "br", "strong", "b", "em", "i", "u", "s", "blockquote",
    "ul", "ol", "li", "h1", "h2", "h3", "h4", "h5", "h6", "a", "img",
    "table", "thead", "tbody", "tr", "td", "th", "code", "pre", "hr",
    "sub", "sup",
}
_VOID_TAGS = {"br", "img", "hr"}
_BLOCK_TAGS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "tr", "pre"}

#: 这些提示说明文章本身没了，重试也没用；"环境异常" 是风控，下一轮还会再试。
_GONE_HINTS = (
    "该内容已被发布者删除",
    "已被发布者删除",
    "此内容因违规无法查看",
    "帐号已被屏蔽",
    "该公众号已迁移",
)


class ContentUnavailable(Exception):
    """文章页明确说了内容没了（删除/违规），不是网络问题。"""


class _ArticleSanitizer(HTMLParser):
    """把 #js_content 里那坨带内联样式的 section 洗成阅读器能看的 HTML。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[tuple[str, str | None]] = []
        self.skip = 0

    def _img(self, attrs: dict) -> str:
        src = attrs.get("data-src") or attrs.get("src") or ""
        if not src:
            return ""
        out = f'<img src="{html.escape(src, quote=True)}"'
        if attrs.get("alt"):
            out += f' alt="{html.escape(attrs["alt"], quote=True)}"'
        return out + ">"

    def handle_starttag(self, tag, attrs):
        if self.skip:
            self.stack.append((tag, None))
            return
        if tag in _SKIP_TAGS:
            self.skip += 1
            self.stack.append((tag, None))
            return
        if tag == "img":
            out = self._img(dict(attrs))
            if out:
                self.out.append(out)
                self.stack.append((tag, "img"))
            else:
                self.stack.append((tag, None))
            return
        if tag == "a":
            href = (dict(attrs).get("href") or "").strip()
            if href.startswith(("http://", "https://")):
                self.out.append(f'<a href="{html.escape(href, quote=True)}">')
                self.stack.append((tag, "a"))
            else:
                self.stack.append((tag, None))
            return
        if tag in _KEEP_TAGS:
            self.out.append(f"<{tag}>")
            self.stack.append((tag, tag))
            return
        self.stack.append((tag, None))

    def handle_startendtag(self, tag, attrs):
        if self.skip:
            return
        if tag == "img":
            self.out.append(self._img(dict(attrs)))
        elif tag == "br":
            self.out.append("<br>")
        elif tag == "hr":
            self.out.append("<hr>")

    def handle_endtag(self, tag):
        # HTMLParser 偶尔会给出没配对的结束标签，按最近的同名开标签收尾。
        idx = next(
            (k for k in range(len(self.stack) - 1, -1, -1) if self.stack[k][0] == tag),
            None,
        )
        if idx is None:
            return
        while len(self.stack) > idx:
            orig, emitted = self.stack.pop()
            if orig in _SKIP_TAGS:
                self.skip = max(0, self.skip - 1)
            elif emitted and emitted not in _VOID_TAGS:
                self.out.append(f"</{emitted}>")
                if emitted in _BLOCK_TAGS:
                    self.out.append("\n")

    def handle_data(self, data):
        if self.skip or not data:
            return
        text = _RE_WS.sub(" ", data)
        if text:
            self.out.append(html.escape(text))


def _js_content(page: str) -> str | None:
    """取出 <div id="js_content"> 的内部 HTML（里面还有嵌套 div）。"""
    marker = re.search(r"""id=["']js_content["']""", page)
    if marker is None:
        return None
    start = page.rfind("<div", 0, marker.start())
    if start < 0:
        return None
    depth = 0
    for m in re.finditer(r"<(/?)div\b[^>]*>", page[start:], re.I):
        depth += -1 if m.group(1) else 1
        if depth == 0:
            outer = page[start:start + m.end()]
            return outer[outer.find(">") + 1:outer.rfind("</div>")]
    return None


def _sanitize(fragment: str) -> str:
    parser = _ArticleSanitizer()
    parser.feed(fragment)
    parser.close()
    text = "".join(parser.out)
    text = re.sub(r"<p>\s*(?:<br>)?\s*</p>", "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _download(url: str, *, timeout: int = 30) -> str:
    req = Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept-Encoding": "identity",
        },
    )
    with urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _article_html(page: str) -> str:
    """返回洗好的正文；文章被删/违规时抛 ContentUnavailable。"""
    body = _js_content(page)
    if body is None:
        for hint in _GONE_HINTS:
            if hint in page:
                raise ContentUnavailable(hint)
        raise RuntimeError("页面里没有 js_content（可能触发了微信的环境异常验证）")
    return _sanitize(body)


def _zstd() -> str:
    return shutil.which("zstd") or "/opt/homebrew/bin/zstd"


def _decode(raw, compression) -> str:
    """message_content 可能是明文 TEXT，也可能是 zstd 压缩的 BLOB。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if compression == 4 or raw[:4] == _ZSTD_MAGIC:
        proc = subprocess.run([_zstd(), "-d", "-c"], input=raw, capture_output=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"zstd 解压失败：{proc.stderr.decode('utf-8', 'replace').strip()}"
            )
        return proc.stdout.decode("utf-8", "replace")
    return raw.decode("utf-8", "replace")


def _title(text: str) -> str:
    return _RE_WS.sub(" ", html.unescape(text or "")).strip()


def _link(url: str) -> str:
    url = url.strip()
    if url.endswith("#rd"):
        url = url[:-3]
    return url


_KEEP_PARAMS = ("__biz", "mid", "idx", "sn")


def _canonical_link(url: str) -> str:
    """同一篇文章的稳定标识：chksm/scene/xtrack 这些参数会变，不能参与去重。

    `http://` / `https://` 也得归一：推送消息里给的是 http，从分享缓存里
    拿到的是 https，同一个 sn 会因此被当成两篇文章。
    """
    parts = urlsplit(url.strip())
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    keep = {k: query[k] for k in _KEEP_PARAMS if k in query}
    return urlunsplit(
        ("https", parts.netloc.lower(), parts.path,
         urlencode(keep) if keep else parts.query, "")
    )


def _keep_rank(item: Item) -> tuple[bool, bool, bool]:
    """重复条目里留哪条的优先级：消息库里的 > 本轮抓到的 > 有正文的。"""
    return (
        not item.extra.get("webview_only"),
        bool(item.extra.get("from_fetch")),
        bool(item.content),
    )


def _articles(content: str) -> list[tuple[str, str]]:
    """从一条 appmsg 里取全部 (标题, 文章链接)。

    多图文推送是“一个 <appmsg> 里挂一串 <item>”（界面上显示“余下 N 篇”），
    不是多条消息；只取 <appmsg> 顶层的 title/url 会漏掉第 2 篇及以后。
    """
    blocks = _RE_APPMSG.findall(content) or [content]
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(title: str, url: str) -> None:
        link = _link(url)
        key = _canonical_link(link)
        if link and key not in seen:
            seen.add(key)
            found.append((title, link))

    for block in blocks:
        items = re.findall(r"<item>(.*?)</item>", block, re.S)
        if items:
            for item in items:
                url_match = _RE_URL.search(item)
                if url_match is None:
                    continue
                title_match = _RE_TITLE.search(item) or _RE_TITLE_PLAIN.search(item)
                add(_title(title_match.group(1)) if title_match else "",
                    url_match.group(1))
            continue

        url_match = _RE_URL.search(block)
        if url_match is None:
            continue
        title_match = _RE_TITLE.search(block) or _RE_TITLE_PLAIN.search(block)
        add(_title(title_match.group(1)) if title_match else "", url_match.group(1))
    return found


@register
class WechatMpProvider(Provider):
    type = "wechat_mp"
    description = "微信公众号推送（本地微信数据库，标题 + 链接 + 正文）"
    needs_browser = False

    def page_url(self) -> str:
        return "https://mp.weixin.qq.com/"

    def setup(self, bridge: Bridge | None) -> None:
        self.helper_busy = False
        # 扫描只写独立的 JSON 缓存，和数据库刷新互不依赖。两者结束后再读库、去重。
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="wechat") as pool:
            scan = pool.submit(self._scan_memory)
            self._refresh_db()
            self._trigger_helper()
            scan.result()

    def _trigger_helper(self) -> None:
        """让 launchd 里的专用 helper 现在就解密，并等它跑完再读库。

        不依赖“提前几分钟”的对齐：pm2 这边一启动就 kickstart，helper 解完才继续，
        所以读到的一定是刚刷新过的库。helper 卡住（授权弹窗）时最多等
        `refresh_db.helper_timeout` 秒，然后本轮不读库（避免读到写了一半的文件）。
        """
        cfg = self.opt("refresh_db")
        if not isinstance(cfg, dict) or not cfg.get("trigger", True):
            return
        if cfg.get("enabled", True):
            # provider 自己已经解密过了，不用再叫 helper
            return

        helper = Path(
            str(cfg.get("helper") or "/usr/local/libexec/wechat-refresh/wechat-refresh")
        ).expanduser()
        if not helper.exists():
            print(f"    [微信] 找不到 helper：{helper}（先跑 tools/install_wechat_refresh.py）",
                  file=sys.stderr)
            return

        uid = os.getuid()
        label = "com.localrss.wechat-refresh"
        subprocess.run(
            ["launchctl", "kickstart", f"gui/{uid}/{label}"],
            capture_output=True, text=True,
        )

        deadline = time.monotonic() + float(cfg.get("helper_timeout") or 75)
        start = time.monotonic()
        seen = False
        while time.monotonic() < deadline:
            running = subprocess.run(
                ["pgrep", "-f", str(helper)], capture_output=True
            ).returncode == 0
            if running:
                seen = True
            elif seen:
                return
            elif time.monotonic() - start > 10:
                print("    [微信] helper 没有启动，继续用现有数据库", file=sys.stderr)
                return
            time.sleep(0.3)

        if subprocess.run(["pgrep", "-f", str(helper)], capture_output=True).returncode == 0:
            print("    [微信] helper 还在解密，本轮先不读库（避免读到写了一半的文件）",
                  file=sys.stderr)
            self.helper_busy = True

    def _refresh_db(self) -> None:
        """可选：先从微信原始库重新解密一遍，再读。

        `options.refresh_db` 里给出 decrypt_db.py 的 python / script / keys，
        用 --skip-unchanged 增量解密（源库没变的会直接跳过，通常 1~3 秒）。
        失败不致命 —— 继续用 db_dir 里现有的数据，下一轮再来。
        """
        cfg = self.opt("refresh_db")
        if not cfg:
            return
        if not isinstance(cfg, dict):
            print("    [微信] refresh_db 要写成 python/script/keys 三个键，跳过刷新",
                  file=sys.stderr)
            return
        if not cfg.get("enabled", True):
            # 交给 tools/install_wechat_refresh.py 装的 launchd helper 去跑：
            # 它的 TCC 责任进程是 helper 自己，不会以全局 node 的身份弹窗。
            return
        python = str(cfg.get("python") or sys.executable)
        script = str(cfg.get("script") or "")
        keys = str(cfg.get("keys") or "")
        if not script or not keys:
            print("    [微信] refresh_db 缺少 script/keys，跳过刷新", file=sys.stderr)
            return

        cmd = [
            python, script, "--keys", keys,
            "-o", str(self._db_dir()), "--skip-unchanged",
        ]
        timeout = int(cfg.get("timeout") or 60)
        print("    [微信] 先刷新解密数据库...")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            # 多半是卡在 macOS 的「node 想访问其他 App 的数据」授权弹窗上（锁屏时没人点）。
            # decrypt_db.py 一开始 glob/stat 微信原始库就会触发 TCC。
            print(
                "    [微信] 刷新超时（可能卡在 macOS 的『访问其他 App 的数据』弹窗上）。"
                "解锁后点一次『允许』即可，授权只覆盖微信的数据；"
                "不要给全局 node 加完全磁盘访问权限（所有 node 脚本都会继承）。"
                "本轮先用现有数据库。",
                file=sys.stderr,
            )
            return
        except Exception as e:
            print(f"    [微信] 刷新失败，继续用现有数据库：{e}", file=sys.stderr)
            return
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            print(f"    [微信] 刷新失败（退出码 {proc.returncode}），"
                  f"继续用现有数据库：{detail[-1] if detail else ''}", file=sys.stderr)
            return
        done = next(
            (ln.strip() for ln in reversed(proc.stdout.splitlines()) if "Done:" in ln),
            "",
        )
        print(f"    [微信] 已刷新（{done or '完成'}）")

    def keyword_text(self, item: Item) -> str:
        # 公众号正文里常夹带抽奖/广告/引用，关键词只看标题，避免误伤整篇文章
        return item.title or ""

    def postprocess(self, items: list[Item], bridge: Bridge | None) -> list[Item]:
        items = super().postprocess(items, bridge)
        if self.opt("fulltext", True):
            items = self._fulltext(items)
        cutoff = self._cutoff()
        if cutoff is not None:
            items = self.drop_unless(items, lambda i: not i.published or i.published >= cutoff,
                                     "打开的是窗口外的旧文章")
        return sorted(items, key=sort_key, reverse=True)

    def _fulltext(self, items: list[Item]) -> list[Item]:
        budget = int(self.opt("max_fulltext_per_run", 30))
        pending = [
            i for i in items
            if not i.extra.get("content_locked") and not i.extra.get("no_fulltext")
        ]
        if not pending or budget <= 0:
            return items

        todo = pending[:budget]
        pages = getattr(self, "_probed_pages", {})
        print(f"    [全文] 待补 {len(pending)} 篇，本次抓 {len(todo)} 篇")
        held: set[str] = set()
        for n, item in enumerate(todo, 1):
            try:
                # 首轮识别合集时可能刚取过同一页。
                page = pages.pop(_canonical_link(item.link), None) or _download(item.link)
                body = _article_html(page)
            except ContentUnavailable as e:
                # 文章被删/违规：重试也没用，标掉别再占配额，标题和链接照发
                item.extra["no_fulltext"] = True
                print(f"    [全文] {n}/{len(todo)} 原文不可用（{e}）：{item.title[:30]}")
            except Exception as e:
                # 网络/风控问题：这轮先不发，下一轮补上正文再放出去。
                # 发出去阅读器就按 guid 收下那条空的了，之后 feed 里补上正文也不会刷新
                # （见 README「阅读器那一侧的缓存」）。
                item.extra["fulltext_error"] = str(e)
                held.add(item.id)
                print(f"    [全文] {n}/{len(todo)} 失败，本轮先不发：{item.title[:30]}：{e}",
                      file=sys.stderr)
            else:
                if item.extra.get("webview_only"):
                    # enterid 是打开时间。按文章实际发布时间排序、裁窗。
                    stamp = re.search(r"""var (?:ct|create_time)\s*=\s*["'](\d{10})["']""", page)
                    if stamp:
                        item.published = datetime.fromtimestamp(int(stamp[1])).astimezone()
                item.content = body
                item.extra["fulltext"] = True
                # 告诉 Store：这条的 content 是最终版，别被下一轮重新渲染的空正文覆盖
                item.extra["content_locked"] = True
                item.extra.pop("fulltext_error", None)
                print(f"    [全文] {n}/{len(todo)} {item.author}（{len(body)} 字符）")
            if n < len(todo):
                time.sleep(random.uniform(0.4, 1.0))

        # 配额用完没轮到的也先扣住，等下一轮补上正文再发
        held.update(i.id for i in pending[budget:])
        for item in items:
            if item.id in held:
                # cli 靠这个标记识别「上一轮扣住、这一轮放出来」的条目
                item.extra["held"] = True
        self.held_ids = held
        if held:
            print(f"    [全文] {len(held)} 条正文还没到手，本轮先不发（补上再发）")
            items = [i for i in items if i.id not in held]
        return items

    def _cutoff(self):
        """只保留最近 `options.days` 天；days <= 0 表示不按时间截断。"""
        days = float(self.opt("days", 7) or 0)
        if days <= 0:
            return None
        return datetime.now().astimezone() - timedelta(days=days)

    def prune_superseded(self, items):
        """清掉滚出时间窗口的旧条目，并按文章身份合并重复推送。"""
        cutoff = self._cutoff()
        if cutoff is not None:
            # 点击可能比发文晚几天。缓存仍命中时暂存已识别的旧文，避免每轮重抓、归档。
            opened = getattr(self, "_recent_opens", set())
            items = [i for i in items if i.published is None or i.published >= cutoff
                     or _canonical_link(i.link) in opened]

        # 会话摘要只保存最后一次推送。入库时已校验来源，新摘要不能删掉旧文章。
        # 同一篇文章被推送两次时 chksm/scene（甚至 http/https）不同，URL 和 id
        # 都不一样；按 __biz/mid/idx/sn 收敛成一条。
        best: dict[str, Item] = {}
        order: list[str] = []
        for item in items:
            key = _canonical_link(item.link) if item.link else item.id
            kept = best.get(key)
            if kept is None:
                best[key] = item
                order.append(key)
                continue

            # 消息库里的那条（非 webview）发布时间才是真正的推送时间，优先保留；
            # 其次是本轮抓到的（from_fetch），这样旧解析规则留下的另一个链接会
            # 收敛到新链接，不会每轮都新增一条再归档一条；最后才看有没有正文。
            winner, loser = (
                (item, kept) if _keep_rank(item) > _keep_rank(kept) else (kept, item)
            )
            # 不管留下哪条，另一条抓到的正文和全文标记都带过去
            if not winner.content and loser.content:
                winner.content = loser.content
                for field in ("content_locked", "fulltext", "no_fulltext"):
                    if loser.extra.get(field):
                        winner.extra[field] = loser.extra[field]
            best[key] = winner
        return [best[key] for key in order]

    def _db_dir(self) -> Path:
        raw = self.require("db_dir")
        return Path(str(raw)).expanduser().resolve()

    def _accounts(self, db_dir: Path) -> dict[str, str]:
        """username -> 昵称。contact.db 是主来源，session.db 补已删联系人的公众号。"""
        names: dict[str, str] = {}
        contact = db_dir / "contact" / "contact.db"
        if contact.exists():
            with closing(sqlite3.connect(f"file:{contact}?mode=ro", uri=True)) as con:
                for username, nick in con.execute(
                    "select username, nick_name from contact"
                    " where substr(username, 1, 3) = 'gh_'"
                ):
                    names[username] = (nick or "").strip() or username

        session = db_dir / "session" / "session.db"
        if session.exists():
            with closing(sqlite3.connect(f"file:{session}?mode=ro", uri=True)) as con:
                for (username,) in con.execute(
                    "select user_name from Name2Id"
                    " where substr(user_name, 1, 3) = 'gh_'"
                ):
                    names.setdefault(username, username)
        return names

    def _pushed_titles(self, db_dir: Path, names: dict[str, str]) -> set[tuple[str, str]]:
        """摘要可能是「[4] 昵称: 标题」。同名文章必须匹配发送账号。"""
        session = db_dir / "session" / "session.db"
        if not session.exists():
            return set()
        out = set()
        try:
            with closing(sqlite3.connect(f"file:{session}?mode=ro", uri=True)) as con:
                rows = con.execute(
                    "select username, summary from SessionTable where summary is not null"
                    " and (username in ('brandsessionholder','brandservicesessionholder')"
                    " or username like 'gh_%')"
                ).fetchall()
        except sqlite3.Error:
            return set()
        for user, summary in rows:
            text = _title(summary)
            if user in names:
                out.add((user, text))
            text = re.sub(r"^\[\d+\]\s*", "", text)
            for account, name in names.items():
                if user in names and user != account:
                    continue
                if text.startswith((name + ":", name + "：")):
                    out.add((account, text[len(name)+1:].strip()))
                    break
        return out

    def _memory_path(self) -> Path | None:
        raw = self.options.get("memory_cache")
        if raw:
            return Path(str(raw)).expanduser()
        state = self.common.get("state_path")
        return Path(state).with_suffix(".memory.json") if state else None

    def _scan_memory(self) -> None:
        """可选：刷新前先扫一遍微信进程内存里的订阅号信息流。

        新版微信把部分推送只放在内存中，不写入 biz_message。扫描由独立脚本
        直接读取进程内存采集候选片段（不暂停微信），失败时才退回 lldb 附加。
        失败时继续用上一次的缓存。
        """
        if not self.opt("memory_feed", False) or not self.opt("memory_scan", False):
            return
        path = self._memory_path()
        if path is None:
            return
        interval = float(self.opt("memory_scan_interval", 1200) or 0)
        try:
            if interval and path.is_file() and time.time() - path.stat().st_mtime < interval:
                return
        except OSError:
            pass
        script = Path(__file__).resolve().parents[2] / "tools" / "wechat_memory_scan.py"
        if not script.is_file():
            print(f"    [微信内存] 找不到扫描脚本：{script}", file=sys.stderr)
            return
        timeout = int(self.opt("memory_scan_timeout", 60) or 60)
        try:
            proc = subprocess.run(
                ["/usr/bin/python3", str(script), "--out", str(path),
                 "--days", str(self.opt("days", 7) or 0)],
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            print(f"    [微信内存] 扫描超时（{timeout}s），继续用已有缓存", file=sys.stderr)
            return
        except Exception as e:
            print(f"    [微信内存] 扫描失败，继续用已有缓存：{e}", file=sys.stderr)
            return
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip().splitlines()
            print(f"    [微信内存] 扫描失败（退出码 {proc.returncode}）："
                  f"{detail[-1] if detail else ''}", file=sys.stderr)
            return
        line = next((ln.strip() for ln in reversed(proc.stdout.splitlines()) if ln.strip()), "")
        if line:
            print(f"    {line}")

    def _memory_articles(self, allowed: set[str], min_ts: int | None,
                         subscribed: dict[str, str]):
        """读取内存扫描缓存，只保留已关注、时间/来源校验通过的公网文章。"""
        path = self._memory_path()
        if path is None or not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"    [微信内存] 缓存读取失败：{e}", file=sys.stderr)
            return []
        rows = data.get("items") if isinstance(data, dict) else data
        if not isinstance(rows, list):
            return []
        now = time.time()
        best: dict[str, tuple[tuple, tuple[str, str, int, str]]] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            title = _title(str(row.get("title") or ""))
            if not title or len(title) > 200:
                continue
            try:
                ts = int(row.get("datetime") or 0)
            except (TypeError, ValueError):
                continue
            if not 0 < ts <= now + 3600 or (min_ts is not None and ts < min_ts):
                continue
            article = albums.public_article(str(row.get("url") or ""))
            if not article:
                continue
            biz, _, link = article
            username = subscribed.get(biz)
            if not username or username not in allowed:
                continue
            source = str(row.get("source") or "").strip()
            if source and source != username:
                continue
            if not row.get("json", True) and not source:
                continue
            mid = dict(parse_qsl(urlsplit(link).query)).get("mid")
            if row.get("appmsgid") and str(row["appmsgid"]) != str(mid):
                continue
            key = _canonical_link(link)
            rank = (bool(row.get("json", True)), bool(source), bool(row.get("show")))
            old = best.get(key)
            if old is None or rank > old[0]:
                best[key] = (rank, (title, link, ts, username))
        return [value for _, value in best.values()]

    def _webview_articles(self, db_dir: Path, allowed: set[str],
                          names: dict[str, str], min_ts: int | None,
                          subscribed: dict[str, str]):
        """接受会话摘要命中，或已关注订阅号的信息流入口。排除搜索、转发和广告。"""
        cache_dir = db_dir / "_webview"
        if not cache_dir.is_dir():
            return []
        pushed = self._pushed_titles(db_dir, names)
        found = []
        for db in sorted(cache_dir.glob("*.db")):
            try:
                with closing(sqlite3.connect(f"file:{db}?mode=ro", uri=True)) as con:
                    rows = con.execute(
                        "select url, real_url, share_data from share_data_table"
                    ).fetchall()
            except sqlite3.Error:
                continue
            for url, real_url, blob in rows:
                if isinstance(blob, str):
                    blob = blob.encode("utf-8", "ignore")
                pos = (blob or b"").find(b'{')
                if pos < 0:
                    continue
                try:
                    data, _ = json.JSONDecoder().raw_decode(
                        blob[pos:].decode("utf-8", "ignore")
                    )
                    ts = int(data.get("enterid") or 0)
                except (TypeError, ValueError):
                    continue
                username = data.get("userName") or ""
                if username not in allowed:
                    continue
                if not 0 < ts <= time.time() or (min_ts is not None and ts < min_ts):
                    continue
                article = albums.public_article(real_url) or albums.public_article(url)
                if not article:
                    continue
                biz, _, link = article
                title = _title(data.get("title") or data.get("digest") or "")
                from_feed = (str(data.get("scene")) == "90"
                             and str(data.get("subscene")) == "236"
                             and subscribed.get(biz) == username)
                if not title or not (from_feed or (username, title) in pushed):
                    continue
                found.append((title, link, ts, username))
        return found

    def _probe_download(self, url: str, *, timeout: int) -> str:
        page = _download(url, timeout=timeout)
        if urlsplit(url).path == "/s":
            self._probed_pages[_canonical_link(url)] = page
        return page

    def fetch(self, bridge: Bridge | None, known_ids: set[str]) -> list[Item]:
        self._probed_pages: dict[str, str] = {}
        if getattr(self, "helper_busy", False):
            # helper 还在写库：这一轮不读，避免读到解密到一半的文件。
            # 返回空列表 = 不新增条目，feed 继续用 state 里已有的内容。
            return []
        db_dir = self._db_dir()
        message_dir = db_dir / "message"
        if not message_dir.is_dir():
            raise FileNotFoundError(f"找不到微信消息目录: {message_dir}")

        names = self._accounts(db_dir)
        by_hash = {hashlib.md5(u.encode()).hexdigest(): u for u in names}

        only = {str(a).strip() for a in (self.opt("accounts") or []) if str(a).strip()}
        if only:
            allowed = {
                u for u, nick in names.items() if u in only or nick in only
            }
            unknown = only - allowed - set(names.values())
            if unknown:
                print(
                    f"[{self.type}] 忽略未找到的公众号: {', '.join(sorted(unknown))}",
                    file=sys.stderr,
                )
        else:
            allowed = set(names)

        candidates: dict[str, list[tuple[str, str, int, str]]] = {}
        cutoff = self._cutoff()
        min_ts = int(cutoff.timestamp()) if cutoff else None
        subscribed = albums.subscriptions(db_dir, allowed)
        use_albums = self.opt("subscription_albums", False)
        seed_users = set(subscribed.values()) if use_albums else set()
        older_links = []
        for db_path in sorted(message_dir.glob("biz_message_*.db")):
            with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as con:
                tables = [
                    r[0]
                    for r in con.execute(
                        "select name from sqlite_master where type = 'table'"
                        " and name like 'Msg_%'"
                    )
                ]
                for table in tables:
                    username = by_hash.get(table[4:])
                    if username is None or username not in allowed:
                        continue
                    sql = (
                        f'select create_time, message_content,'
                        f" WCDB_CT_message_content from \"{table}\""
                        f" where (local_type & 4294967295) = {APP_MSG_TYPE}"
                    )
                    recent = sql + (f" and create_time >= {min_ts}" if min_ts else "")
                    found = False
                    for create_time, raw, compression in con.execute(recent + " order by create_time desc"):
                        found = True
                        for title, link in _articles(_decode(raw, compression)):
                            key = _canonical_link(link)
                            candidates.setdefault(key, []).append(
                                (title, link, int(create_time), username)
                            )
                    if not found and min_ts and username in seed_users:
                        # 重建缓存时可能整周都没有落库。只用最后一条旧消息定位合集。
                        row = con.execute(sql + " order by create_time desc limit 1").fetchone()
                        if row:
                            older_links.extend(link for _, link in _articles(_decode(*row[1:])))

        # 补充源只添加新文章。同一篇的链接参数改变、消息库迟到，都沿用已发的 GUID。
        previous = {_canonical_link(i.link): i for i in self.previous_items if i.link}
        webview = []
        if self.opt("webview_cache", True):
            webview = self._webview_articles(db_dir, allowed, names, min_ts, subscribed)
        memory = self._memory_articles(allowed, min_ts, subscribed) if self.opt("memory_feed", False) else []
        self._recent_opens = {_canonical_link(link) for _, link, _, _ in webview}
        album_keys: set[str] = set()
        if use_albums:
            state = self.common.get("state_path")
            path = Path(state).with_suffix(".albums.json") if state else None
            # 首次运行没有合集缓存。按时间优先检查最新文章，不能依赖 SQLite 的行序。
            sources = [(ts, link) for _, link, ts, _ in webview]
            sources.extend((sort_key(i), i.link) for i in self.previous_items
                           if not i.extra.get("via_album"))
            sources.extend((rows[0][2], rows[0][1]) for rows in candidates.values())
            sources.sort(key=lambda row: row[0], reverse=True)
            links = [link for _, link in sources]
            for title, link, ts, username in albums.updates(
                path, subscribed, links + older_links, min_ts, self._probe_download
            ):
                key = _canonical_link(link)
                if key not in candidates and key not in previous:
                    candidates[key] = [(_title(title), link, ts, username)]
                    album_keys.add(key)

        webview_keys: set[str] = set()
        for title, link, ts, username in webview:
            key = _canonical_link(link)
            if key not in candidates and key not in previous:
                candidates[key] = [(title, link, ts, username)]
                webview_keys.add(key)
        memory_keys: set[str] = set()
        for title, link, ts, username in memory:
            key = _canonical_link(link)
            if key not in candidates and key not in previous:
                candidates[key] = [(_title(title), link, ts, username)]
                memory_keys.add(key)
        if album_keys or webview_keys or memory_keys:
            print(f"    [微信] 公开合集补到 {len(album_keys)} 篇，分享缓存补到 {len(webview_keys)} 篇，"
                  f"内存信息流补到 {len(memory_keys)} 篇")

        items: dict[str, Item] = {}
        for key, options in candidates.items():
            # 同一篇文章被推送多次时 URL 会变（chksm/scene）。优先沿用 state 里
            # 已有的那条链接（known_ids），否则标题非空里取字典序最小的，保证
            # 每轮选到同一条，不会反复新增/归档。
            chosen = next(
                (
                    o for o in options
                    if "mp-" + hashlib.md5(o[1].encode()).hexdigest() in known_ids
                ),
                None,
            )
            if chosen is None:
                titled = [o for o in options if o[0]] or options
                chosen = min(titled, key=lambda o: o[1])
            title, link, create_time, username = chosen
            old = previous.get(key)
            item_id = old.id if old else "mp-" + hashlib.md5(link.encode()).hexdigest()
            extra = {"from_fetch": True, "webview_only": key in webview_keys,
                     "via_album": key in album_keys, "via_memory": key in memory_keys}
            items[key] = Item(
                id=item_id,
                title=title,
                link=link,
                author=names[username],
                published=datetime.fromtimestamp(create_time).astimezone(),
                extra=extra,
            )
        return list(items.values())
