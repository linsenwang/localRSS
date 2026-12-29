"""B 站消息中心 provider（收到的赞 / 回复我的 / @我的）。

对应这几个页面：
  - https://message.bilibili.com/#/love   收到的赞
  - https://message.bilibili.com/#/reply  回复我的
  - https://message.bilibili.com/#/at     @我的

和 `bilibili` 的「关注动态」不同，这里抓的是**你自己收到的消息**。三个 tab 用的是
同一族接口 `api.bilibili.com/x/msgfeed/<entry>`，形状略有差别：

  - love  : data = {latest: {items, last_view_at}, total: {cursor, items}}
            latest 是「上次看过之后的新赞」，total 是全部；两边合起来按 id 去重。
  - reply : data = {cursor, items, last_view_at}
  - at    : 同 reply

翻页参数也不是页码，而是上一页最后一条的游标：
  - love  : id + like_time
  - reply : id + reply_time
  - at    : id + at_time

（这些都是 message.bilibili.com 页面自己的 JS 在用的参数，见页面里的
`this.offset={id:r.id.toString(),reply_time:r.time}` 之类。）
"""

from __future__ import annotations

import html
import sys
import time
from urllib.parse import urlencode

from ..bridge import Bridge, BridgeError, StopRequested
from ..models import Item
from . import register
from .base import Provider
from .bilibili import BILIBILI_LIGHT_URL, _published

API = "https://api.bilibili.com/x/msgfeed/{entry}"
MESSAGE_PAGE = "https://message.bilibili.com/#/{tab}"
MESSAGE_HOST = "message.bilibili.com"

#: entry_name 可选值 -> 页面上的名字。all 是三种合并，不是接口自己的分类。
ENTRIES = {
    "all": "全部通知",
    "love": "收到的赞",
    "reply": "回复我的",
    "at": "@我的",
}
#: all 展开成这三个分类
ALL_ENTRIES = ("love", "reply", "at")
#: 分类 -> 接口路径。注意页面的 hash 是 `#/love`，接口却叫 `like` —— 写成 love
#: 会得到一个 404 HTML 页面（`x/msgfeed/love` 不存在）。
API_ENTRY = {"love": "like", "reply": "reply", "at": "at"}
#: 翻页游标里时间戳那个参数的名字
CURSOR_PARAM = {"love": "like_time", "reply": "reply_time", "at": "at_time"}
#: 没有 business 时按内容类型给个中文名（赞的是评论还是动态）
TYPE_LABEL = {
    "reply": "评论",
    "danmu": "弹幕",
    "dynamic": "动态",
    "video": "视频",
    "article": "专栏",
    "audio": "音频",
    "live": "直播",
}

#: 标签页落到 message.bilibili.com 的等待上限（navigate 是异步的）
PAGE_SETTLE_S = 4.0

EXTRACT_JS = r"""
(async () => {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 20000);
  try {
    if (!['www.bilibili.com', 'message.bilibili.com'].includes(location.hostname)) {
      return { ok: false, not_on_page: true,
               error: '当前标签页不在 B 站消息中心（' + location.href + '）' };
    }
    const r = await fetch('__URL__', { credentials: 'include', signal: ctrl.signal });
    const text = await r.text();
    let j = null;
    try {
      j = JSON.parse(text);
    } catch (e) {
      // 路径写错（比如 x/msgfeed/love）或风控时会回一个 HTML 错误页。
      return { ok: false, status: r.status,
               error: 'HTTP ' + r.status + ' 返回的不是 JSON：'
                      + text.slice(0, 80).replace(/\s+/g, ' ') };
    }
    if (!r.ok || j.code !== 0) {
      return { ok: false, code: j.code, error: j.message || ('HTTP ' + r.status) };
    }
    const d = j.data || {};
    const kind = '__KIND__';
    let raw = [];
    let latestCount = 0;
    let cursor = null;
    if (kind === 'love') {
      const total = d.total || {};
      // latest 是「上次看过之后的新赞」，total 是全部；重叠的部分在本地按 id 去重。
      const latest = (d.latest || {}).items || [];
      latestCount = latest.length;
      raw = latest.concat(total.items || []);
      cursor = total.cursor || null;
    } else {
      raw = d.items || [];
      cursor = d.cursor || null;
    }
    return {
      ok: true,
      items: raw.map(function (x) { return pack(x, kind); }),
      latest_count: latestCount,
      is_end: !!(cursor && cursor.is_end),
      cursor: cursor ? { id: String(cursor.id || ''), time: cursor.time || 0 } : null
    };
  } catch (e) {
    return { ok: false, error: String(e) };
  } finally {
    clearTimeout(timer);
  }

  // love 给的是 users（一次点赞可能合并了好几个人），reply / at 给的是单个 user。
  function users(x) {
    const list = x.users || (x.user ? [x.user] : []);
    return list.map(function (u) {
      return { name: u.nickname || '', avatar: u.avatar || '', mid: u.mid || 0 };
    });
  }

  function pack(x, kind) {
    const it = x.item || {};
    const ts = kind === 'love' ? (x.like_time || 0)
             : kind === 'at' ? (x.at_time || x.reply_time || 0)
             : (x.reply_time || 0);
    return {
      id: String(x.id || ''),
      kind: kind,
      users: users(x),
      counts: Number(x.counts || 0),
      ts: Number(ts || 0),
      type: it.type || '',
      business: it.business || '',
      title: it.title || '',
      uri: it.uri || '',
      // reply / at：对方说的话（source_content）；love 没有这段
      source: it.source_content || '',
      // reply：被回复的那条（你的原评论）；at / love 一般没有
      root: it.root_reply_content || '',
      target: it.target_reply_content || ''
    };
  }
})()
"""


def _esc(s: str) -> str:
    return html.escape(s or "")


def _text_html(s: str) -> str:
    return _esc(s).replace("\n", "<br>")


def _abs_url(u: str) -> str:
    u = (u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("/"):
        return "https://www.bilibili.com" + u
    if u.startswith("http://"):
        return "https://" + u[len("http://"):]
    return u


def _entry_label(entry: str) -> str:
    return ENTRIES.get(entry, entry)


def _cursor(value) -> dict | None:
    """API 和旧状态里的 id、时间可能是数字或字符串，比较前统一类型。"""
    if not isinstance(value, dict):
        return None
    ident, stamp = value.get("id"), value.get("time", 0)
    if (type(ident) not in (str, int) or not ident or not str(ident).strip()
            or type(stamp) not in (str, int) or not str(stamp).isdecimal()
            or len(str(stamp)) > 19):
        return None
    return {"id": str(ident), "time": int(stamp)}


def _timestamp(item: Item) -> int:
    try:
        return max(0, int(item.published.timestamp())) if item.published else 0
    except (OSError, ValueError, OverflowError):
        # 极端日期在本地时区可能无法转换。此时仍能用消息 ID 判断边界。
        return 0


def _saved_gap(gap, entry: str) -> dict | None:
    if (not isinstance(gap, dict) or not isinstance(gap.get("until_id"), str)
            or not gap["until_id"].startswith(f"bilibili-notif:{entry}:")
            or type(gap.get("until")) is not int or gap["until"] < 0):
        return None
    # 游标损坏时仍保留原边界，从本轮首页自然翻页，重新取得一个有效游标。
    recent_id = gap.get("recent_id")
    return {"cursor": _cursor(gap.get("cursor")), "until": gap["until"],
            "until_id": gap["until_id"], "recent_id": recent_id if isinstance(recent_id, str) else ""}


def _actors(o: dict) -> str:
    """谁做的这件事。合并通知（多人点赞）会有好几个名字。"""
    users = o.get("users") or []
    names = [str(u.get("name") or "").strip() for u in users]
    names = [n for n in names if n]
    counts = int(o.get("counts") or 0)
    if not names:
        return "有人"
    who = "、".join(names)
    if counts > len(names):
        who += f" 等 {counts} 人"
    return who


def _action(o: dict) -> str:
    """动作，不含人名（标题里由 _actors 带上）。"""
    kind = o.get("kind")
    business = str(o.get("business") or "").strip()
    if kind == "love":
        label = business or TYPE_LABEL.get(o.get("type") or "", "内容")
        return f"赞了你的{label}"
    if kind == "at":
        return f"在{business}中@了你" if business else "@了你"
    # reply：B 站只有「评论」「弹幕」这两种 business
    if business and business != "评论":
        return f"回复了你的{business}"
    return "回复了你"


def _first_line(s: str, limit: int = 100) -> str:
    for line in (s or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[:limit] + "…"
    return ""


def _subject(o: dict) -> str:
    """标题里跟在动作后面的那段内容。

    reply / at 用 `source_content`（对方回复的正文 / @ 你的那段），love 没有这段，
    用 `title`（被赞的那条内容）。都取第一行并截断，回复动辄几百字，标题里放不下。
    """
    if o.get("kind") == "love":
        return _first_line(o.get("title") or "")
    return _first_line(o.get("source") or "") or _first_line(o.get("title") or "")


def _title(o: dict) -> str:
    """标题：`谁 + 干了什么 + ： + 相关内容`（和知乎通知保持一致）。"""
    head = " ".join(f"{_actors(o)} {_action(o)}".split())
    target = _subject(o)
    if target and target not in head:
        return f"{head}：{target}" if head else target
    return head or "B站通知"


def _link(o: dict) -> str:
    """消息指向的内容页；内容被删了（uri 为空）就退回消息中心对应的 tab。"""
    link = _abs_url(o.get("uri") or "")
    return link or MESSAGE_PAGE.format(tab=o.get("kind") or "love")


def _content_html(o: dict) -> str:
    kind = o.get("kind")
    action = _action(o)
    source = str(o.get("source") or "").strip()
    title = str(o.get("title") or "").strip()
    root = str(o.get("root") or "").strip()
    link = _link(o)

    parts = [f"<p>{_esc(action)}</p>"]
    shown = {action}
    if source:
        parts.append(f"<p>{_text_html(source)}</p>")
        shown.add(source)
    if title and title not in shown:
        # reply 的 title 是「你被回复的那条评论」，love 的是「被赞的内容」，
        # at 的 title 是内容本身的标题（视频标题之类）。
        label = {"reply": "你的原评论：", "at": "相关内容："}.get(kind, "")
        parts.append(f"<p>{label}{_text_html(title)}</p>")
        shown.add(title)
    if root and root not in shown:
        parts.append(f"<p>你的原评论：{_text_html(root)}</p>")
    if link:
        parts.append(f'<p><a href="{_esc(link)}">{_esc(link)}</a></p>')
    return "".join(parts)


@register
class BilibiliNotifyProvider(Provider):
    type = "bilibili_notify"
    browser_group = "www.bilibili.com"
    lightweight_url = BILIBILI_LIGHT_URL
    description = "B 站消息中心（收到的赞 / 回复我的 / @我的）"

    @property
    def entries(self) -> list[str]:
        entry = str(self.opt("entry_name", "all") or "all").strip()
        if entry not in ENTRIES:
            known = "、".join(f"{k}（{v}）" for k, v in ENTRIES.items())
            raise ValueError(f"bilibili_notify: 未知的通知分类 entry_name={entry!r}，可选：{known}")
        return list(ALL_ENTRIES) if entry == "all" else [entry]

    def page_url(self) -> str:
        return MESSAGE_PAGE.format(tab=self.entries[0])

    def _setup_regular(self, bridge: Bridge) -> None:
        """共享轻量页不可用时，退回消息中心。"""
        self._lightweight = False
        page = bridge.current_page()
        if page.get("host") == MESSAGE_HOST:
            return
        expected = self.page_url()
        bridge.ensure_tab(expected, group_title=self.opt("group_title"))
        deadline = time.monotonic() + PAGE_SETTLE_S
        while time.monotonic() < deadline:
            host = bridge.evaluate("location.hostname") or ""
            if host == MESSAGE_HOST:
                return
            self.pause(0.4)
        print(f"    [标签页] 当前标签页还没落到 {expected}，继续尝试", file=sys.stderr)

    def _page_url(self, entry: str, cursor: dict | None) -> str:
        params = {"platform": "web", "build": "0", "mobi_app": "web"}
        if cursor and cursor.get("id"):
            params["id"] = str(cursor["id"])
            params[CURSOR_PARAM[entry]] = str(cursor.get("time") or 0)
        return f"{API.format(entry=API_ENTRY[entry])}?{urlencode(params)}"

    def _page_code(self, entry: str, cursor: dict | None) -> str:
        return EXTRACT_JS.replace("__URL__", self._page_url(entry, cursor)).replace("__KIND__", entry)

    def _first_pages(self, bridge: Bridge, entries: list[str]) -> dict[str, dict]:
        """三个分类的游标相互独立，同一页并行取首页，失败的分类单独重试。"""
        if len(entries) < 2 or not self.opt("prefetch", True):
            return {}
        tasks = ",".join(self._page_code(entry, None) for entry in entries)
        try:
            results = bridge.evaluate(f"Promise.all([{tasks}])")
        except BridgeError:
            return {}
        if not isinstance(results, list) or len(results) != len(entries):
            return {}
        return {entry: result for entry, result in zip(entries, results)
                if isinstance(result, dict) and result.get("ok")}

    def fetch(self, bridge: Bridge, known_ids: set[str]) -> list[Item]:
        max_pages = int(self.opt("max_pages", 5))
        items: list[Item] = []
        # --force 不使用增量进度，但可能排入新头条。旧头条上的缺口也要能找回。
        self._entry_gaps: dict[str, dict | None] = {}
        for item in self.previous_items:
            if item.id not in known_ids or item.extra.get("kind") != "notification":
                continue
            entry = item.extra.get("entry")
            if entry in ALL_ENTRIES and item.extra.get("scan_gap"):
                self._entry_gaps.setdefault(entry, _saved_gap(item.extra["scan_gap"], entry))
            overflow = item.extra.get("pending_entries")
            if isinstance(overflow, dict):
                for key in ALL_ENTRIES:
                    if key in overflow:
                        self._entry_gaps.setdefault(key, _saved_gap(overflow[key], key))
        entries = self.entries
        first = self._first_pages(bridge, entries) if max_pages > 0 else {}
        failure = None
        for entry in entries:
            # 分类独立。中途失败的分类连首页一起留待下轮重试，否则下轮
            # 会因「首页都已知」提前停止，永久跳过本轮出错的后续页。
            try:
                items.extend(self._fetch_entry(bridge, entry, known_ids, max_pages, first.get(entry)))
            except StopRequested:
                raise
            except (RuntimeError, OSError) as exc:
                failure = exc
                print(f"    [B 站消息] {_entry_label(entry)} 抓取失败，下轮重试：{exc}",
                      file=sys.stderr)
        if failure is not None and not items:
            raise failure
        return items

    def postprocess(self, items: list[Item], bridge: Bridge) -> list[Item]:
        # 旧头条可能被删了，或者最新一条与它同秒。合并排序后，确保每类只有
        # 目前排第一的通知持有进度。抓取失败的分类沿用旧状态，不碰其他条目。
        gaps = dict(getattr(self, "_entry_gaps", {}))
        if gaps:
            first = None
            for item in items:
                entry = item.extra.get("entry")
                if item.extra.get("kind") != "notification" or entry not in ALL_ENTRIES:
                    continue
                first = first or item
                item.extra.pop("scan_gap", None)
                item.extra.pop("pending_entries", None)
                if gap := gaps.pop(entry, None):
                    item.extra["scan_gap"] = gap
            # 另一个分类突发时，较早的分类可能整个滚出 history。把它尚未
            # 完成的进度暂挂在第一条通知上，不挤占订阅窗口或改变 RSS。
            overflow = {key: value for key, value in gaps.items() if value}
            if overflow and first:
                first.extra["pending_entries"] = overflow
        return super().postprocess(items, bridge)

    def _collect_page(self, result: dict, items: dict[str, Item], known_ids: set[str],
                      history: dict[str, Item], gap: dict | None) -> tuple[bool, bool, bool]:
        """取本页首次出现的消息，返回是否遇到已知记录、整页已知、到达旧边界。"""
        # 赞的 latest 独立于 total 游标，常常每一页都带一遍。只让 total
        # 参与分页判断，但同 ID 仍保留第一次读到的最新人数。
        rows = result["items"]
        latest_count = result.get("latest_count", 0)
        if (not isinstance(rows, list) or type(latest_count) is not int
                or not 0 <= latest_count <= len(rows)):
            raise RuntimeError("消息列表格式不正确")
        page_ids = {self._item_id(row) for row in rows[latest_count:]
                    if isinstance(row, dict) and row.get("id")} - items.keys()
        overlap = set()
        reached = False
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            item_id = self._item_id(row)
            if item_id in items:
                continue
            item = self._to_item(row)
            if item_id in page_ids:
                if gap:
                    # 旧边界可能已经滚出 history。补查不把更早的历史重新发布。
                    stamp = _timestamp(item)
                    if reached or 0 < stamp < gap["until"]:
                        reached = True
                        continue
                    if item_id == gap["until_id"] and (not gap["until"] or stamp <= gap["until"]):
                        reached = True
                        if item_id not in known_ids:
                            continue
                # 同一个合并赞可能再次被顶上来，只有时间也一致才算接上旧数据。
                old = history.get(item_id)
                if item_id in known_ids and (not old or old.published == item.published):
                    overlap.add(item_id)
            items[item_id] = item
        return bool(overlap), bool(overlap) and page_ids == overlap, reached

    def _fetch_entry(self, bridge: Bridge, entry: str, known_ids: set[str],
                     max_pages: int, first: dict | None) -> list[Item]:
        attempts = max(1, int(self.opt("list_retries", 2)) + 1)
        delay_s = max(0.0, float(self.opt("list_retry_delay_s", 15)))
        history = {i.id: i for i in self.previous_items
                   if i.id in known_ids and i.id.startswith(f"bilibili-notif:{entry}:")
                   and i.extra.get("kind", "notification") == "notification"}
        head = next(iter(history.values()), None)
        gap = self._entry_gaps.get(entry)
        if gap and gap["recent_id"] and gap["recent_id"] not in known_ids:
            # 同秒消息或另一类的大批消息可能挤出最新 ID，仍用它接续上轮首页。
            known_ids = known_ids | {gap["recent_id"]}
        pending = gap
        resume = gap["cursor"] if gap else None
        backfill = connected = False
        fallback = None
        items: dict[str, Item] = {}
        cursors: set[tuple[str, int]] = set()
        cursor = None
        for page in range(1, max_pages + 1):
            result = first or self.retry(
                lambda c=cursor, p=page: self._fetch_page(bridge, entry, c, p),
                attempts=attempts, delay_s=delay_s,
                label=f"B 站消息（{_entry_label(entry)}）第 {page} 页",
            )
            first = None
            raw_items = result.get("items") or []
            if not raw_items:
                if backfill and fallback and cursor == resume and not result.get("is_end"):
                    # 已存游标失效。保留当前首页，下轮从首页返回的有效游标重新接续。
                    pending = dict(gap, cursor=fallback)
                elif result.get("is_end"):
                    pending = None
                elif result.get("invalid_cursor"):
                    raise RuntimeError("消息接口拒绝了本轮翻页游标")
                elif head and not connected and cursor and result.get("cursor"):
                    raise RuntimeError("消息列表中间出现空页，尚未接上历史消息")
                break

            overlap, all_known, reached = self._collect_page(result, items, known_ids, history, gap)
            if reached or result.get("is_end"):
                pending = None
                break
            if not gap and all_known:
                break
            connected |= overlap
            next_cursor = _cursor(result.get("cursor"))
            if not next_cursor:
                if not result.get("cursor"):
                    pending = None
                elif head and not connected:
                    raise RuntimeError("翻页游标无效，尚未接上历史消息")
                break
            if gap and not backfill and connected:
                # 先抓最新消息。已接上本地近期记录后，再用剩余页数补查旧缺口。
                if page == max_pages:
                    break
                backfill = True
                if resume and resume != cursor and resume["time"] <= next_cursor["time"]:
                    fallback, next_cursor = next_cursor, resume
            marker = next_cursor["id"], next_cursor["time"]
            if marker in cursors or (cursor and next_cursor["time"] > cursor["time"]):
                if fallback and cursor == resume:
                    pending = dict(gap, cursor=fallback)
                elif head and not connected:
                    raise RuntimeError("翻页游标未前进，尚未接上历史消息")
                break
            if page == max_pages:
                # 无历史、强刷和只允许首页时不主动扩展窗口。连续出现大批消息
                # 时先补最近的断点，保留最初边界，经过中间已知的页也继续向前。
                if gap and (backfill or not connected):
                    pending = dict(gap, cursor=next_cursor)
                elif head and max_pages > 1 and not connected:
                    pending = {"cursor": next_cursor, "until": _timestamp(head), "until_id": head.id}
                break
            cursors.add(marker)
            cursor = next_cursor
        if pending or gap:
            if items:
                if pending:
                    pending = dict(pending, recent_id=next(iter(items)))
                next(iter(items.values())).extra["scan_gap"] = pending
            self._entry_gaps[entry] = pending
        return list(items.values())

    def _fetch_page(self, bridge: Bridge, entry: str, cursor: dict | None,
                    page: int) -> dict:
        code = self._page_code(entry, cursor)
        for attempt in range(2):
            result = self._evaluate_list(bridge, code)
            if result and result.get("ok"):
                return result
            if cursor and result and result.get("code") == -400:
                return {"invalid_cursor": True}
            if result and result.get("not_on_page") and attempt == 0:
                print(f"    [标签页] {result.get('error')}，切回消息中心后重试",
                      file=sys.stderr)
                self.setup(bridge)
                continue
            break
        detail = (result or {}).get("error") or result
        raise RuntimeError(
            f"B 站消息接口返回异常（{_entry_label(entry)}第 {page} 页）: {detail}"
        )

    def _item_id(self, o: dict) -> str:
        return f"bilibili-notif:{o.get('kind', '')}:{o.get('id', '')}"

    def _to_item(self, o: dict) -> Item:
        return Item(
            id=self._item_id(o),
            title=_title(o),
            link=_link(o),
            author=_actors(o),
            published=_published(o.get("ts")),
            content=_content_html(o),
            extra={
                "kind": "notification",
                "entry": o.get("kind", ""),
                "business": o.get("business", ""),
                "type": o.get("type", ""),
                "counts": int(o.get("counts") or 0),
            },
        )
