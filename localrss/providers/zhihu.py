"""知乎 provider，两种 mode：

- `activities`（默认）：https://www.zhihu.com/people/<token> 的「动态」页，
  直接调用 api/v3/moments/<token>/activities，在浏览器里带 cookie 请求；
- `notifications`：https://www.zhihu.com/notifications 通知中心，
  调用 api/v4/notifications/v2/recent（见下）。
"""

from __future__ import annotations

import difflib
import hashlib
import html
import json
import random
import re
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, unquote, urlsplit

from ..bridge import Bridge, BridgeError, StopRequested, same_page
from ..feed import publication_date
from ..models import Item, sort_key
from . import register
from .base import Provider, exclude_by_keywords

API = "https://www.zhihu.com/api/v3/moments/{token}/activities"
PROFILE = "https://www.zhihu.com/people/{token}"

#: 源图标用的头像。个人动态源取该用户的头像，通知中心取当前登录账号的头像。
#: 头像接口和动态列表一样要登录 cookie，所以在**浏览器里**同站 fetch。
MEMBER_API = (
    "https://www.zhihu.com/api/v4/members/{token}"
    "?include=avatar_url,avatar_url_template"
)
ME_API = "https://www.zhihu.com/api/v4/me?include=avatar_url,avatar_url_template"

AVATAR_JS = r"""
(async () => {
  try {
    const r = await fetch('__URL__', { credentials: 'include', signal: AbortSignal.timeout(8000) });
    const j = await r.json();
    if (!r.ok || !j || !j.avatar_url) {
      return { ok: false, status: r.status,
               error: (j && j.error && j.error.message) || '' };
    }
    return { ok: true, avatar_url: j.avatar_url,
             avatar_url_template: j.avatar_url_template || '' };
  } catch (e) {
    return { ok: false, error: String(e) };
  }
})()
"""

#: 同一轮里四个知乎动态源各是一个 provider 实例，头像只取一次就够。
_AVATAR_CACHE: dict[str, str] = {}

#: 头像 URL 的尺寸后缀。接口给的默认是 `_is`（很小），换成 `xl`（200×200，
#: NetNewsWire 认这个当源图标，太小会被它忽略）。
_AVATAR_SIZE_RE = re.compile(r"_(?:xs|s|m|l|xl|hd|is|original)(?=\.[A-Za-z]+(?:\?|$))")


def _avatar_size(url: str, template: str = "") -> str:
    """把头像换成足够大的方图；模板里的 {size} 优先。"""
    if template and "{size}" in template:
        return template.replace("{size}", "xl")
    return _AVATAR_SIZE_RE.sub("_xl", url or template)


# ---------- 通知中心 ----------
#
# https://www.zhihu.com/notifications 就是「通知中心」：谁回复/评论了你、
# 谁赞同喜欢了你、谁关注了你、以及各种邀请和站务通知。页面自己也调这个接口：
#
#   api/v4/notifications/v2/recent?limit=20&offset=0&entry_name=all
#
# offset 是个**时间戳**（上一页最后一条的 create_time），不是页码——
# 接口在 paging.next 里回下一个地址，照它翻就行。注意它给的是 http:// 的地址，
# 在 https 页面里 fetch 会被当混合内容拦掉，所以下面统一改回 https。
MODE_ACTIVITIES = "activities"
MODE_NOTIFICATIONS = "notifications"
# 关注和点赞共用汇总，沿用原来的 like_* 状态字段和 GUID，兼容已排队和已发布的通知。
LIKE_DIGEST = "zhihu_like_digest"
MODES = (MODE_ACTIVITIES, MODE_NOTIFICATIONS)

NOTIFICATIONS_PAGE = "https://www.zhihu.com/notifications"
NOTIFICATIONS_API = "https://www.zhihu.com/api/v4/notifications/v2/recent"

#: 通知分类（接口的 entry_name）。名字和页面 JS 里的映射表一一对应，
#: 页面上那几个 tab（全部通知 / 关注我的 / 赞同与喜欢 / …）就是它。
#: **写错了接口不会报错，只会静默返回空列表**，所以这里先校验一遍。
NOTIFICATION_ENTRIES = {
    "all": "全部通知",
    "follow": "关注我的",
    "like": "赞同与喜欢",
    "comment": "评论与回复",
    "mention": "提到我的",
    "invite": "邀请",
    "community": "站务通知",
    "system": "系统通知",
    "follow_question_add_answer": "关注的问题",
}

VERB_ACTIONS = {
    "MEMBER_ANSWER_QUESTION": "回答了问题",
    "MEMBER_CREATE_PIN": "发布了想法",
    "MEMBER_CREATE_ARTICLE": "发布了文章",
    "MEMBER_COLLECT_ANSWER": "收藏了回答",
    "MEMBER_COLLECT_ARTICLE": "收藏了文章",
    "MEMBER_VOTEUP_ANSWER": "赞同了回答",
    "MEMBER_VOTEUP_ARTICLE": "赞同了文章",
    "MEMBER_FAVORITE_ANSWER": "喜欢了回答",
    "MEMBER_FOLLOW_QUESTION": "关注了问题",
}

# 列表接口都是在「当前标签页」里 fetch 的，带的是这个页面的 cookie。请求没带上
# 登录 cookie 时，知乎不回 401，只回 `403 {"code":10003}` +「请求参数异常，请升级
# 客户端后重试。」—— 跟真正的风控响应是同一句，光看报错分不出是谁的问题。实测
# 在 `credentials:'omit'` 和「在 t.bilibili.com 页面上 fetch」两种情况下，响应体
# 一模一样，所以这里先自检，把「cookie 根本没带上」和「知乎真的拦了」分开：
#
#   not_on_page  页面不在 www.zhihu.com 上（上一轮留下的 B 站标签页、刚开出来还没
#                commit 的新标签页）。知乎的登录 cookie 是 SameSite=Lax，跨站发的
#                请求一个都不带 —— 切回目标页面立刻重来就好（见 _fetch_page）。
#   no_cookie    真没有登录态：接口失败后再探一次 /api/v4/me，401/403 才算。
#                不能在 JS 里看 document.cookie —— 真正的登录 cookie `z_c0` 是
#                HttpOnly，`SESSIONID` 又只挂在 `/people` 路径下；标签页切到
#                `/notifications` 后 document.cookie 里没有 SESSIONID，但登录
#                明明是好的。靠 cookie 名字判断会把正常登录误判成掉线。
PAGE_CHECK_JS = r"""
    if (location.hostname !== 'www.zhihu.com') {
      return { ok: false, not_on_page: true,
               error: '当前标签页不在知乎页面上（' + location.href + '）' };
    }
"""

#: 登录态探测。登录 cookie 是 HttpOnly，JS 看不到，只能问接口：
#: /api/v4/me 200 = 登录中，401/403 = 没登录，其它（网络错误）判断不了。
LOGIN_CHECK_JS = r"""
(async () => {
  try {
    const r = await fetch('https://www.zhihu.com/api/v4/me',
                          { credentials: 'include', signal: AbortSignal.timeout(8000) });
    return { logged_in: r.ok, status: r.status };
  } catch (e) {
    return { logged_in: null, error: String(e) };
  }
})()
"""

EXTRACT_JS = r"""
(async () => {
  try {
__PAGE_CHECK__
    const r = await fetch('__URL__', { credentials: 'include', signal: AbortSignal.timeout(15000) });
    const j = await r.json();
    if (!r.ok || !Array.isArray(j.data)) {
      const msg = (j.error && j.error.message) || ('HTTP ' + r.status);
      return { ok: false, error: msg };
    }
    const p = j.paging || {};
    return { ok: true, is_end: !!p.is_end, next: p.next || null, items: j.data.map(pack) };
  } catch (e) {
    return { ok: false, error: String(e) };
  }

  function clean(s) {
    return String(s || '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
  }

  function pack(a) {
    const t = a.target || {};
    const q = t.question || {};
    let preview = t.excerpt || '';
    if (!preview) {
      const c = t.content;
      if (typeof c === 'string') {
        preview = clean(c);
      } else if (Array.isArray(c)) {
        preview = c.map(function (b) {
          if (!b || typeof b !== 'object') { return ''; }
          if (b.type === 'image') { return '[图片]'; }
          return clean(b.content || '');
        }).join(' ').trim();
      }
    }
    return {
      id: a.id || '',
      verb: a.verb || '',
      action: a.action_text || '',
      created: a.created_time || t.created_time || 0,
      // 内容最后一次被编辑的时间。回答/文章是 updated_time，想法（pin）是
      // updated（没有 _time 后缀）；问题类动态的 target 不带这个字段，取到 0。
      updated: t.updated_time || t.updated || 0,
      target_type: t.type || '',
      target_id: t.id || '',
      title: t.title || q.title || '',
      preview: preview.slice(0, 800),
      // 只复用动态列表明确标为未截断的普通回答。摘要仍用于过滤和去重。
      answer_html: t.type === 'answer' && t.content_need_truncated === false
        && !t.is_collapsed && !t.paid_info?.type && !t.paid_info?.content
        && typeof t.content === 'string' ? t.content : '',
      link: t.url || '',
      question_id: q.id || '',
      author: (t.author && t.author.name) || (a.actor && a.actor.name) || ''
    };
  }
})()
"""

# 右上角铃铛有三个独立的未读计数。只对有红点的分组执行网页同款「已读」操作。
# 首页可能在其他源抓全文前就已预取。其他通知合并时第一条可能不变，
# 所以清除前重新核对本轮检查的首页（增量检查时只需短页）。
CLEAR_BADGE_JS = r"""
(async () => {
  try {
__PAGE_CHECK__
    const tabs = ['default', 'follow', 'vote_thank'];
    const fields = tabs.map(tab => tab + '_notifications_count');
    const options = { credentials: 'include', cache: 'no-store', redirect: 'error',
                      signal: AbortSignal.timeout(8000) };
    const me = await fetch('/api/v4/me?include=' + fields.join(','), options);
    if (!me.ok) throw new Error('me HTTP ' + me.status);
    const counts = await me.json();
    if (!fields.every(field => Number.isInteger(counts[field]))) {
      throw new Error('未取得通知计数');
    }
    const unread = tabs.filter((tab, i) => counts[fields[i]] > 0);
    if (!unread.length) return { ok: true };

    const recent = await fetch('__RECENT__', options);
    if (!recent.ok) throw new Error('recent HTTP ' + recent.status);
    const rows = (await recent.json()).data;
    const expected = __EXPECTED__;
    if (!Array.isArray(rows) || rows.length !== expected.length ||
        expected.some(([id, count, created], i) =>
          !rows[i] || 'zhihu-notif:' + rows[i].id !== id ||
          Number(rows[i].merge_count || 0) !== count ||
          Number(rows[i].create_time || 0) !== created)) {
      return { ok: false, error: '抓取后通知有变化，留到下轮处理' };
    }
    const results = await Promise.allSettled(unread.map(async tab => {
      const r = await fetch('/api/v4/notifications/v2/' + tab + '/actions/readall',
                            { ...options, method: 'POST' });
      if (!r.ok) throw new Error(tab + ' HTTP ' + r.status);
    }));
    const failed = results.find(result => result.status === 'rejected');
    if (failed) throw failed.reason;
    return { ok: true, cleared: unread };
  } catch (e) {
    return { ok: false, error: String(e) };
  }
})()
""".replace("__PAGE_CHECK__", PAGE_CHECK_JS)

# 通知中心的列表接口。返回的字段和动态那边完全不同，所以在浏览器里就压平成
# 一条只带展示所需字段的扁平结构（原始数据一条好几 KB，整个搬回来太重）。
NOTIFICATIONS_EXTRACT_JS = r"""
(async () => {
  try {
__PAGE_CHECK__
    const r = await fetch('__URL__', { credentials: 'include', signal: AbortSignal.timeout(15000) });
    const j = await r.json();
    if (!r.ok || !Array.isArray(j.data)) {
      const msg = (j.error && j.error.message) || ('HTTP ' + r.status);
      return { ok: false, error: msg };
    }
    const p = j.paging || {};
    return { ok: true, is_end: !!p.is_end, next: p.next || null, items: j.data.map(pack) };
  } catch (e) {
    return { ok: false, error: String(e) };
  }

  // actors 可能是单个对象（一位发起人）也可能是数组（合并通知：多人点赞）。
  // name 带「（作者）」后缀，是平台自己标的，保留。
  function actorName(a) {
    if (!a) return '';
    if (Array.isArray(a)) {
      return a.map(function (x) { return (x && x.name) || ''; }).filter(Boolean).join('、');
    }
    return a.name || a.url_token || '';
  }

  function pack(n) {
    const c = n.content || {};
    const t = c.target || {};
    const ext = c.extend || {};
    return {
      id: n.id ?? '',
      verb: c.verb || '',
      created: n.create_time || 0,
      merge_count: n.merge_count || 0,
      actor: actorName(c.actors),
      // 通知指向的内容（问题标题、回答标题…）。内容被删掉时是「该内容被删除」，
      // link 为空 —— 那种退回通知中心页面（见 _notification_link）。
      target_text: t.text || '',
      target_link: t.link || '',
      // 回复/评论的正文；「喜欢」「关注」这类没有正文，是空串
      text: typeof ext.text === 'string' ? ext.text : ''
    };
  }
})()
"""


def _short_hash(s: str, length: int = 6) -> str:
    return hashlib.md5(str(s).encode("utf-8")).hexdigest()[:length]


# ---------- 全文抓取 ----------
#
# 逻辑照搬 kvxjr369f/zhihu_fulltext.py：导航到内容页、等渲染、从 DOM 里取正文。
# 文章页的 API 直接 403「请求参数异常」，想法页又会被随机重定向，所以页面抓取
# 是最省事的办法。同源的页面（回答、问题描述）先试 fetch + DOMParser 直取
# 服务端渲染的 HTML（见 _fetch_page_js）—— 正文和参考文献都在里面，比整页
# 导航快一个数量级；跨源、折叠或取不到时才退回导航。

# 每种类型的标题 / 正文选择器，按顺序 fallback
FULLTEXT_SELECTORS: dict[str, tuple[list[str], list[str]]] = {
    "answer": (
        [".QuestionHeader-title", "h1.QuestionHeader-title"],
        [
            ".AnswerCard .RichText",
            ".RichContent .RichText",
            ".AnswerItem .RichText",
            ".ContentItem .RichText",
            '[data-za-module="AnswerContent"] .RichText',
        ],
    ),
    "article": (
        [".Post-Title"],
        [".Post-RichTextContainer .RichText", ".Post-RichText"],
    ),
    "pin": (
        ["title"],
        [
            ".RichContent .RichText",
            ".RichContent",
            ".PinItem .RichText",
            ".Pin-content .RichText",
            ".PinsDetailPage .RichText",
            ".PinsDetailContent .RichText",
            ".ContentItem .RichText",
        ],
    ),
    # 「添加了问题」这类动态指向的是问题页：正文就是问题描述（补充说明）。
    # 它在 .QuestionRichText 里，折叠时只给半截 + 「显示全部」按钮（展开由
    # _extract_js 负责）。问题可以没有描述，那时页面上没这个节点，见
    # OPTIONAL_CONTENT_TYPES。
    "question": (
        ["h1.QuestionHeader-title"],
        [
            ".QuestionRichText span[itemprop='text']",
            ".QuestionRichText .RichText",
            ".QuestionRichText",
        ],
    ),
}

#: 这些类型「页面上没有正文」是正常情况（问题可以没有描述），不算抓取失败。
OPTIONAL_CONTENT_TYPES = {"question"}

ITEM_DELAY_MS = 3000     # 两批全文请求之间的间隔（再叠随机抖动）
MIN_CONTENT_LEN = 50

#: 导航（navigate）之后最多等多久让新页面真的落地，见 ZhihuProvider._settle。
#: navigate 是异步的，返回时新文档未必 commit；这段时间内还没落地就重新导航一次。
PAGE_SETTLE_S = 4.0

#: 发现「页面在知乎上、但浏览器没把登录 cookie 交出来」时等多久、隔多久再看一次。
#: 这是浏览器侧的临时状态（冷启动 / 刚唤醒最典型），实测线上失败窗口 80~125 秒，
#: 所以给 3 分钟耐心；到时候还没有就是要重新登录了，照常报错。同一轮里这份耐心是
#: 共享的（记在 bridge 上），不会每个源都从头等一遍。
COOKIE_WAIT_S = 180.0
COOKIE_RETRY_S = 20.0

# 正文的等待策略。长回答是**分阶段**渲染的：页面先给一小段（约 2 KB HTML，
# 几百字），随后整篇才替换进来 —— 固定等 3 秒会稳定地抓到那个半截版本，
# 并且因为 extra.fulltext 只抓一次，半截版会被永久锁进 state（实测踩过）。
# 所以在页面里轮询，等内容长度稳定下来再取；顺手点掉「阅读全文」。
CONTENT_POLL_MS = 400        # 轮询间隔
CONTENT_MIN_WAIT_MS = 3000   # 至少等这么久（内容一直稳定也不会更早返回）
CONTENT_STABLE_MS = 1500     # 长度连续这么久没变才算渲染完
CONTENT_MAX_WAIT_MS = 20000  # 上限，别把一次抓取拖太久


def _extract_js(title_selectors: list[str], content_selectors: list[str]) -> str:
    # json.dumps 出来的就是合法 JS 字面量（双引号）
    titles = json.dumps(list(title_selectors))
    contents = json.dumps(list(content_selectors))
    return f"""
    (async () => {{
        const titleSelectors = {titles};
        const contentSelectors = {contents};
        const minLen = {MIN_CONTENT_LEN};
        const pollMs = {CONTENT_POLL_MS};
        const minWaitMs = {CONTENT_MIN_WAIT_MS};
        const stableMs = {CONTENT_STABLE_MS};
        const maxWaitMs = {CONTENT_MAX_WAIT_MS};
        const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

        function pick() {{
            let title = document.title;
            for (const sel of titleSelectors) {{
                const el = document.querySelector(sel);
                if (el && el.innerText.trim()) {{ title = el.innerText.trim(); break; }}
            }}

            let node = null;
            let contentHtml = '';
            for (const sel of contentSelectors) {{
                const el = document.querySelector(sel);
                if (el && el.innerHTML.length > minLen) {{
                    node = el;
                    contentHtml = el.innerHTML;
                    break;
                }}
            }}
            return {{ title, content: contentHtml, hasContent: !!node, node }};
        }}

        // 折叠的正文（只剩前半段 + 按钮）：点一下让剩下的渲染出来。
        // 回答/文章是「阅读全文」，问题描述是「显示全部」。
        // 只在按钮文字匹配时点，已经展开时按钮就没了，不会误触。
        function expandCollapsed(node) {{
            if (!node) return false;
            const scope = node.closest(
                '.QuestionRichText, .AnswerCard, .AnswerItem, .ContentItem') || document;
            const btns = scope.querySelectorAll(
                '.ContentItem-expandButton, .ContentItem-more button, .QuestionRichText-more');
            for (const btn of btns) {{
                const text = (btn.innerText || '').trim();
                if (text.indexOf('阅读全文') === -1 && text.indexOf('展开') === -1
                    && text.indexOf('显示全部') === -1) continue;
                btn.click();
                return true;
            }}
            return false;
        }}

        const status = performance.getEntriesByType('navigation')[0]?.responseStatus;
        if (status === 403 || status === 429) return {{ finalUrl: location.href, status }};
        const started = Date.now();
        let best = pick();
        let expanded = false;
        let lastLen = -1;
        let stableSince = started;

        while (true) {{
            const cur = pick();
            // 留最长的那次结果：万一展开反而让 DOM 变短，也不会把正文弄丢
            if (cur.content.length > best.content.length) best = cur;

            if (cur.content.length !== lastLen) {{
                lastLen = cur.content.length;
                stableSince = Date.now();
            }}

            if (!expanded && expandCollapsed(cur.node)) {{
                expanded = true;
                lastLen = -1;
                await sleep(pollMs);
                continue;
            }}

            const elapsed = Date.now() - started;
            if (elapsed >= maxWaitMs) break;
            // 一直取不到正文（被风控/页面异常）不用耗到上限；取到了则要等它稳定
            if (elapsed >= minWaitMs
                && (!best.hasContent || Date.now() - stableSince >= stableMs)) break;
            await sleep(pollMs);
        }}

        // collapsed 是给调用方的一道保险：万一「显示全部」没点上，取到的就是
        // 半截正文（还带个「…」），那种宁可报失败重来，也别锁进 state。
        const last = pick();
        return {{
            finalUrl: location.href,
            title: best.title,
            content: best.content,
            hasContent: best.hasContent,
            collapsed: !!(last.node && last.node.closest('.QuestionRichText--collapsed')),
        }};
    }})()
    """


#: 直接 fetch 页面 HTML、在 DOMParser 里取正文（见 _from_fetched_page）。
#:
#: 为什么不一律走 navigate：答案页的 load 事件要等广告和统计脚本，实测 6 秒左右，
#: 而正文（包括文末的参考文献列表）在服务端渲染的 HTML 里已经是完整的 ——
#: fetch 一次只要 0.3~0.5 秒。只有同源页面能这么取（从 www.zhihu.com 去 fetch
#: zhuanlan.zhihu.com 会被 CORS 拦掉），跨源时返回 `cross-origin`，交给原来的
#: 导航路径。折叠的正文（「阅读全文」/「显示全部」没点开）也交回导航路径。
FETCH_PAGE_TIMEOUT_MS = 15000


def _fetch_page_js(content_selectors: list[str]) -> str:
    contents = json.dumps(list(content_selectors))
    return f"""
    async (url) => {{
        const contentSelectors = {contents};
        const minLen = {MIN_CONTENT_LEN};
        const timeoutMs = {FETCH_PAGE_TIMEOUT_MS};
        try {{
            if (new URL(url).origin !== location.origin) {{
                return {{ ok: false, reason: 'cross-origin' }};
            }}
        }} catch (e) {{
            return {{ ok: false, reason: String(e) }};
        }}

        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {{
            const r = await fetch(url, {{ credentials: 'include', signal: controller.signal }});
            if (!r.ok) return {{ ok: false, reason: 'HTTP ' + r.status }};

            const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
            let node = null;
            for (const sel of contentSelectors) {{
                const el = doc.querySelector(sel);
                if (el && el.innerHTML.length > minLen) {{ node = el; break; }}
            }}
            if (!node) return {{ ok: false, reason: '未找到页面正文', finalUrl: r.url }};

            // 折叠的正文是半截，宁可回导航路径点开「阅读全文」/「显示全部」。
            const collapsed = !!(
                node.closest('.QuestionRichText--collapsed')
                || doc.querySelector('.ContentItem-expandButton')
            );
            return {{ ok: true, content: node.innerHTML, collapsed, finalUrl: r.url }};
        }} catch (e) {{
            return {{ ok: false, reason: String(e) }};
        }} finally {{
            clearTimeout(timer);
        }}
    }}
    """


def _logged_in(bridge: Bridge) -> bool | None:
    """当前标签页的知乎登录态：True / False / None（探不出来）。

    只用于「接口已经失败」之后区分原因，正常路径不会多发请求。
    """
    result = bridge.evaluate(LOGIN_CHECK_JS) or {}
    # fetch 的 ok 在 429 / 5xx 时也是 false。这些情况应走普通重试，
    # 不能把整组知乎源卡在三分钟的 cookie 恢复窗口里。
    if result.get("status") in (401, 403):
        return False
    return True if result.get("logged_in") is True else None


#: 「浏览器暂时交不出知乎登录 cookie」这份耐心记在 bridge 上，同一次运行里的所有
#: 源共用：一个源等到了，后面的源就不用从头再等一遍；真等不到时也不会每个源都
#: 各花 3 分钟 —— 第一个等完还没好，后面的立刻按失败处理。
_COOKIE_DEADLINE_ATTR = "zhihu_cookie_deadline"


def _cookie_deadline(bridge: Bridge) -> float:
    """本轮「再等一会儿」的截止时刻（monotonic）。

    还没等过就开一个窗口；已经等过的（哪怕是已经超时的那次）原样返回，
    这样同一次运行里只花一份时间，不会每个源都从头再等一遍。
    """
    deadline = getattr(bridge, _COOKIE_DEADLINE_ATTR, None)
    if deadline is None:
        deadline = time.monotonic() + COOKIE_WAIT_S
        setattr(bridge, _COOKIE_DEADLINE_ATTR, deadline)
    return float(deadline)


def _clear_cookie_deadline(bridge: Bridge) -> None:
    """拿到数据了：这回登录态是好的，下次真出问题就重新给一份耐心。"""
    setattr(bridge, _COOKIE_DEADLINE_ATTR, None)


#: 「知乎源共用同一页」这件事每轮只说一遍，别每个源都打一行。
_REUSE_NOTED_ATTR = "zhihu_page_reuse_noted"


def _note_page_reuse(bridge: Bridge, page: str) -> None:
    # 列表接口按 token 取数，不必每个源切页 —— 所以页面上是哪个源都无所谓。
    if getattr(bridge, _REUSE_NOTED_ATTR, False):
        return
    setattr(bridge, _REUSE_NOTED_ATTR, True)
    print(f"    [页面] 复用知乎标签页 {page}", file=sys.stderr)


def _id_from_link(link: str) -> str:
    """从条目链接里取内容 id。

    顺序要紧：回答的链接长的就是 `question/<qid>/answer/<aid>`，得先匹配 answer，
    否则会取成问题 id。`/questions?/` 兼顾 `api.zhihu.com/questions/<id>` 这种接口地址。
    """
    for pattern in (
        r"/answer/(\d+)",
        r"zhuanlan\.zhihu\.com/p/(\d+)",
        r"/pin/(\d+)",
        r"/questions?/(\d+)",
    ):
        m = re.search(pattern, link or "")
        if m:
            return m.group(1)
    return ""


def _web_link(link: str) -> str:
    """把 `api.zhihu.com` 的接口地址换成能打开的网页地址。

    动态接口给「添加了问题」这类条目返回的是 `https://api.zhihu.com/questions/<id>`，
    在阅读器里点开是一坨 JSON。ID 用的是原始链接（见 `_item_id`），所以这里改显示
    用的链接不会让老条目的 id 变化。
    """
    if link.startswith("//"):
        link = "https:" + link
    elif link.startswith("/"):
        link = "https://www.zhihu.com" + link
    m = re.match(r"https?://api\.zhihu\.com/(questions|answers|pins)/(\d+)", link or "")
    if not m:
        return link
    path = {"questions": "question", "answers": "answer", "pins": "pin"}[m.group(1)]
    return f"https://www.zhihu.com/{path}/{m.group(2)}"


def _strip_noscript(content: str) -> str:
    """去掉 <noscript> 兜底块（主要是里面的重复图片）。

    知乎正文的每个 <figure> 里都有两张同样的图：一张是 <noscript> 里的
    无 JS 兜底，另一张是 RichText-ConditionalImagePortal 里的真实图。
    阅读器一般会忽略 <noscript> 标签本身、却照常渲染里面的 <img>，
    同一张图就渲染两次（实测 248 张兜底图全都能在块外找到同一个地址）。

    兜底块里只有图，所以整块丢掉；含别的内容的，拆掉标签、保留内容。
    """
    def repl(m: re.Match) -> str:
        inner = m.group(1)
        return "" if re.search(r"<img\b", inner, re.I) else inner

    return re.sub(r"<noscript\b[^>]*>(.*?)</noscript>", repl, content,
                  flags=re.S | re.I)


# ---------- 链接卡片 ----------
#
# 正文里贴个外站链接（B 站视频、公众号文章、arXiv…）会渲染成一张卡片：
# `.RichText-LinkCardContainer > a.LinkCard`。卡片上的标题和简介由知乎的组件
# **异步**填进去，而实测这个组件在页面上一动不动：卡片滚进视野、等 20 秒、
# 重新加载都一样，标题/简介两行永远停在 `LinkCard-title loading` 的空壳上，
# 连一个网络请求都不发（用 web bridge 在真实浏览器里验过）。直接抓 innerHTML
# 拿到的就是空壳 —— 阅读器里一个 90px 的空白方块，标题和地址全丢了
# （存量 12 张卡片无一例外，全是这个形态）。
#
# 好在要的东西本来就在 DOM 上：标题写在 `<a data-text="...">` 里（作者贴卡片时
# 填的，不是组件抓来的），地址在 href 上（有的还包着一层
# `link.zhihu.com/?target=<URL 编码>` 跳转）。所以这里按页面上本该长成的样子
# 把空壳补上：标题 + 目标地址两行，仍是一个链接。
_LINK_CARD_RE = re.compile(
    r'(<a\b[^>]*\bdata-draft-type="link-card"[^>]*>)(.*?)(</a>)', re.S | re.I
)
_LINK_CARD_TEXT_RE = re.compile(r'\bdata-(?:text|draft-title)="([^"]*)"', re.I)
_LINK_CARD_HREF_RE = re.compile(r'\bhref="([^"]*)"', re.I)
_LINK_CARD_TITLE_RE = re.compile(
    r'<span\b[^>]*class="[^"]*\bLinkCard-title\b[^"]*"[^>]*>(.*?)</span>', re.S | re.I
)
_LINK_ZHIHU_TARGET_RE = re.compile(r'^https?://link\.zhihu\.com/\?target=(.+)$', re.I)


def _link_card_target(href: str) -> str:
    """卡片 href 还原成真实地址：知乎给卡片地址包了一层 link.zhihu.com 跳转。"""
    m = _LINK_ZHIHU_TARGET_RE.match(href or "")
    return unquote(m.group(1)) if m else (href or "")


def _fix_link_cards(content: str) -> str:
    """把没填上的链接卡片补成「标题 + 目标地址」。幂等，重复跑没有副作用。"""
    if not content or "link-card" not in content:
        return content

    def fix(m: re.Match) -> str:
        open_tag, inner, close_tag = m.groups()
        filled = _LINK_CARD_TITLE_RE.search(inner)
        if filled is not None and filled.group(1).strip():
            return m.group(0)  # 页面上已经填好了，别动
        href = _LINK_CARD_HREF_RE.search(open_tag)
        if href is None:
            return m.group(0)  # 认不出来，原样留着，别把内容弄丢
        target = _link_card_target(html.unescape(href.group(1)))
        if not target:
            return m.group(0)
        text = _LINK_CARD_TEXT_RE.search(open_tag)
        title = html.unescape(text.group(1)).strip() if text else ""
        # 简介那一行给的是「哪个站点的哪个地址」（页面上就不带协议头）
        desc = re.sub(r"^https?://", "", target)
        open_tag = (open_tag[:href.start()]
                    + f'href="{html.escape(target, quote=True)}"'
                    + open_tag[href.end():])
        # 两行之间那个 <br> 是给阅读器用的：知乎页面上这两行是靠 CSS
        # （`.LinkCard-title` 是 display:-webkit-box）分行的，而阅读器手里没有
        # 知乎的 CSS，两个 span 会连成一行（`…修理 - bilibili.comwww.bilibili.com/…`）。
        inner = (
            '<span class="LinkCard-contents">'
            f'<span class="LinkCard-title two-line">{html.escape(title or target)}</span>'
            f'<br><span class="LinkCard-desc">{html.escape(desc)}</span>'
            '</span>'
        )
        return open_tag + inner + close_tag

    return _LINK_CARD_RE.sub(fix, content)


# ---------- 公式 ----------
#
# 正文里的公式是 `<span class="ztext-math" data-tex="...">`：页面上靠 MathJax 在浏览器里
# 把它渲染成内联 <svg>，而 feed 里是一份死 HTML，两种形态都不行：
#
# - 抓的时候 MathJax 还没渲染完（常见）：span 里只剩一段原始 TeX 源码（在
#   `.math-holder` 里），阅读器拿它当普通文字显示 —— 整篇公式变成
#   `\mathrm{RCA}_0 \subsetneq \mathrm{WKL}_0 ...` 这种谁也看不懂的东西；
# - 抓的时候已经渲染完：搬过去的 <svg> 里全是 `<use xlink:href="#E1-...">`，
#   而那些字形定义在页面别处一个隐藏 <svg> 的 <defs> 里，没跟着搬过来 ——
#   公式多半渲染成空白。
#
# 所以统一换成知乎自己的公式图接口（老版知乎的正文就是这么发图的，
# `data-eeimg="1"` 是行内、`"2"` 是独立成行的那类）：
#
#   <img class="eeimg" src="https://www.zhihu.com/equation?tex=<URL 编码的 TeX>" alt="<TeX>">
#
# 实测这个接口不要 cookie、不看 Referer，返回的 SVG 字形定义全在同一个文件里，
# 阅读器直接取就能画。alt 留原始 TeX：图片挂了或者阅读器不显示图片时至少还认得出。
_MATH_SPAN_OPEN_RE = re.compile(
    r'<span\b[^>]*class="[^"]*\bztext-math\b[^"]*"[^>]*>', re.I
)
_SPAN_TAG_RE = re.compile(r"</?span\b", re.I)
_MATH_TEX_ATTR_RE = re.compile(r'data-tex="([^"]*)"', re.I)
_MATH_EEIMG_ATTR_RE = re.compile(r'data-eeimg="\s*(\d+)')
_MATH_TEX_SCRIPT_RE = re.compile(
    r'<script\b[^>]*type="\s*math/tex[^"]*"[^>]*>(.*?)</script>', re.S | re.I
)
_MATH_HOLDER_RE = re.compile(
    r'<span\b[^>]*class="[^"]*\bmath-holder\b[^"]*"[^>]*>(.*?)</span>', re.S | re.I
)
_EQUATION_BASE = "https://www.zhihu.com/equation?tex="
_EQUATION_SRC_RE = re.compile(
    r'src="(?:(?:https?:)?//[^"]*?/equation\?tex=|/equation\?tex=)([^"]*)"', re.I
)


def _matching_span_end(content: str, start: int) -> int | None:
    """`start` 是紧跟在 `<span ...>` 之后的位置，返回配平的那个 `</span>` 之后的位置。

    span 里套着 span，正则的 `.*?</span>` 会在第一个 `</span>` 就收手，所以只能数层数。
    """
    depth = 1
    # 直接从偏移量开始，避免每道公式都复制后面整篇文章。
    for m in _SPAN_TAG_RE.finditer(content, start):
        if m.group(0).startswith("</"):
            depth -= 1
            if depth == 0:
                gt = content.find(">", m.end())
                return gt + 1 if gt != -1 else None
        else:
            depth += 1
    return None


def _absolute_equation_src(content: str) -> str:
    """公式图地址补成绝对地址：接口给的正文里是 `//www.zhihu.com/equation?...`。"""
    return _EQUATION_SRC_RE.sub(lambda m: f'src="{_EQUATION_BASE}{m.group(1)}"', content)


def _fix_math(content: str) -> str:
    """把 `ztext-math` 公式换成公式图（见上面那段说明）。幂等，重复跑没有副作用。"""
    if not content or "ztext-math" not in content:
        return _absolute_equation_src(content)

    out: list[str] = []
    pos = 0
    for m in _MATH_SPAN_OPEN_RE.finditer(content):
        if m.start() < pos:  # 已经跟着上一个 span 一起处理掉了
            continue
        tag = m.group(0)
        end = _matching_span_end(content, m.end())
        if end is None:
            # 标签缺失时无法判断公式边界，保留余下原文。
            break
        inner = content[m.end():end]

        tex = _MATH_TEX_ATTR_RE.search(tag)
        if tex is not None:
            raw = tex.group(1)
        else:
            # 没有 data-tex 的两种老写法：MathJax 的 script，或者兜底文字
            script = _MATH_TEX_SCRIPT_RE.search(inner)
            if script is not None:
                raw = script.group(1)
            else:
                holder = _MATH_HOLDER_RE.search(inner)
                raw = re.sub(r"<[^>]+>", "", holder.group(1)) if holder else None

        out.append(content[pos:m.start()])
        text = html.unescape(raw).strip() if raw is not None else ""
        if text:
            eeimg = _MATH_EEIMG_ATTR_RE.search(tag)
            src = _EQUATION_BASE + quote(text, safe="")
            if eeimg is None or eeimg.group(1) == "1":  # 1 = 行内公式
                src += "&amp;inline=true"
            alt = html.escape(text, quote=True)
            out.append(f'<img class="eeimg" src="{src}" alt="{alt}">')
        else:
            out.append(content[m.start():end])  # 认不出来，原样留着，别把内容弄丢
        pos = end
    out.append(content[pos:])
    return _absolute_equation_src("".join(out))


def _clean_zhihu_html(content: str) -> str:
    """清理知乎 DOM 里的正文 HTML。

    主要是图片：知乎是懒加载的，真实地址在 data-original / data-actualsrc 上，
    src 里是个占位图，直接搬过来会全是空白。

    公式要在这里先换掉：下面会把 <script> 整段删掉，公式的 script 就在里面。
    """
    if not content:
        return ""

    content = _strip_noscript(content)
    content = _fix_link_cards(content)
    content = _fix_math(content)

    def fix_img(m: re.Match) -> str:
        tag = m.group(0)
        real = re.search(r"""\sdata-(?:original|actualsrc)\s*=\s*("[^"]+"|'[^']+')""", tag, re.I)
        if not real:
            return tag
        # data-actualsrc 和 data-src 末尾也含有 src，不能把它们当成真正的 src。
        src = "src=" + real.group(1)
        old = re.search(r"""(?<!\S)src\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", tag, re.I)
        if old:
            return tag[:old.start()] + src + tag[old.end():]
        end = -2 if tag.endswith("/>") else -1
        return tag[:end].rstrip() + " " + src + tag[end:]

    content = re.sub(r"<img\b[^>]*>", fix_img, content, flags=re.I)
    content = re.sub(r"<(script|style)\b.*?</\1>", "", content, flags=re.S | re.I)
    return content.strip()


def _rebuild_content(content: str, body: str) -> str:
    """把正文段落换成新的内容，保留开头的动作行和结尾的链接行。

    注意 body 是页面/API 给的原始 HTML，本身就是块级元素（`<p>` 序列），
    不能再套一层 `<p>`，否则就是非法的嵌套 `<p>`。
    """
    content = content or ""
    m = re.match(r"\s*(<p>.*?</p>)", content, re.S)
    head, rest = (m.group(1), content[m.end():]) if m else ("", content)
    tm = re.search(r"(<p><a [^>]*>.*?</a></p>)\s*$", rest, re.S)
    tail = tm.group(1) if tm else ""
    return head + (body or "").strip() + tail


def _has_fulltext(item: Item) -> bool:
    """这条的正文是不是**已经换成了全文**。

    extra.fulltext 单独一个都不够：抓成功（正文换成全文，顺手打上 content_locked）、
    「页面上本来就没有正文」（问题可以没有描述）、「连页面都定位不了」这三种都会打它，
    后两种手里的还是接口给的那半截摘要。所以这里认的是 fulltext + content_locked ——
    只有真把正文换掉的那条路会同时打两个。
    """
    extra = item.extra
    if extra.get("no_fulltext"):
        return False
    return bool(extra.get("fulltext")) and bool(extra.get("content_locked"))


def _publishable(item: Item) -> bool:
    """这条正文能不能进 feed（而不是先扣在 state 里等全文）。

    扣留只在「还有更好的版本在路上」时才有意义：没处理过、也没被判死，下一轮还能
    补上全文（见 `_enrich_fulltext`）。下面这两种，手里这份就是能拿到的最好版本，
    再扣就成了**永久不发** —— 条目一直躺在 state 里、每轮都被扣，却等不来任何东西，
    等于把这条从 feed 里删掉（`zhihu:1791455002_1791403862_44d1cb` 那条视频、
    5 条 type/link 都空的早期残条就是这么隐形了几个月的）：

    - 已经拿到全文（`_has_fulltext`）；
    - 明确「没有全文可抓」（`extra.no_fulltext`）：新类型、没有链接的残条。
      手里那份摘要照发 —— 它可能也是截断的，但「发一份截断的」比「永远不发」
      强的正是这里：发出去至少看得到，扣着连标题都没有。

    反过来，「处理过但没换成全文」（`fulltext` 有、`content_locked` 没有）**不算**
    其中：那条还在 `_enrich_fulltext` 的重试名单里（22a4b3e 之前存下的旧状态多半
    如此），下一轮抓成功能补上，所以照旧扣着。
    """
    return _has_fulltext(item) or bool(item.extra.get("no_fulltext"))


def _link(o: dict) -> str:
    if o.get("target_type") == "answer" and o.get("question_id") and o.get("target_id"):
        return f"https://www.zhihu.com/question/{o['question_id']}/answer/{o['target_id']}"
    url = o.get("link") or ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return "https://www.zhihu.com" + url
    return url


def _action(o: dict) -> str:
    return o.get("action") or VERB_ACTIONS.get(o.get("verb", ""), o.get("verb") or "动态")


def _item_id(o: dict) -> str:
    """时间戳 + 编辑时间 + 内容哈希：稳定、可排序，且不受平台换 ID 影响。

    updated 让本地能识别编辑并重抓新全文。回答对外的 guid 单独保留，见 _prune_edits。
    """
    raw = f"{_action(o)}|{o.get('title', '')}|{_link(o)}"
    created = int(o.get("created") or 0)
    updated = int(o.get("updated") or 0)
    if not created:
        return f"zhihu:{_short_hash(raw)}"
    if updated:
        return f"zhihu:{created}_{updated}_{_short_hash(raw)}"
    return f"zhihu:{created}_{_short_hash(raw)}"


def _https(url: str) -> str:
    """接口给的下一页地址是 http:// 的，在 https 页面里 fetch 会被当混合内容拦掉。"""
    return "https:" + url[len("http:"):] if url.startswith("http://") else url


def _page_key(url: str) -> tuple[str, tuple[str, ...]]:
    """识别仅交换查询参数顺序的循环翻页，不改接口实际请求的 URL。"""
    path, _, query = url.partition("?")
    return path, tuple(sorted(query.split("&")))


def _notification_offset(url: str) -> int:
    """补查只持久化通知接口给出的数字时间游标，不重放任意 URL。"""
    if not same_page(url, NOTIFICATIONS_API):
        return 0
    value = parse_qs(urlsplit(url).query).get("offset", [""])[0]
    return int(value) if value.isdecimal() and len(value) <= 12 else 0


def _activity_query(query: str) -> str:
    """跨轮只保存分页参数。读取旧状态时也要重新校验，地址由当前源生成。"""
    if not isinstance(query, str) or not query or len(query) > 2048:
        return ""
    values = parse_qs(query)
    parts = []
    for name, digits in (("offset", 32), ("page_num", 9), ("limit", 3)):
        if name != "offset" and name not in values:
            continue
        raw = values.get(name, [])
        if (len(raw) != 1 or len(raw[0]) > digits or not raw[0].isascii()
                or not raw[0].isdecimal() or int(raw[0]) <= 0):
            return ""
        parts.append(f"{name}={raw[0]}")
    return "&".join(parts)


def _as_block(content: str) -> str:
    """把一段正文放进 content 时的包装：本身已经是块级元素就别再套 `<p>`。

    通知里那段回复正文有时是纯文本（`自然淘汰不就可以了…`），有时是带 `<p>` 的
    HTML —— 后者再套一层 `<p>` 就是非法嵌套（`_rebuild_content` 那边同理）。
    """
    content = (content or "").strip()
    if not content:
        return ""
    if re.match(r"<(p|div|blockquote|figure|ul|ol|h[1-6])\b", content, re.I):
        return content
    return f"<p>{content}</p>"


def _notification_link(o: dict) -> str:
    """通知指向的那个内容的网页地址；没有就退回通知中心页面。

    内容被删除时接口只给一句「该内容被删除」、`link` 是空的 —— 那种至少让条目
    还能点回通知中心，别留一个空链接。
    """
    return _web_link((o.get("target_link") or "").strip()) or NOTIFICATIONS_PAGE


def _notification_title(o: dict) -> str:
    """通知的标题：`谁 + 干了什么 + ：+ 相关内容`。

    动词本身就带了场景（「回复了回答下你的评论」「喜欢了你的评论」），所以动作
    当标题主体；后面缀上相关内容的标题（问题/文章标题），否则列表里一排
    「某某 喜欢了你的评论」根本看不出是哪条。

    动词有的以空格开头（邀请那条是「 的提问等你来答」、前面接的就是人名），
    所以这里先把整串按空白归一化再拼。
    """
    head = " ".join(f"{o.get('actor', '')} {o.get('verb', '')}".split())
    target = " ".join((o.get("target_text") or "").split())
    if target and target not in head:
        return f"{head}：{target}" if head else target
    return head or "通知"


def _notification_item(o: dict, entry: str) -> Item:
    notice_id = o.get("id")
    if not isinstance(notice_id, (str, int)) or isinstance(notice_id, bool) or not str(notice_id).strip():
        raise ValueError("知乎通知缺少有效的 ID，无法可靠去重")
    created = int(o.get("created") or 0)
    published = datetime.fromtimestamp(created) if created else None
    link = _notification_link(o)
    verb = " ".join((o.get("verb") or "").split())
    target_text = (o.get("target_text") or "").strip()

    # 正文结构和动态那边一致：[动作, (正文), (相关内容), 链接]（见 _body_of）。
    # 动作单独一段是给去重/过滤用的锚点，也省得阅读器列表里只剩标题。
    parts = [f"<p>{html.escape(verb)}</p>"]
    body = _as_block(_clean_zhihu_html(o.get("text") or ""))
    if body:
        parts.append(body)
    if target_text:
        parts.append(f"<p>{html.escape(target_text)}</p>")
    if link:
        parts.append(f'<p><a href="{html.escape(link)}">{html.escape(link)}</a></p>')

    return Item(
        id=f"zhihu-notif:{notice_id}",
        title=_notification_title(o),
        link=link,
        author=o.get("actor", ""),
        published=published,
        content="".join(parts),
        extra={
            "kind": "notification",
            "entry": entry,
            "verb": o.get("verb", ""),
            # 平台会把同类通知合并（多人点赞同一条评论就合成一条）。合并之后
            # 条目的 actors 会变多，但 id 不变 —— 按 id 去重、阅读器不重复提醒，
            # 代价是已收下的那条不会跟着刷新（见 README「阅读器那一侧的缓存」）。
            "merge_count": int(o.get("merge_count") or 0),
        },
    )


def _notification_target(item: Item) -> str:
    """只认具体内容，忽略追踪参数和锚点。已删除内容共用通知首页，不能据此判重。"""
    if item.extra.get("kind") not in ("notification", LIKE_DIGEST) or not item.link:
        return ""
    try:
        url = urlsplit(_web_link(item.link))
    except ValueError:
        return ""
    path = url.path.rstrip("/")
    if not path or path == "/notifications":
        return ""
    path = re.sub(r"^/question/\d+/answer/", "/answer/", path)
    return url.netloc.lower() + path


def _is_follow(item: Item) -> bool:
    # 只收「关注我的」，不包括关注了问题、关注的问题有新回答等通知。
    return str(item.extra.get("verb") or "").strip() in ("关注了你", "关注了您")


def _like_digest(pending: list[Item], now: int) -> Item:
    """用发布时的快照生成一条汇总，后续重抓合并人数时不改已发的内容。"""
    groups: dict[str, list[Item]] = {}
    follows = []
    for item in pending:
        if _is_follow(item):
            follows.append(item)
        else:
            groups.setdefault(_notification_target(item), []).append(item)

    total = 0
    subject = f"{len(groups)} 条内容"
    parts = []
    for group in groups.values():
        first = group[0]
        count = sum(max(1, i.extra.get("merge_count", 0)) for i in group)
        total += count
        target = first.title.partition("：")[2] or first.title
        if len(groups) == 1:
            subject = target
        names = "、".join(i.author for i in group if i.author)
        parts.append(f'<p><a href="{html.escape(first.link)}">{html.escape(target)}</a>'
                     f' · {count} 个赞<br>{html.escape(names)}</p>')

    link = NOTIFICATIONS_PAGE
    if follows:
        count = sum(max(1, i.extra.get("merge_count", 0)) for i in follows)
        title = f"新增 {count} 位关注者"
        if groups:
            title = f"收到 {total} 个赞，{title}"
        parts.append("<p>新关注者</p>")
        for item in follows:
            name = html.escape(item.author or "知乎用户")
            parts.append(f'<p><a href="{html.escape(item.link)}">{name}</a></p>')
    else:
        title = f"收到 {total} 个赞：{subject}"
        if len(groups) == 1:
            link = pending[0].link

    return Item(
        id=f"zhihu-like-digest:{pending[0].id}",
        title=title,
        link=link,
        published=datetime.fromtimestamp(now),
        content="".join(parts),
        # 成员的原始记录可以比汇总更早滚出窗口。重抓这些 ID 时仍要认得它们。
        extra={"kind": LIKE_DIGEST, "like_ids": [i.id for i in pending]},
    )


def _like_members(items: list[Item]) -> dict[str, str]:
    """只在汇总仍在窗口内时保留它的成员索引。"""
    members = {}
    for digest in items:
        if digest.extra.get("kind") != LIKE_DIGEST:
            continue
        # 旧版小窗口里可能只剩汇总本身，仍能从 GUID 确认首个成员。
        first = digest.id.removeprefix("zhihu-like-digest:")
        if first.startswith("zhihu-notif:"):
            members[first] = digest.id
        ids = digest.extra.get("like_ids")
        if isinstance(ids, list):
            members.update((mid, digest.id) for mid in ids if isinstance(mid, str))
    return members


def _hidden_notification(item: Item) -> bool:
    return "like_pending_since" in item.extra or "like_digest_id" in item.extra


def _is_like(item: Item) -> bool:
    # “喜欢了你的评论”属于点赞，“回复了回答下你的评论”直接发布。
    return str(item.extra.get("verb") or "").strip().startswith(("喜欢", "赞同", "点赞", "赞了"))


def _notification_window(
    items: list[Item], limit: int, ignored_ids: set[str], *,
    delayed: set[str] | None = None, previous_head: Item | None = None,
) -> list[Item]:
    """分别保留最近的单条/汇总和接口原始记录，待汇总通知两边都不占位置。"""
    window = []
    raw_left = limit
    now = int(time.time())
    previous_time = sort_key(previous_head) if previous_head and previous_head.published else float("inf")
    for item in items:
        if item.id in ignored_ids:
            item.extra.pop("like_pending_since", None)
        elif delayed and item.id in delayed and (limit > 0 or sort_key(item) > previous_time):
            # 新回复刚好占满窗口时，仍保留上次刷新后收到的赞和关注。不把旧历史重新排队。
            item.extra["like_pending_since"] = now
        if "like_pending_since" in item.extra:
            window.append(item)
            continue
        if "like_digest_id" in item.extra or item.id in ignored_ids:
            # 保留最近的原始记录，便于核对短页和续查缺口。再早的只需汇总里的 ID。
            if raw_left > 0:
                window.append(item)
        elif limit > 0:
            window.append(item)
            limit -= 1
        if item.extra.get("kind") != LIKE_DIGEST:
            raw_left -= 1
    return window


class _PageRestricted(RuntimeError):
    """知乎明确拒绝了详情页请求，本轮不重复导航。"""


@register
class ZhihuProvider(Provider):
    type = "zhihu"
    browser_group = "www.zhihu.com"
    lightweight_url = "https://www.zhihu.com/robots.txt"
    description = "知乎个人主页动态 / 通知中心（options.mode）"

    #: fetch 时顺手取好的源图标（见 `_member_avatar`），feed_image 直接返回。
    _image_url = ""
    _first_page: dict | None = None
    _notification_limit: int | None = None
    _badge_head: list[Item] | None = None
    _scan_gap: dict | None = None
    _answer_bodies: dict[tuple[str, int], str] | None = None

    @property
    def mode(self) -> str:
        mode = str(self.opt("mode", MODE_ACTIVITIES) or MODE_ACTIVITIES).strip()
        if mode not in MODES:
            raise ValueError(
                f"zhihu: 未知的 mode={mode!r}，可选：{'、'.join(MODES)}"
            )
        return mode

    def page_url(self) -> str:
        if self.mode == MODE_NOTIFICATIONS:
            return NOTIFICATIONS_PAGE
        return PROFILE.format(token=self.require("token"))

    def validate_options(self) -> None:
        if self.mode == MODE_NOTIFICATIONS:
            self.entry_name()
        else:
            self.require("token")

    def feed_image(self, bridge: Bridge | None) -> str:
        return self._image_url

    def _avatar_target(self) -> tuple[str, str]:
        if self.mode == MODE_NOTIFICATIONS:
            return "me", ME_API
        token = str(self.require("token"))
        return f"member:{token}", MEMBER_API.format(token=quote(token, safe=""))

    def _member_avatar(self, bridge: Bridge, first: dict | None = None) -> str:
        """复用与首页同时取回的头像，失败时只重试头像。"""
        key, url = self._avatar_target()
        if key in _AVATAR_CACHE:
            return _AVATAR_CACHE[key]

        def attempt() -> dict:
            nonlocal first
            res, first = first, None
            if res is None:
                res = bridge.evaluate(AVATAR_JS.replace("__URL__", url))
            if not res or not res.get("ok"):
                detail = (
                    (res or {}).get("error")
                    or (res or {}).get("status")
                    or "接口没有返回头像"
                )
                raise RuntimeError(detail)
            return res

        # 头像只是锦上添花，但输出文件每轮重写：这轮取不到，XML 里的 <image>
        # 就没了。所以短暂重试两次，别让一次风控把手里的头像弄丢。
        try:
            result = self.retry(
                attempt, attempts=3, delay_s=2, label=f"知乎头像（{key}）"
            )
        except StopRequested:
            raise
        except Exception as e:
            print(f"    [头像] 取 {key} 的头像失败：{e}", file=sys.stderr)
            return ""
        avatar = _avatar_size(
            str(result.get("avatar_url") or ""),
            str(result.get("avatar_url_template") or ""),
        )
        if not avatar:
            return ""
        avatar = _https(avatar)
        _AVATAR_CACHE[key] = avatar
        return avatar

    def setup(self, bridge: Bridge) -> None:
        """确保当前标签页在知乎上 —— 同站里已经有页面就直接复用，不切页。

        列表接口的 token 在 URL 里（`api/v3/moments/<token>/activities`），页面是
        哪个答主的、是不是通知中心，都不影响返回什么 —— 只要页面在 `www.zhihu.com`
        上，请求就是同站的、带得上登录 cookie。所以四个动态源共用一页就够了，
        不必为了日志好看每轮多加载四次整页；复用只报一行 `[页面] 复用知乎标签页 …`。

        真正要防的只有跨站那一种：上一条源是 B 站时当前标签页还停在 `t.bilibili.com`
        上（后台标签页，脚本刚把新标签页开出来就跑过来了），那时 fetch 属于跨站，
        `SameSite=Lax` 的登录 cookie 一个都不带，接口只会回「请求参数异常，请升级
        客户端后重试。」（见 PAGE_CHECK_JS 的说明）。所以只有页面不在知乎上时才导航，
        并且等它真的落地 —— navigate 是异步的，返回时新文档未必 commit。

        页面用 `bridge.current_page()` 问，不是直接 evaluate：知乎排在第一个（或者
        只跑一个知乎源）时本 session 里连一个标签页都还没有，daemon 对空 session 跑
        evaluate 会直接报错（`has no tab — navigate or find_tab first`），拿不到 href
        就当「页面不对」处理，然后 ensure_tab 新开一个 —— 那正是这里要的。
        """
        expected = self.page_url()
        page = bridge.current_page()
        current = str(page.get("href") or "")
        if page.get("host") == "www.zhihu.com":
            self._lightweight = same_page(current, self.lightweight_url)
            if self._lightweight and not self.opt("lightweight", True):
                self._setup_regular(bridge)
                return
            if not same_page(current, expected):
                _note_page_reuse(bridge, current)
            return
        if not self._try_lightweight(bridge):
            self._setup_regular(bridge)

    def _setup_regular(self, bridge: Bridge) -> None:
        super()._setup_regular(bridge)
        expected = self.page_url()
        if self._settle(bridge, expected, PAGE_SETTLE_S) is None:
            print(f"    [标签页] 当前标签页还没落到 {expected}，重新打开", file=sys.stderr)
            self._goto(bridge, expected)

    def _settle(self, bridge: Bridge, expected: str, timeout_s: float) -> str | None:
        """等当前标签页的 location.href 变成 expected；等到了返回它，超时返回 None。"""
        deadline = time.monotonic() + timeout_s
        while True:
            current = bridge.evaluate("location.href") or ""
            if same_page(current, expected):
                return current
            if time.monotonic() >= deadline:
                return None
            self.pause(0.4)

    def _goto(self, bridge: Bridge, url: str) -> str:
        """把标签页导航到 url，等它落地后返回落地时的 URL。

        第一次沿用当前标签页（调用方刚确认过它是本 session 自己的标签页）；
        没落到 url 上就换新标签页再来一次 —— 当前标签页偶尔会和浏览器里真正在
        跑的那份文档对不上，重开一个能绕开卡住的那个。
        """
        for attempt in range(2):
            args: dict = {"url": url}
            if attempt:
                args["newTab"] = True
            else:
                args["group_title"] = self.opt("group_title")
            bridge.call("navigate", args)
            current = self._settle(bridge, url, PAGE_SETTLE_S)
            if current is not None:
                return current
        return bridge.evaluate("location.href") or ""

    def _notification_history(self) -> list[Item]:
        # 本地生成的汇总不占知乎接口的分页位置。
        return [i for i in self.previous_items if i.extra.get("kind") != LIKE_DIGEST]

    def _probe_limit(self) -> int:
        """只在两小时内成功读过完整首页时，允许先核对前几条。"""
        size = int(self.opt("probe_limit", 0))
        limit = int(self.opt("limit", 20))
        history = self._notification_history()
        if not 0 < size < limit or len(history) < limit:
            return 0
        head = history[0].extra
        if (head.get("entry") != self.entry_name() or head.get("scan_limit") != limit
                or head.get("scan_gap")):
            return 0
        age = time.time() - float(head.get("full_scan_at") or 0)
        return size if 0 <= age < 7200 else 0

    def _first_url(self, probe: int = 0, *, offset: int = 0) -> str:
        if self.mode == MODE_NOTIFICATIONS:
            limit = probe or int(self.opt("limit", 20))
            return f"{NOTIFICATIONS_API}?limit={limit}&offset={offset}&entry_name={self.entry_name()}"
        return API.format(token=quote(str(self.require("token")), safe="")) + "?offset=0&page_num=1"

    def _with_avatar(self, code: str) -> str:
        key, avatar_url = self._avatar_target()
        if key in _AVATAR_CACHE:
            return code
        avatar = AVATAR_JS.replace("__URL__", avatar_url)
        return (
            f"(async () => {{ {PAGE_CHECK_JS} "
            f"const [list, avatar] = await Promise.all([{code}, {avatar}]);"
            "return {...list, avatar}; })()"
        )

    def prefetch(self, bridge: Bridge, peers: list[ZhihuProvider]) -> None:
        """先发较慢的通知请求，同页最多同时取两个源的首页。只缓存成功结果。"""
        jobs = []
        for provider in [self, *peers]:
            try:
                if not provider.opt("prefetch", True) or int(provider.opt("max_pages", 5)) < 1:
                    continue
                if self._lightweight and not provider.opt("lightweight", True):
                    continue
                notifications = provider.mode == MODE_NOTIFICATIONS
                template = NOTIFICATIONS_EXTRACT_JS if notifications else EXTRACT_JS
                probe = provider._probe_limit() if notifications else 0
                code = template.replace("'__URL__'", json.dumps(provider._first_url(probe)))
                code = provider._with_avatar(code.replace("__PAGE_CHECK__", PAGE_CHECK_JS))
                jobs.append((provider, notifications, code, probe))
            except (ValueError, TypeError):
                # 配置错误交给该源自己的 fetch 报告，不连累同组其他源。
                continue
        if len(jobs) < 2:
            return
        jobs.sort(key=lambda job: not job[1])
        tasks = ",".join(f"() => ({code})" for _, _, code, _ in jobs)
        script = """
        (async () => {
          const tasks = [__TASKS__], results = [];
          let next = 0;
          async function worker() {
            while (next < tasks.length) {
              const i = next++;
              results[i] = await tasks[i]();
            }
          }
          await Promise.all([worker(), worker()]);
          return results;
        })()
        """.replace("__TASKS__", tasks)
        try:
            results = bridge.evaluate(script)
        except BridgeError as e:
            print(f"    [知乎] 预取失败，改为逐个抓取：{e}", file=sys.stderr)
            return
        if isinstance(results, list) and len(results) == len(jobs):
            for (provider, _, _, probe), result in zip(jobs, results):
                if isinstance(result, dict) and result.get("ok"):
                    if probe:
                        result["_probe"] = probe
                    provider._first_page = result
                elif probe:
                    # 短页预取已经失败，直接走常规分页，不再重复同一请求。
                    provider._skip_probe = True

    def fetch(self, bridge: Bridge, known_ids: set[str]) -> list[Item]:
        self._answer_bodies = {}
        self._image_url = ""
        self._badge_head = None
        self._scan_gap = None
        if self.mode == MODE_NOTIFICATIONS:
            # 只剩 ID 的汇总成员已有快照，继续参与增量检查，不能每轮都当新记录
            # 写进归档。清除红点要核对完整的接口首页，所以在取完之后才剔除。
            compact = _like_members(self.previous_items).keys() - known_ids if known_ids else set()
            items = self._fetch_notifications(bridge, known_ids | compact)
            return [i for i in items if i.id not in compact] if compact else items
        return self._fetch_activities(bridge, known_ids)

    def _fetch_activities(self, bridge: Bridge, known_ids: set[str]) -> list[Item]:
        head = next((i for i in self.previous_items if i.id in known_ids and i.published), None)
        if not head or int(self.opt("max_pages", 5)) < 2:
            # 首次抓取和 --force 没有历史边界。只有一页配额时优先检查首页。
            items, _, _ = self._fetch_pages(bridge, known_ids)
            return items

        api = self._first_url().partition("?")[0]
        stored = next((i.extra["scan_gap"] for i in self.previous_items
                       if i.id in known_ids and i.extra.get("scan_gap")), None)
        gap = stored if isinstance(stored, dict) else {}
        query = _activity_query(gap.get("cursor", ""))
        until = gap.get("until")
        boundary = gap.get("until_id")
        head_time = int(head.published.timestamp())
        if (not query or type(until) is not int or not 0 < until <= head_time
                or not isinstance(boundary, str) or not boundary):
            query, until, boundary = "", 0, ""
        items, complete, next_url = self._fetch_pages(
            bridge, known_ids, resume=f"{api}?{query}" if query else "",
            resume_after=head.id, until=until, until_id=boundary,
        )
        if not items:
            return items
        # 短时间内又出现超过 max_pages 的新动态时，先补较新的缺口，仍以最初
        # 的历史边界为终点。翻页中断或游标停滞则留用上次成功记下的位置。
        if stored is not None:
            self._scan_gap = ({"cursor": query, "until": until, "until_id": boundary}
                                  if query and not complete else {})
        if next_url and same_page(next_url, api):
            cursor = _activity_query(urlsplit(next_url).query)
            if cursor and (query or not any(i.id in known_ids for i in items)):
                until = until or head_time
                if until > 0 and (not items[-1].published or items[-1].published.timestamp() >= until):
                    self._scan_gap = {"cursor": cursor, "until": until, "until_id": boundary or head.id}
        return items

    def _fetch_pages(self, bridge: Bridge, known_ids: set[str],
                     entry: str | None = None, *,
                     resume: str = "", resume_after: str = "",
                     until: int = 0, until_id: str = "") -> tuple[list[Item], bool, str]:
        """返回去重的动态或通知、是否抵达末页或已知页、达到页数上限时的游标。"""
        max_pages = int(self.opt("max_pages", 5))
        url = self._first_url()
        visited = set()
        items: dict[str, Item] = {}
        attempts = int(self.opt("list_retries", 2)) + 1
        delay_s = float(self.opt("list_retry_delay_s", 15))
        label = f"知乎通知（{NOTIFICATION_ENTRIES[entry]}）" if entry else "知乎动态"
        template = NOTIFICATIONS_EXTRACT_JS if entry else EXTRACT_JS
        # 旧版留下的待补回答可能已不在首页。补查仍受 max_pages 限制，
        # 越过增量边界后只取待补正文，不把更早的动态当作新条目。
        needed = {i.id for i in self.previous_items
                  if i.id in known_ids and i.extra.get("held") and _answer_id(i)} if not entry else set()
        backfill_only = False

        for page in range(1, max_pages + 1):
            visited.add(_page_key(url))
            current_offset = _notification_offset(url) if entry else 0
            try:
                result = self.retry(
                    lambda u=url, p=page: self._fetch_page(bridge, u, p, template=template, label=label),
                    attempts=1 if backfill_only else attempts, delay_s=delay_s, label=f"{label}第 {page} 页",
                )
            except StopRequested:
                raise
            except (RuntimeError, BridgeError, OSError) as exc:
                if not backfill_only:
                    raise
                print(f"    [知乎] 补查旧动态失败，保留已取得的列表：{exc}", file=sys.stderr)
                return list(items.values()), True, ""

            raw_items = result.get("items") or []
            page_items = [_notification_item(o, entry) if entry else self._to_item(o) for o in raw_items]
            if not entry and self._answer_bodies is not None:
                for row, item in zip(raw_items, page_items):
                    needed.discard(item.id)
                    body = row.get("answer_html")
                    if (_answer_id(item) and _revision(item) and isinstance(body, str) and body):
                        self._answer_bodies.setdefault((item.link, _revision(item)), body)
            # 游标落在上一页末尾时，两页可能重叠。不要让后一页的旧副本
            # 覆盖首页较新的合并人数，也避免重复归档。
            reached = False
            for item in page_items:
                if backfill_only:
                    continue
                # 补查以缺口出现前的时间为界。旧条目可能早已滚出 state，
                # 不应一路翻到账号第一条通知，更不能把旧历史作为新增发出。
                if until and item.published:
                    stamp = item.published.timestamp()
                    if stamp < until:
                        reached = True
                        continue
                    if stamp == until and (item.id == until_id if until_id else item.id in known_ids):
                        reached = True
                items.setdefault(item.id, item)

            if reached or result.get("is_end") or not result.get("next"):
                return list(items.values()), True, ""
            if not page_items:
                break
            url = _https(result["next"])
            # 动态首页持续插入少量新内容时，只要接上了上轮头条，就能把本轮
            # 剩余的页数用来补查，不必再消耗一整页确认已知记录。
            rejoined = resume and resume_after and resume_after in items
            if backfill_only or rejoined or (known_ids and all(i.id in known_ids for i in page_items)):
                if (not until and needed and page < max_pages and _page_key(url) not in visited
                        and same_page(url, self._first_url())):
                    backfill_only = True
                elif not until:
                    return list(items.values()), True, ""
                if resume:
                    url, resume = resume, ""
            offset = _notification_offset(url) if entry else 0
            if _page_key(url) in visited or (current_offset and offset >= current_offset):
                break
            if page == max_pages:
                return list(items.values()), False, url

        # 循环游标或有下一页的空页，不代表全量同步完成。
        return list(items.values()), False, ""

    # ---------- 通知中心 ----------

    def after_save(self, items: list[Item], bridge: Bridge | None) -> None:
        if (not items or not self._badge_head or bridge is None or self.mode != MODE_NOTIFICATIONS
                or self.entry_name() != "all" or self.opt("clear_badge") is not True):
            return
        expected = [(i.id, i.extra["merge_count"], int(i.published.timestamp()) if i.published else 0)
                    for i in self._badge_head]
        script = (CLEAR_BADGE_JS.replace("__RECENT__", self._first_url(len(expected)))
                  .replace("__EXPECTED__", json.dumps(expected)))
        try:
            result = bridge.evaluate(script)
        except BridgeError as e:
            result = {"error": str(e)}
        if not isinstance(result, dict) or not result.get("ok"):
            detail = result.get("error") if isinstance(result, dict) else None
            print(f"    [知乎] 未能清除全部通知红点：{detail or '没有返回结果'}", file=sys.stderr)
        elif result.get("cleared"):
            print("    [知乎] 已清除通知红点", file=sys.stderr)

    _skip_probe = False

    def _probe_notifications(self, bridge: Bridge, known_ids: set[str], entry: str) -> list[Item] | None:
        """核对短页，不能确认时交给常规分页，不消耗完整首页的重试次数。"""
        skip, self._skip_probe = self._skip_probe, False
        probe = self._probe_limit()
        if self._first_page is not None:
            prefetched = self._first_page.get("_probe")
            if not prefetched:
                return None  # 预取的是完整首页，直接交给常规分页。
            if prefetched != probe or skip:
                # 预取后可能已过两小时或改为强制刷新，不能拿短页冒充完整首页。
                self._first_page = None
                return None
        history = self._notification_history()
        if not probe or skip:
            return None
        try:
            result = self._fetch_page(bridge, self._first_url(probe), 1,
                                      template=NOTIFICATIONS_EXTRACT_JS)
            recent = [_notification_item(o, entry) for o in result.get("items") or []]
        except StopRequested:
            raise
        except (RuntimeError, ValueError, TypeError, OverflowError) as e:
            print(f"    [知乎] 通知增量检查失败，改查完整首页：{e}", file=sys.stderr)
            return None
        if len(recent) != probe:
            return None
        # 新通知只插在最前面、后面至少连续三条与上轮开头完全一致时，
        # 短页已覆盖新增区间，无需再请求完整首页和下一页。
        start = next((i for i, item in enumerate(recent) if item.id in known_ids), probe)
        if start:
            if probe - start < 3 or len({item.id for item in recent}) != probe:
                return None
            for item, following in zip(recent[:start], recent[1:]):
                if (item.id == "zhihu-notif:" or not item.published or not following.published
                        or item.published <= following.published):
                    return None
        for item, old in zip(recent[start:], history):
            if item.id not in known_ids:
                return None
            # 排除本地附加的扫描时间等字段，同时核对正文、动作和合并人数。
            if any(old.extra.get(k) != v for k, v in item.extra.items()):
                return None
            if replace(item, extra=old.extra) != old:
                return None
        if start:
            # 新头条接续上次完整检查的时限，持续有新消息也不能推迟复查。
            head = history[0].extra
            recent[0].extra.update(full_scan_at=head["full_scan_at"], scan_limit=head["scan_limit"])
        return recent

    def _fetch_notifications(self, bridge: Bridge, known_ids: set[str]) -> list[Item]:
        entry = self.entry_name()
        # 短页无法确认增量时从完整首页重抓，不沿用短页游标或消耗 max_pages 配额。
        if int(self.opt("max_pages", 5)) > 0:
            recent = self._probe_notifications(bridge, known_ids, entry)
            if recent is not None:
                self._badge_head = recent
                self._scan_gap = {}
                return recent

        head = next((i for i in self.previous_items
                     if i.id in known_ids and i.extra.get("entry") == entry), None)
        gap = (head.extra.get("scan_gap") or {}) if head else {}
        if not isinstance(gap, dict) or not all(
                isinstance(gap.get(k), int) and gap[k] > 0 for k in ("offset", "until")):
            gap = {}
        items, complete, next_url = self._fetch_pages(
            bridge, known_ids, entry, resume=self._first_url(offset=gap["offset"]) if gap else "",
            until=gap.get("until", 0))
        offset = _notification_offset(next_url)
        limit = int(self.opt("limit", 20))
        if complete:
            self._badge_head = items[:limit]
        # 仅增量轮次在翻满仍未接上历史时记录缺口。初次抓取和 --force
        # 没有旧边界，不自动向更早的历史扩展。至少两页才有首页之外的补查配额。
        if items and head and head.published:
            overlap = any(i.id in known_ids for i in items)
            if offset and (gap or not overlap) and int(self.opt("max_pages", 5)) > 1:
                until = gap.get("until", int(head.published.timestamp()))
                if offset >= until > 0:
                    if gap and overlap:
                        offset = min(offset, gap["offset"])
                    gap = {"offset": offset, "until": until}
            # 连续两批新消息都超过分页上限时，上一轮的头条可能根本没抓到。
            # 合并后再清理旧标记，整个源只保留一个有效的补查位置。
            self._scan_gap = {} if complete else gap
            if gap:
                items[0].extra["scan_gap"] = self._scan_gap or None
        if items and int(self.opt("probe_limit", 0)) > 0:
            # 显式清零以覆盖本地同 ID 条目可能带着的上轮标记。
            checked = int(time.time()) if complete and len(items) >= limit else 0
            items[0].extra.update(full_scan_at=checked, scan_limit=limit)
        return items

    def entry_name(self) -> str:
        """通知分类（`entry_name`），默认全部通知。"""
        entry = str(self.opt("entry_name", "all") or "all").strip()
        if entry not in NOTIFICATION_ENTRIES:
            known = "、".join(f"{k}（{v}）" for k, v in NOTIFICATION_ENTRIES.items())
            raise ValueError(f"zhihu: 未知的通知分类 entry_name={entry!r}，可选：{known}")
        return entry

    def _fetch_page(self, bridge: Bridge, url: str, page: int,
                    template: str = EXTRACT_JS,
                    label: str = "知乎动态") -> dict:
        """抓一页列表。失败抛异常，由 retry_call 决定要不要重来。"""
        if page == 1 and self._first_page is not None:
            result, self._first_page = self._first_page, None
            _clear_cookie_deadline(bridge)
            self._image_url = self._member_avatar(bridge, result.pop("avatar", None))
            return result
        list_code = template.replace("'__URL__'", json.dumps(url)).replace("__PAGE_CHECK__", PAGE_CHECK_JS)
        code = self._with_avatar(list_code) if page == 1 else list_code
        first_avatar = None
        deadline = _cookie_deadline(bridge)
        repairs = 0
        result = None
        while True:
            result = self._evaluate_list(bridge, code)
            if result and "avatar" in result:
                first_avatar = result.pop("avatar")
                code = list_code  # 登录态恢复期间只重试列表
            if not result or result.get("ok"):
                _clear_cookie_deadline(bridge)
                break
            if result.get("not_on_page") and repairs < 2:
                # 页面不在知乎上：跟接口本身没关系，等多久都是同一句「请求参数异常」。
                # 切回目标页面立刻重来一次，别让它白占 retry_call 那 15 秒的重试。
                repairs += 1
                print(f"    [标签页] {result.get('error')}，切回 {self.page_url()} 后重试",
                      file=sys.stderr)
                self.setup(bridge)
                continue
            if not result.get("no_cookie"):
                # 接口失败不等于没登录（风控也是同一句话）。登录 cookie 是
                # HttpOnly 的，看 document.cookie 判断不了，单独问一次 /api/v4/me。
                if _logged_in(bridge) is False:
                    result = dict(result, no_cookie=True,
                                  error="知乎接口返回未登录（/api/v4/me 不是 200）")
            remaining = deadline - time.monotonic()
            if result.get("no_cookie") and remaining > 0:
                # 页面没问题，是浏览器这边暂时交不出登录 cookie（冷启动、刚唤醒最
                # 典型）。在原地快重试没用（线上就是这么三连失败的），这里拉长间隔
                # 慢慢等 —— 什么都不用做，时间到了它自己就好。
                # 注意别在这里 reload 页面：那是用户正在看的窗口，反复刷新很难受，
                # 而且也没有证据说刷新能加快恢复。
                wait = min(COOKIE_RETRY_S, remaining)
                print(f"    [登录态] {result.get('error')}，{wait:.0f}s 后再看一次"
                      f"（等浏览器把登录 cookie 交出来，最多等到 {remaining:.0f}s 后）",
                      file=sys.stderr)
                self.pause(wait)
                continue
            break
        if not result or not result.get("ok"):
            detail = (result or {}).get("error") or result
            if result and result.get("no_cookie"):
                detail = f"{detail}；请在浏览器里确认知乎还登着（或用 ./main.sh clean 后重跑）"
            raise RuntimeError(f"知乎接口返回异常（{label}第 {page} 页）: {detail}")
        if page == 1:
            self._image_url = self._member_avatar(bridge, first_avatar)
        return result

    def _to_item(self, o: dict) -> Item:
        created = int(o.get("created") or 0)
        published = datetime.fromtimestamp(created) if created else None
        # 接口对「添加了问题」这类动态给的是 api.zhihu.com 的链接，换成能打开的网页地址。
        # 条目 id 由 _item_id(o) 用原始链接算（见那边的说明），所以这里不影响去重。
        link = _web_link(_link(o))
        title = o.get("title") or _first_line(o.get("preview", "")) or _action(o)
        preview = o.get("preview", "")

        parts = [f"<p>{html.escape(_action(o))}</p>"]
        if preview:
            parts.append(f"<p>{html.escape(preview)}</p>")
        if link:
            parts.append(f'<p><a href="{html.escape(link)}">{html.escape(link)}</a></p>')

        return Item(
            id=_item_id(o),
            # 标题不带动作前缀，直接是「作者 + 空格 + 标题」，和 B 站那边保持一致。
            # 动作（收藏了回答/回答了问题/…）没有丢，还在正文第一段里。
            title=f"{o.get('author', '')} {title}".strip(),
            link=link,
            author=o.get("author", ""),
            published=published,
            content="".join(parts),
            extra={
                "type": o.get("target_type", ""),
                "verb": o.get("verb", ""),
                # 内容的当前版本（0 = 这个类型拿不到）。id 和「旧版本该不该清掉」
                # 都靠它判断，见 _item_id / _identity。
                "updated": int(o.get("updated") or 0),
            },
        )

    def _activity_window(self, items: list[Item], limit: int) -> list[Item]:
        """只为跨越窗口边界的同一内容补回已发布版和最新候选版。"""
        window = super().trim_history(items, limit)
        if len(items) <= limit:
            return window
        # 编辑前后发布时间通常相同，刚好位于边界时，只按时间截断就会
        # 永远丢掉新版。若新版来自更晚的收藏动态，也不能先裁掉原 guid。
        combine = self.opt("dedupe_by_content", True)
        groups: dict[tuple[str, str], list[Item]] = {}
        for item in window:
            if key := _identity(item, combine_answers=combine):
                groups.setdefault(key, []).append(item)
        boundary = set()
        for item in items[limit:]:
            key = _identity(item, combine_answers=combine)
            if key in groups:
                groups[key].append(item)
                boundary.add(key)
        previous = {i.id for i in self.previous_items}
        keep = set()
        for key in boundary:
            group = groups[key]
            if key[0] != "answer" and len({_revision(i) for i in group}) == 1:
                continue
            for version in _version_candidates(group, "", previous):
                if version is not None:
                    keep.add(version.id)
        window.extend(i for i in items[limit:] if i.id in keep)
        return window

    def _place_scan_gap(self, items: list[Item]) -> None:
        """缺口属于整个源。仅在保留的最新记录上放一个游标，清掉各旧版本上的游标。"""
        for item in items:
            item.extra.pop("scan_gap", None)
        if self._scan_gap:
            entry = self.entry_name() if self.mode == MODE_NOTIFICATIONS else None
            head = next((i for i in items if i.id not in self.pruned_ids and i.published
                         and (not entry or i.extra.get("entry") == entry)), None)
            if head:
                head.extra["scan_gap"] = dict(self._scan_gap)

    def trim_history(self, items: list[Item], limit: int) -> list[Item]:
        if self.mode != MODE_NOTIFICATIONS:
            window = self._activity_window(items, limit)
            if self._scan_gap is not None:
                self._place_scan_gap(window)
            return window

        # 先标记再裁剪。待汇总通知不挤掉 RSS 末尾的旧条目，也不会在高峰期先被裁掉。
        self._notification_limit = limit
        enabled = float(self.opt("like_digest_hours", 0)) > 0
        # 队列可能远超 history。提前识别关键词命中的赞和关注，让它们只占原始记录的
        # 配额。真正的过滤和日志仍由 postprocess 针对窗口内条目完成。
        keywords = self.common.get("exclude_keywords")
        ignored_ids = set()
        if keywords and len(items) > limit and (enabled or any(_hidden_notification(i) for i in items)):
            exclude_by_keywords(
                [i for i in items if _is_like(i) or _is_follow(i)], keywords, text_of=self.keyword_text,
                on_drop=lambda i, _: ignored_ids.add(i.id),
            )
        known = {i.id for i in self.previous_items}
        seen = {_notification_target(i) for i in self.previous_items}
        # 旧版只在原始记录上标记汇总归属，裁剪前补齐仍能确认的成员。
        legacy = {i.id: i for i in items
                  if i.extra.get("kind") == LIKE_DIGEST and "like_ids" not in i.extra}
        if legacy:
            for item in items:
                if digest := legacy.get(item.extra.get("like_digest_id")):
                    digest.extra.setdefault("like_ids", []).append(item.id)
        members = _like_members(items)
        delayed = set()
        # 从旧到新，同一轮首次遇到的内容也只单发一次。上线前已发布的条目原样保留。
        # 关注链接指向各自的个人主页，从第一条起就汇总，无需匹配历史链接。
        for item in reversed(items):
            target = _notification_target(item)
            if item.id in members:
                item.extra["like_digest_id"] = members[item.id]
                item.extra.pop("like_pending_since", None)
            elif enabled and item.id not in known and (
                _is_follow(item) or (target and target in seen and _is_like(item))
            ):
                delayed.add(item.id)
            seen.add(target)

        head = self.previous_items[0] if self.previous_items else None
        window = _notification_window(items, limit, ignored_ids, delayed=delayed, previous_head=head)
        if self._scan_gap is not None:
            self._place_scan_gap(window)
        return window

    def _group_notifications(self, items: list[Item], merged: list[Item]) -> list[Item]:
        interval = float(self.opt("like_digest_hours", 0)) * 3600
        now = int(time.time())
        for item, _ in self.dropped_items:
            item.extra.pop("like_pending_since", None)
        pending = [i for i in items if "like_pending_since" in i.extra]
        if pending and now - min(i.extra["like_pending_since"] for i in pending) >= interval:
            # 从首条待发通知起算，后续点赞或关注不推迟截止时间。没有新通知时也能发出。
            digest = _like_digest(pending, now)
            limit = self._notification_limit
            # 同秒抵达的评论优先。汇总会被立刻裁掉或挤掉一条本轮新回复时，
            # 保留队列到下次刷新，保证回复至少进入一次订阅。
            ignored_ids = {i.id for i, _ in self.dropped_items if _is_like(i) or _is_follow(i)}
            singles = [i for i in merged if not _hidden_notification(i) and i.id not in ignored_ids]
            edge = singles[limit - 1] if limit and len(singles) >= limit else None
            if (edge is None or (not edge.extra.get("scan_gap") and sort_key(edge) < sort_key(digest)
                                 and any(i.id == edge.id for i in self.previous_items))):
                for item in pending:
                    del item.extra["like_pending_since"]
                    item.extra["like_digest_id"] = digest.id
                merged.append(digest)
                merged.sort(key=sort_key, reverse=True)
                if limit is not None:
                    merged[:] = _notification_window(merged, limit, ignored_ids)
                self.derived_items += 1

        dropped = {i.id for i, _ in self.dropped_items}
        kept = [i for i in merged if i.id not in dropped]
        visible = [i for i in kept if not _hidden_notification(i)]
        self.grouped_items = len(kept) - len(visible)
        return visible

    def postprocess(self, items: list[Item], bridge: Bridge) -> list[Item]:
        if self.mode == MODE_NOTIFICATIONS:
            return self._group_notifications(super().postprocess(items, bridge), items)
        merged = items
        # 上一轮在正文里标的 ＋/－ 记号先还原成干净正文：去重、编辑幅度、关键词
        # 过滤都只看原文。最后再按 extra.edit_base 重新标注（见 _annotate_edit）。
        for item in items:
            # 老版本曾在补全文前登记摘要。首次补全失败后若作者先编辑，
            # 旧候选会误拦同一摘要的新版本，即使从来没有一版真正进过 RSS。
            if item.extra.get("held"):
                _forget_owner(self.seen_content, item)
            clean = item.extra.get("edit_clean")
            if clean:
                if _answer_id(item):
                    # 老版差异标注可能截短正文或去掉图片，直接恢复完整 HTML。
                    item.extra.pop("edit_clean")
                else:
                    item._annotated = item.content
                item.content = clean
        items = super().postprocess(items, bridge)
        # 存量条目的 content 在抓下来那一刻就存进 state 了，光修抓取逻辑清不掉
        # 里面的 <noscript> 兜底图（这类条目 extra.fulltext 已标记，不会再重抓），
        # 所以每次跑都统一过一遍。幂等，重复跑没有副作用。
        for item in items:
            item.content = _strip_noscript(item.content)
        if self.opt("dedupe_by_content", True):
            items = self._answer_candidates(items)
        # 同一条内容出现多个版本（updated 不同）时，这些条目先不过正文去重 ——
        # 编辑可能发生在接口摘要之外，两版的摘要往往一模一样，交给正文去重会直接
        # 把新版本吞掉，`_prune_edits` 就没机会比全文。先去重再补全文，最后补一次。
        versions = (
            _edit_versions(items) if self.opt("dedupe_by_content", True) else set()
        )
        if self.opt("dedupe_by_content", True):
            # 指纹要在补全文之前算好并粘住（见 _dedup_key）：跳过去重的版本条目
            # 也要带着摘要指纹，最后那轮去重才不会拿全文算出一个对不上的键。
            for item in items:
                _dedup_key(item)
            items, self.published_content = _dedupe_by_content(
                items,
                seen=self.seen_content,
                memory_days=self.opt("dedupe_memory_days", 45),
                on_drop=self.note_drop,
                skip=versions,
            )
        if self.opt("fulltext", True):
            items = self._enrich_fulltext(items, bridge)
        # 回答等新版全文到手后静默替换，文章等其他类型继续比较编辑幅度。
        items = self._prune_edits(items)
        if self._scan_gap and self.pruned_ids:
            # 裁剪时的头条可能刚被新版替换。
            self._place_scan_gap(merged)
        # 这轮被压下、留在 state 里但不出现在 RSS 的条数（cli 从「过滤掉」里减掉）。
        # 按 state 里现有的标记数，不是「本轮新压下几条」—— 压下的版本会一直留到
        # 下一次编辑，只算一次的话后面每轮都会把它误算成「过滤掉」。
        self.suppressed_edits = sum(
            1 for i in items if i.extra.get("edit_suppressed")
        )
        # 被压下的版本留在 state 里（下一轮接着拿来比），但不进 RSS；
        # 被新版本取代的旧版本同样不进 RSS（cli 还会把它们从 state 里剔掉）。
        items = [
            i for i in items
            if i.id not in self.pruned_ids and not i.extra.get("edit_suppressed")
        ]
        if self.opt("fulltext", True):
            # 还能补上全文的**先不发**（见 _publishable 和 _enrich_fulltext 的说明）：
            # 动态接口给的摘要是平台截断过的半截正文，发出去阅读器就按 guid 收下了，
            # 之后我们把全文补进 state、feed 也换了，阅读器里那条却不会刷新 —— 残篇
            # 就永久留在那儿了（换 guid 能逼它重收，但同一篇会在阅读器里变成两条，
            # 不值当）。所以宁可晚几轮：条目留在 state 里（cli 存的是 merged）接着补，
            # 补上再发。
            #
            # max_fulltext_per_run <= 0 是「全文这功能关掉」的意思（见 _enrich_fulltext），
            # 那种情况没有「补完再发」可言，照旧直接发摘要。
            if int(self.opt("max_fulltext_per_run", 30)) > 0:
                all_items = items
                self.held_ids = {
                    i.id for i in all_items if not _publishable(i)
                }
                # 「扣过没」要跟着条目存进 state：下一轮补上全文、这条真的进了 RSS 时，
                # cli 得知道「它是扣过一轮才出来的」，不然既不会通知 hub、也不会计进
                # 「新增」（它的 id 早就在 state 里了，看起来跟一直在窗口里没两样）。
                # 摘标记由 cli 做（它才是决定「这轮到底发了什么」的那层），这里只负责记。
                for i in all_items:
                    if i.id in self.held_ids:
                        i.extra["held"] = True
                        _forget_owner(self.published_content, i)
                if self.held_ids:
                    items = [i for i in all_items if i.id not in self.held_ids]
                    print(f"    [全文] {len(self.held_ids)} 条全文还没到手，"
                          f"本轮先不发（补上再发）")
        # 同一篇内容换个动作又出现一次（回答了问题 / 收藏了回答）：正文指纹认不出
        # 它们时按链接兜底（见 _dedupe_twins）。
        if self.opt("dedupe_by_content", True):
            items = _dedupe_twins(
                items,
                seen=self.seen_content,
                published=self.published_content,
                on_drop=self.note_drop,
            )
        # 对第一轮跳过的版本做最终去重，同时把指纹的归属转给新版。
        if versions and self.opt("dedupe_by_content", True):
            items, self.published_content = _dedupe_by_content(
                items,
                seen=self.published_content,
                memory_days=self.opt("dedupe_memory_days", 45),
                on_drop=self.note_drop,
                ignore_owner=True,
            )
        # 同一回答改了摘要后可能只剩另一条收藏动态。按回答 ID 补一份记忆，
        # 沿用正文指纹的保留期。只登记最终可见的版本，不登记正在等全文的候选。
        if self.published_content is not None and float(self.opt("dedupe_memory_days", 45)) > 0:
            now = datetime.now().isoformat(timespec="seconds")
            for item in items:
                answer = _answer_id(item)
                if answer:
                    key = f"answer:{answer}"
                    first = _seen_time(self.published_content.get(key)) or now
                    self.published_content[key] = f"{first}|{item.id}"
        # 公式换成公式图（见 _fix_math 的说明）、空壳链接卡片补上标题（见
        # _fix_link_cards 的说明）。这两个和全文一样，存量条目的 content 是抓下来
        # 那一刻存进 state 的，改抓取逻辑清不掉老内容，所以每轮统一过一遍，幂等。
        # 放在最后是有意的：正文指纹按摘要算、算出来就粘住（见 _dedup_key），
        # 这里动 content 不该影响去重结果。
        for item in items:
            item.content = _fix_math(item.content)
            item.content = _fix_link_cards(item.content)
        # 编辑标注：就在正文原位置标出改动（＋整段新增 / －整段删除 /
        # 〔－旧〕〔＋新〕段内小改），不单独提到开头 —— 读者要的是上下文。
        # 放在最最后：记号不该参与去重、编辑幅度、公式/卡片这些处理。
        for item in items:
            base = item.extra.pop("edit_base", None)
            if base is not None:
                item.extra["edit_clean"] = item.content
                item._annotated = _annotate_edit(base, item.content)
            elif item.extra.get("edit_clean"):
                item.extra["edit_clean"] = item.content
            annotated = getattr(item, "_annotated", None)
            if annotated:
                item.content = annotated
        return items

    # ---------- 编辑 ----------

    def _answer_candidates(self, items: list[Item]) -> list[Item]:
        """每个回答只比较已发布版和最新候选版，避免把收藏、赞同也各比一次。"""
        seen = _prune_seen(self.seen_content, self.opt("dedupe_memory_days", 45))
        owners = {_seen_owner(v) for v in seen.values()}
        groups: dict[str, list[Item]] = {}
        for item in items:
            answer = _answer_id(item)
            if answer:
                groups.setdefault(answer, []).append(item)

        hidden = set()
        for answer, group in groups.items():
            owner = _seen_owner(seen.get(f"answer:{answer}"))
            if owner and not any(i.id == owner for i in group):
                for item in group:
                    hidden.add(item.id)
                    self.note_drop(item, "同一回答已发布过（跨窗口去重）")
                continue
            published, latest = _version_candidates(group, owner, owners)
            latest.extra.pop("edit_suppressed", None)
            for item in group:
                if item is published or item is latest:
                    continue
                hidden.add(item.id)
                if (_revision(item) < _revision(latest)
                        and (item.extra.get("edit_suppressed") or item.extra.get("held"))):
                    self.pruned_ids.add(item.id)
                else:
                    self.note_drop(item, "同一回答的重复动作或旧版本")
        return [i for i in items if i.id not in hidden]

    def _prune_edits(self, items: list[Item]) -> list[Item]:
        """挑出同一条内容里该进 RSS 的那一版。

        动态接口只返回内容的**当前版本**（带 updated），所以一条回答被编辑之后，
        state 里会同时留着旧版本（旧 id）和新版本。按内容身份分组后：

        - 回答：保留原 guid 和时间，全文到手才原位更新，不产生新提醒。
        - 其他类型改动**够大**：发新版本，旧版本从 state 里清掉（`pruned_ids`）。
        - 新版本**只改了几个字**（默认 ≤ 50 字且 ≤ 正文的 5%，见 `_edit_chars`）：
          不重发，新版本留在 state 里（标 `edit_suppressed`）等下一次编辑再比。
        - 更早的多个版本一律清掉：每个身份最多留「已发布的一版 + 最新的被压下的一版」。

        比较只看可见文字，图片整个不比 —— 知乎图片 CDN 的主机名（pic1 / picx /
        pica）每次抓都可能换一个，留着它的话**一个字没改**也会被当成编辑。
        """
        if self.mode == MODE_NOTIFICATIONS:
            # 通知是平台生成的一条条记录，只有当前版本，没有「同一条内容被编辑」
            # 这回事（extra.updated 一律 0）。
            return items

        groups: dict[tuple[str, str], list[Item]] = {}
        for item in items:
            key = _identity(item, combine_answers=self.opt("dedupe_by_content", True))
            if key:
                groups.setdefault(key, []).append(item)

        chars_limit = int(self.opt("edit_ignore_chars", 50))
        ratio_limit = float(self.opt("edit_ignore_ratio", 0.05))
        # 没开全文或配额为零时，直接使用摘要。
        compare = (
            bool(self.opt("fulltext", True))
            and int(self.opt("max_fulltext_per_run", 30)) > 0
        )
        dropped: set[str] = set()

        for group in groups.values():
            if len(group) < 2:
                continue
            group.sort(key=_revision, reverse=True)
            newest = group[0]
            older = group[1:]
            # 被压下或仍在等全文的版本都没进过 RSS，不能拿它们当基准。
            published = next(
                (i for i in older if not i.extra.get("edit_suppressed") and not i.extra.get("held")), None
            )

            if _answer_id(newest):
                if compare and not _publishable(newest):
                    # 失败时仍展示已经发过的完整版本，候选版留给下一轮。
                    continue
                if published is not None and not published.extra.get("held"):
                    newest.extra["rss_guid"] = published.rss_guid
                    date = publication_date(published)
                    if date:
                        newest.extra["rss_pubdate"] = date.isoformat()
                    # 上次等待补全的是一次编辑，不是第一次发布。
                    newest.extra.pop("held", None)
                newest.extra.pop("edit_suppressed", None)
                dropped.update(i.id for i in older)
                continue

            if newest.extra.get("edit_suppressed") or published is None:
                # 这版上一轮就判过「改得太少」，或者没有可比的已发布版本：
                # 当前该发的那版留着，更早的压下版本清掉。
                winner = published or newest
            else:
                if compare and not _publishable(newest):
                    # 全文还没到手：这轮不判，交给扣留逻辑（下一轮补上再比）。
                    continue
                if compare:
                    old_text = _edit_text(published.content)
                    changed = _edit_chars(published.content, newest.content)
                    limit = min(chars_limit, int(len(old_text) * ratio_limit))
                    if changed <= limit:
                        newest.extra["edit_suppressed"] = True
                        # 上轮扣着的标记跟着失效：这版压根不会进 RSS。
                        newest.extra.pop("held", None)
                        print(f"    [编辑] {_first_line(newest.title, 40)}："
                              f"只改了 {changed} 字（正文 {len(old_text)} 字），"
                              f"不重发")
                        winner = published
                    else:
                        print(f"    [编辑] {_first_line(newest.title, 40)}："
                              f"改了 {changed} 字，发新版本")
                        # 记下旧版正文，等公式/链接卡片都处理完，再把新旧两版
                        # 的差异就地标进正文（见 _annotate_edit）。
                        newest.extra["edit_base"] = published.content
                        for old in older:
                            dropped.add(old.id)
                        continue
                else:
                    # 没开全文 / 配额为 0：手里只有摘要，比不了改动大小，
                    # 退回老行为 —— 新版直接发、旧版本清掉。
                    for old in older:
                        dropped.add(old.id)
                    continue

            # 除了当前这版和「这轮刚被压下的最新版」，更早的版本都可以清掉 ——
            # state 里每个身份最多留两份，不会随着反复编辑一直长。
            for old in group:
                if old is winner or old is newest and old.extra.get("edit_suppressed"):
                    continue
                dropped.add(old.id)

        if dropped:
            self.pruned_ids.update(dropped)
            print(f"    [编辑] 清掉 {len(dropped)} 条被新版本取代的旧条目")
        return items

    # ---------- 全文 ----------

    def _enrich_fulltext(self, items: list[Item], bridge: Bridge) -> list[Item]:
        """给还没有全文的条目补上正文。

        全文存在 state 里（extra.fulltext 标记），所以每条只会抓一次：
        新增几条就只抓几篇。首次启用时历史条目会按 max_fulltext_per_run
        分批补齐，不会让单次运行卡太久。

        补不完的（配额用完了，或者抓失败了）**不发** —— 这条会一直留在 state 里
        接着补，直到补上为止，不会退回去发那半截摘要：动态接口给的摘要是平台截断
        过的正文，发出去阅读器按 guid 收下就再也不刷新了（见 README「阅读器那一侧
        的缓存」）。要发的 id 记在 held_ids，由 postprocess 那层扣掉。

        确实**没有**全文可抓的（新的动态类型、没有链接的残条）记 `no_fulltext`：
        不再重试、也不算进「待补」。但它**照摘要发**（见 `_publishable`）——
        扣着不会等来全文，只会让这条永远不出现在 feed 里。
        """
        pending = [
            i for i in items
            if not _has_fulltext(i) and not i.extra.get("no_fulltext")
        ]
        budget = int(self.opt("max_fulltext_per_run", 30))

        if budget <= 0:
            # 配额关掉了（0）：那就没有「补完再发」这回事，照旧直接发摘要。
            return items
        # 回答、收藏、编辑可能同时指向同一页面。网页只返回当前正文，
        # 在本批待补条目间共享一次请求；已锁定的旧版本不参与，仍用于比较编辑。
        todo: dict[tuple[str, str, str], list[Item]] = {}
        for item in pending:
            item_type = item.extra.get("type", "")
            item_id = _id_from_link(item.link)
            # 连页面都定位不了的：type 不在选择器表里（知乎又出了新类型），或者根本
            # 没有链接 / 从链接里取不出 id —— 早期抓下来的条目里有 type、link 都空着的。
            # 这种重试多少次都一样，标 `no_fulltext` 让它别再占配额、也别每轮报一次
            # （state 里记着，只打这一次）。手里那份摘要照发（见 `_publishable`）：
            # 扣着等不来全文，只会让这条永远不出现在 feed 里。
            if item_type not in FULLTEXT_SELECTORS or not item_id:
                item.extra["no_fulltext"] = True
                print(f"    [全文] {item_type or '(无类型)'} {item_id or '(无链接)'} "
                      f"没有可用的页面选择器，取不到全文，照摘要发（不再重试）")
                continue
            # 预算按实际请求的页面算。没有选择器的类型和同页的其他动作
            # 不会再多发请求，也无需把它们留到下一轮。
            key = (item_type, _web_link(item.link), item_id)
            if key in todo or len(todo) < budget:
                todo.setdefault(key, []).append(item)

        from_list = 0
        for key, group in list(todo.items()):
            if key[0] != "answer" or not self._answer_bodies:
                continue
            revisions = {_revision(item) for item in group}
            if len(revisions) != 1:
                continue
            raw = self._answer_bodies.get((key[1], revisions.pop()))
            body = _clean_zhihu_html(raw) if raw else ""
            if body:
                for item in group:
                    item.content = _rebuild_content(item.content, body)
                    item.extra.update(fulltext=True, content_locked=True)
                del todo[key]
                from_list += 1
        if from_list:
            print(f"    [全文] 直接从知乎动态列表补全 {from_list} 条回答")
        if todo:
            print(f"    [全文] 还有 {len(todo)} 个页面需要单独获取")
        jobs = list(todo)
        batch: dict[str, dict] = {}
        for n, (item_type, url, item_id) in enumerate(jobs, 1):
            group = todo[(item_type, url, item_id)]
            if (not batch and item_type == "answer" and n < len(jobs)
                    and jobs[n][0] == "answer" and self.opt("batch_answers", True)):
                batch = self._fetch_answer_pair(bridge, url, jobs[n][1])
            try:
                if url in batch:
                    body = self._fetched_body(item_type, url, batch.pop(url))
                    if body is None:
                        # 这一篇已经直取过，只有失败的那篇才走页面渲染。
                        body = self._fulltext_with_retry(bridge, item_type, url, item_id,
                                                         render_first=True)
                else:
                    body = self._fulltext_with_retry(bridge, item_type, url, item_id)
            except _PageRestricted as e:
                print(f"    [全文] {e}，剩余详情下轮再试", file=sys.stderr)
                break
            except StopRequested:
                raise
            except Exception as e:
                # 不标记：下一轮接着补（正文还是半截，所以这一轮不发）。
                print(f"    [全文] 失败 {item_type}/{item_id}: {e}", file=sys.stderr)
            else:
                for item in group:
                    if body:
                        item.content = _rebuild_content(item.content, body)
                    # 问题本来就可能没有描述，空正文也算完成。
                    item.extra["fulltext"] = True
                    item.extra["content_locked"] = True
                got = f"{len(body)} 字符" if body else "页面没有正文"
                print(f"    [全文] {n}/{len(todo)} {item_type} {item_id} ({got})")
            if not batch and n < len(todo):
                self.pause(random.randint(ITEM_DELAY_MS, ITEM_DELAY_MS + 2000) / 1000)
        return items

    def _fetch_answer_pair(self, bridge: Bridge, first: str, second: str) -> dict[str, dict]:
        """同一标签页只并发两次只读 HTML 请求，导航和失败重试仍按顺序执行。"""
        urls = [first, second]
        if not all(url.startswith("https://www.zhihu.com/") for url in urls):
            return {}
        fetch = _fetch_page_js(FULLTEXT_SELECTORS["answer"][1])
        try:
            results = bridge.evaluate(f"Promise.all({json.dumps(urls)}.map({fetch}))")
        except BridgeError:
            return {}
        if not isinstance(results, list) or len(results) != len(urls):
            return {}
        return {url: result if isinstance(result, dict) else {}
                for url, result in zip(urls, results)}

    def _fulltext_with_retry(self, bridge: Bridge, item_type: str, url: str,
                             item_id: str, *, render_first: bool = False) -> str:
        # 文章页更容易被风控随机重定向，多给几次机会
        max_retries = 4 if item_type == "article" else 2
        retry_sleep = 12 if item_type == "article" else 10
        for attempt in range(max_retries + 1):
            try:
                if render_first and attempt == 0:
                    return self._from_page(bridge, item_type, url)
                return self._fulltext(bridge, item_type, url, item_id)
            except (StopRequested, _PageRestricted):
                raise
            except RuntimeError:
                if attempt >= max_retries:
                    raise
                self.pause(retry_sleep)

    def _fulltext(self, bridge: Bridge, item_type: str, url: str, item_id: str) -> str:
        if item_type == "pin":
            # 想法优先走 API：页面会随机重定向到别的想法，而 API 返回结构化内容块
            try:
                return self._pin_api(bridge, item_id)
            except StopRequested:
                raise
            except RuntimeError:
                pass
        # 同源页面先直取 HTML（见 _fetch_page_js）：比整页导航快一个数量级。
        # 取不到 / 折叠 / 跨源时返回 None，退回下面的导航路径，行为不变。
        fast = self._from_fetched_page(bridge, item_type, url)
        if fast is not None:
            return fast
        return self._from_page(bridge, item_type, url)

    def _from_fetched_page(self, bridge: Bridge, item_type: str, url: str) -> str | None:
        """用 fetch + DOMParser 取正文；不适用时返回 None（交给 _from_page）。

        只处理同源页面：当前标签页和 url 不同源时直接放弃（交叉源 fetch 会被
        CORS 拦掉，等它失败也是白等）。答案页的 SSR HTML 里正文和参考文献
        都是全的，和导航后从 DOM 取到的内容一致（实测逐字相同）。
        """
        selectors = FULLTEXT_SELECTORS.get(item_type)
        if selectors is None:
            return None
        _, content_sels = selectors
        target_host = urlsplit(url).hostname or ""
        host = str(bridge.evaluate("location.hostname") or "")
        if not target_host or host != target_host:
            return None

        val = bridge.evaluate(f"({_fetch_page_js(content_sels)})({json.dumps(url)})")
        return self._fetched_body(item_type, url, val)

    @staticmethod
    def _fetched_body(item_type: str, url: str, val: dict | None) -> str | None:
        """单篇和批量直取共用同一套重定向、折叠和正文完整性检查。"""
        final_url = str((val or {}).get("finalUrl") or "")
        if final_url and not same_page(final_url, url):
            # 回答被删/想法随机跳转时，落地页上可能是别人的正文。
            # 问题没有描述也必须先确认拿到的是原问题页面。
            print(f"    [全文] 直取页面被重定向到 {final_url}，改走页面渲染", file=sys.stderr)
            return None
        if not val or not val.get("ok"):
            reason = (val or {}).get("reason") or "空返回"
            # 问题没有描述时页面上本来就没有正文，不算失败；其他情况退回导航，
            # 让 _from_page 按原来的规则判断（重定向、风控、折叠……）。
            if item_type in OPTIONAL_CONTENT_TYPES and reason == "未找到页面正文":
                return ""
            print(f"    [全文] 直取页面失败（{reason}），改走页面渲染", file=sys.stderr)
            return None
        if val.get("collapsed"):
            print("    [全文] 页面正文是折叠的，改走页面渲染", file=sys.stderr)
            return None
        body = _clean_zhihu_html(val.get("content", ""))
        return body if body or item_type in OPTIONAL_CONTENT_TYPES else None

    def _from_page(self, bridge: Bridge, item_type: str, url: str) -> str:
        selectors = FULLTEXT_SELECTORS.get(item_type)
        if selectors is None:
            # 知乎新出的动态类型：还没配选择器，明说而不是悄悄当成功
            raise RuntimeError(f"还没有 {item_type!r} 这类页面的选择器（FULLTEXT_SELECTORS）")
        title_sels, content_sels = selectors
        # 在当前标签页里导航（不是新开标签），抓完由 session 统一清理。
        # _goto 会回读确认真的到了目标页，没到就（换新标签页）再来一次 ——
        # 否则这里会拿着上一页的 DOM 当正文，或者被下面的重定向检查误判成风控。
        final_url = self._goto(bridge, url)
        if not same_page(final_url, url):
            raise RuntimeError(f"页面被重定向到 {final_url}（内容不可用或触发风控）")

        val = bridge.evaluate(_extract_js(title_sels, content_sels))
        # 等待正文稳定的几秒里也可能发生二次跳转。
        rendered_url = (val or {}).get("finalUrl") or final_url
        if not same_page(rendered_url, url):
            raise RuntimeError(f"渲染期间被重定向到 {rendered_url}")
        if val and val.get("status") in (403, 429):
            raise _PageRestricted(f"知乎详情页返回 HTTP {val['status']}")
        if not val or not val.get("hasContent"):
            if item_type in OPTIONAL_CONTENT_TYPES:
                # 问题可以没有描述（很常见），页面上就没有那块 —— 不是抓取失败
                return ""
            raise RuntimeError("未找到页面正文（可能被风控拦截）")
        if val.get("collapsed"):
            # 「显示全部」没点上，手里这份是带「…」的半截；与其把它锁进 state，
            # 不如报失败让上层重来一次
            raise RuntimeError("正文仍是折叠状态（没能点开「显示全部」）")

        body = _clean_zhihu_html(val.get("content", ""))
        if not body and item_type not in OPTIONAL_CONTENT_TYPES:
            raise RuntimeError("清理后页面正文为空")
        return body

    def _pin_api(self, bridge: Bridge, pin_id: str) -> str:
        # fetch 只带当前标签页的 cookie：页面不在知乎上时这个接口必定回
        # 「请求参数异常」，那就别试了，直接交给 _from_page 去导航到想法页。
        host = bridge.evaluate("location.hostname") or ""
        if host != "www.zhihu.com":
            raise RuntimeError(f"当前标签页不在知乎上（{host or '(空)'}）")
        r = bridge.fetch_json(f"https://www.zhihu.com/api/v4/pins/{pin_id}")
        if not r.get("ok"):
            raise RuntimeError(f"pin API 请求失败: status={r.get('status')} error={r.get('error')}")
        body = r.get("body") or {}
        if "error" in body:
            raise RuntimeError(f"pin API 返回错误: {body['error']}")

        blocks = body.get("content")
        if not isinstance(blocks, list):
            raise RuntimeError("pin API 返回内容为空")

        parts = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("content"):
                parts.append(block["content"])
            elif block.get("type") == "image" and block.get("url"):
                parts.append(f'<img src="{block["url"]}">')
            elif block.get("type") == "link_card" and block.get("url"):
                title = block.get("data_draft_title") or block["url"]
                parts.append(f'<a href="{block["url"]}">{title}</a>')
            elif block.get("url"):
                parts.append(f'<a href="{block["url"]}">{block["url"]}</a>')

        content = _clean_zhihu_html("\n".join(parts))
        if not content:
            raise RuntimeError("pin API 返回内容为空")
        return content


def _body_of(content: str) -> str:
    """从渲染好的 content 里取正文段落。

    结构固定为 [动作, (正文), (链接)]，动作段是纯文本、链接段以 <a 开头，
    所以去掉首段和链接段剩下的就是正文。
    """
    paras = re.findall(r"<p>(.*?)</p>", content or "", re.S)
    body = [p for p in paras[1:] if not p.lstrip().startswith("<a ")]
    return " ".join(body).strip()


def _dedup_key(item: Item) -> str | None:
    """条目正文指纹，第一次算出来就粘在 extra 上。

    必须粘住：全文补全会把 content 换成整篇 HTML，那时再按 content 算
    指纹就跟原来的摘要对不上了，同一对「回答了问题 / 收藏了回答」会重新
    变成两条。
    """
    key = item.extra.get("dedup_key")
    if key:
        return key
    body = _body_of(item.content)
    if not body:
        return None
    key = hashlib.md5(body.encode("utf-8")).hexdigest()
    item.extra["dedup_key"] = key
    return key


def _answer_id(item: Item) -> str:
    if item.extra.get("type") != "answer":
        return ""
    match = re.search(r"/answer/(\d+)", item.link or "")
    return match.group(1) if match else ""


def _revision(item: Item) -> int:
    return int(item.extra.get("updated") or 0)


def _version_candidates(group: list[Item], owner: str, owners: set[str]) -> tuple[Item | None, Item]:
    """同一内容只需比较已发布版与最新候选版，裁剪和去重使用一致的选择规则。"""
    previous = [
        i for i in group
        if not i.extra.get("edit_suppressed") and not i.extra.get("held")
        and (i.id in owners or i.extra.get("rss_guid") or _has_fulltext(i))
    ]
    published = max(previous, key=lambda i: (
        i.id == owner, bool(i.extra.get("rss_guid")), i.id in owners, _has_fulltext(i),
        _revision(i), -sort_key(i)
    ), default=None)
    # 相同更新时间只需一份正文。优先延续已发布的动作，避免仅因收藏
    # 换了 guid；若此前没有发布，照旧选时间最早的动态。
    latest = max(group, key=lambda i: (
        _revision(i), i is published,
        bool(published and i.extra.get("verb") == published.extra.get("verb")),
        _has_fulltext(i), -sort_key(i),
    ))
    return published, latest


def _identity(item: Item, combine_answers: bool = True) -> tuple[str, str] | None:
    """回答按回答 ID 合并动作；其他类型保持原来的链接 + 动作。"""
    if combine_answers and (answer := _answer_id(item)):
        return ("answer", answer)
    if not item.link:
        return None
    return (item.link, str(item.extra.get("verb") or ""))


def _edit_text(content: str) -> str:
    """比较编辑幅度用的正文：去掉图片、标签和空白，只留可见文字。

    图片必须整个去掉：知乎图片 CDN 的主机名（pic1 / picx / pica）每次抓都可能
    换一个，同一个 `v2-…` 图片的地址会跟着变。留着它的话「一个字没改」也会被
    算成编辑（实测同一篇回答 30 分钟里就换过一轮）。
    """
    text = re.sub(r"<img\b[^>]*>", "", content or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", "", html.unescape(text))


def _edit_ops(old: str | list[str], new: str | list[str]) -> list[tuple[str, int, int, int, int]]:
    """固定两端没动的文字或段落，只把中间交给 SequenceMatcher。

    重复字很多时整段比较会很慢，还可能把「甲甲甲甲 → 甲乙甲甲」
    中的一处替换对齐为两字插入、两字删除。返回的下标仍对应原始序列。
    """
    start = 0
    left, right = len(old), len(new)
    while start < left and start < right and old[start] == new[start]:
        start += 1
    while left > start and right > start and old[left - 1] == new[right - 1]:
        left -= 1
        right -= 1

    ops = []
    if start:
        ops.append(("equal", 0, start, 0, start))
    if left > start or right > start:
        sm = difflib.SequenceMatcher(None, old[start:left], new[start:right], autojunk=False)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            ops.append((tag, start + i1, start + i2, start + j1, start + j2))
    if left < len(old):
        ops.append(("equal", left, len(old), right, len(new)))
    return ops


def _edit_chars(old: str, new: str) -> int:
    """两个版本之间改动了多少字（插入 + 删除 + 替换里较长的那边）。"""
    old_text, new_text = _edit_text(old), _edit_text(new)
    if old_text == new_text:
        return 0
    return sum(
        max(i2 - i1, j2 - j1)
        for tag, i1, i2, j1, j2 in _edit_ops(old_text, new_text)
        if tag != "equal"
    )


_BLOCK_RE = re.compile(
    r"<p\b[^>]*>.*?</p>|<blockquote\b[^>]*>.*?</blockquote>"
    r"|<figure\b[^>]*>.*?</figure>|<h[1-6]\b[^>]*>.*?</h[1-6]>",
    re.S | re.I,
)


def _plain_text(content: str) -> str:
    """一段 HTML 的可见文字：去掉图片和标签，空白压成一个空格。"""
    text = re.sub(r"<img\b[^>]*>", "", content or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _blocks(content: str) -> list[tuple[str, str, str]]:
    """正文切成块：[(匹配用的文字, 展示用的文字, 原始 HTML)]。

    按块比而不是按字比：知乎的编辑常常是整段新增/搬位置，逐字 diff 会把一段
    没动的话拆成一堆碎片，反而看不出改了什么。块与块之间没被选择器覆盖的
    HTML（表格之类）也当成一块留着 —— 标注版正文是拿这些块拼回去的，漏一块
    就等于把那段内容删了。
    """
    text = content or ""
    blocks: list[tuple[str, str, str]] = []
    pos = 0
    for m in _BLOCK_RE.finditer(text):
        if m.start() > pos:
            gap = text[pos:m.start()]
            if gap.strip():
                blocks.append((_edit_text(gap), _plain_text(gap), gap))
        raw = m.group(0)
        blocks.append((_edit_text(raw), _plain_text(raw), raw))
        pos = m.end()
    tail = text[pos:]
    if tail.strip():
        blocks.append((_edit_text(tail), _plain_text(tail), tail))
    return blocks


def _mark(block: str, mark: str) -> str:
    """把记号插在块的开头（开标签之后），原有 HTML 不动。"""
    return re.sub(r"^(\s*<[a-zA-Z][^>]*>)",
                  lambda m: m.group(1) + mark, block, count=1)


def _diff_para(old_text: str, new_text: str, context: int = 40) -> str:
    """单个段落内的逐字差异，用纯文本记号标出来。

    不靠颜色：RSS 阅读器基本都会把 inline style 洗掉，`－` / `＋` 和 `〔…〕`
    这类记号即使标签被拆光了也还在。两侧没动的部分只在改动点附近留一点上下文。
    """
    ops = _edit_ops(old_text, new_text)
    parts: list[str] = []
    for n, (tag, i1, i2, j1, j2) in enumerate(ops):
        if tag != "equal":
            if tag in ("delete", "replace") and i1 < i2:
                parts.append("〔－" + html.escape(old_text[i1:i2]) + "〕")
            if tag in ("insert", "replace") and j1 < j2:
                parts.append("〔＋" + html.escape(new_text[j1:j2]) + "〕")
            continue
        seg = new_text[j1:j2]
        if not seg:
            continue
        if len(seg) <= context * 2 + 1:
            parts.append(html.escape(seg))
        elif n == 0:
            parts.append("…" + html.escape(seg[-context:]))
        elif n == len(ops) - 1:
            parts.append(html.escape(seg[:context]) + "…")
        else:
            parts.append(html.escape(seg[:context]) + "…"
                         + html.escape(seg[-context:]))
    return "<p>" + "".join(parts) + "</p>"


def _annotate_edit(old: str, new: str) -> str:
    """把新旧两版的差异就地标进新版正文，返回可以直接发出去的正文。

    不单独把差异提到开头：那样读者看不到上下文。这里按段落块对齐，保持原文
    顺序和位置：

    - 没动的块：原样保留（链接、图片、公式都在）；
    - 新增的块：在块首插入 `＋`；
    - 删除的块：在原位置保留旧块，块首插入 `－`；
    - 只改了一点的段：整段换成带 `〔－旧〕〔＋新〕` 记号的文字（这一段的行内
      格式会丢，换来的是能看清具体改了哪几个字）。

    全部是纯文本记号，不依赖 style —— RSS 阅读器洗掉样式也照样看得懂。
    比较的是**可见文字**：图片地址每轮都可能变，掺进来会满屏都是「改了」。
    """
    old_blocks = _blocks(old)
    new_blocks = _blocks(new)
    if not old_blocks or not new_blocks:
        return new
    old_keys = [b[0] for b in old_blocks]
    new_keys = [b[0] for b in new_blocks]
    if old_keys == new_keys:
        return new

    out: list[str] = []
    for tag, i1, i2, j1, j2 in _edit_ops(old_keys, new_keys):
        if tag == "equal":
            out.extend(b[2] for b in new_blocks[j1:j2])
            continue
        if tag == "insert":
            out.extend(_mark(b[2], "＋") for b in new_blocks[j1:j2])
            continue
        if tag == "delete":
            out.extend(_mark(b[2], "－") for b in old_blocks[i1:i2])
            continue
        # replace：同一位置的新旧两段配成一对，段内逐字标；配不上的整段列。
        pairs = min(i2 - i1, j2 - j1)
        for p in range(pairs):
            old_b = old_blocks[i1 + p]
            new_b = new_blocks[j1 + p]
            matches = sum(end - start for tag, start, end, _, _ in _edit_ops(old_b[0], new_b[0])
                          if tag == "equal")
            # 沿用 SequenceMatcher.ratio() 的 2 * 匹配长度 / 总长度 >= 0.5。
            if old_b[1] and new_b[1] and 4 * matches >= len(old_b[0]) + len(new_b[0]):
                out.append(_diff_para(old_b[1], new_b[1]))
            else:
                out.append(_mark(old_b[2], "－"))
                out.append(_mark(new_b[2], "＋"))
        out.extend(_mark(b[2], "－") for b in old_blocks[i1 + pairs:i2])
        out.extend(_mark(b[2], "＋") for b in new_blocks[j1 + pairs:j2])
    return "".join(out)


def _edit_versions(items: list[Item]) -> set[str]:
    """同一条内容出现了多个版本（updated 不同）时，返回这些条目的 id。

    它们不能走普通的正文去重：编辑常常发生在接口摘要之外，新旧两版的摘要
    一模一样 —— 真去重的话新版本会被当成「重复正文」直接吞掉，`_prune_edits`
    就没机会拿全文比改动大小了。这些条目在补完全文、版本定下来之后再统一去重。
    """
    groups: dict[tuple[str, str], list[Item]] = {}
    for item in items:
        key = _identity(item)
        if key:
            groups.setdefault(key, []).append(item)
    out: set[str] = set()
    for group in groups.values():
        if len(group) < 2:
            continue
        stamps = {int(i.extra.get("updated") or 0) for i in group}
        if len(stamps) > 1:
            out.update(i.id for i in group)
    return out


def _seen_time(value) -> str:
    """指纹表的值是「首次发布时间|发布它的条目 id」；老格式只有时间。"""
    return str(value or "").split("|", 1)[0]


def _seen_owner(value) -> str:
    """指纹表里记的发布者（条目 id）；老格式没有记，返回空串。"""
    raw = str(value or "")
    return raw.split("|", 1)[1] if "|" in raw else ""


def _prune_seen(seen: dict[str, str] | None, memory_days) -> dict[str, str]:
    """丢掉超出保留期的指纹（保留期 0 或负数 = 整份丢掉，即关掉跨窗口去重）。"""
    if not seen or not memory_days or float(memory_days) <= 0:
        return {}
    cutoff = datetime.now() - timedelta(days=float(memory_days))
    kept: dict[str, str] = {}
    for key, when in (seen or {}).items():
        try:
            t = datetime.fromisoformat(_seen_time(when))
        except ValueError:
            continue
        if t >= cutoff:
            kept[key] = when
    return kept


def _dedupe_by_content(
    items: list[Item],
    seen: dict[str, str] | None = None,
    memory_days=45,
    on_drop=None,
    skip: set[str] | None = None,
    ignore_owner: bool = False,
) -> tuple[list[Item], dict[str, str]]:
    """正文相同的只保留一条；并把「这条正文已经发出去过」记进指纹表。

    同一条回答会同时以「回答了问题」和「收藏了回答」出现，正文完全一样，
    只有动作不同。保留**较早**的那条：单条内容的生命周期更长，
    RSS 阅读器不会因为动作换了就把它当成新条目重复提醒。

    但**光比窗口内的条目不够**：一对双胞胎里较早的那条（通常就是已经发出去、
    阅读器里已经有了的那条）会先被 `history` 裁掉，后一条随即成了孤家寡人 ——
    它的 guid 带着自己的动作和自己的时间（见 `_item_id`），和已发过的那条不同，
    于是同一篇文章被当成新条目又发了一遍。所以「已经发过哪些正文」得单独记一份，
    存在 state 的 `seen_content` 里，不跟着条目一起裁（见 Store）。

    seen 就是这份指纹表，值是 `首次发布时间|发布它的条目 id`：**必须记下发布者**。
    只按指纹去拦的话，窗口里那些早就发过、而且还在窗口里的条目，下一轮会全被
    当成「别人发过的同一份正文」丢掉 —— feed 每轮只剩新冒出来的那几条，越跑越空。

    返回（保留的条目, 更新后的指纹表）—— 后者由 cli 交回 Store 落盘。

    on_drop(item, reason) 每丢一条调一次，给过滤清单日志用。
    skip：这些 id 不参与本轮去重（同一条内容的新旧版本，留给 `_prune_edits`
    比全文改动大小；它们的指纹也不在这里登记，否则被压下的那版会把 owner 抢走）。
    ignore_owner：只做窗口内去重、不查跨窗口的「谁发过」。版本定下来之后的第二轮
    去重用它 —— 那时指纹表里记的 owner 可能还是被取代的旧版本 id。
    """
    registry = _prune_seen(seen, memory_days)
    now = datetime.now().isoformat(timespec="seconds")
    in_window: set[str] = set()  # 本轮窗口里已经见过的指纹
    published = dict(registry)  # 本轮发出去之后，「已发过」的完整名单
    skip = skip or set()
    kept: list[Item] = []

    for item in sorted(items, key=sort_key):
        if item.id in skip:
            kept.append(item)
            continue
        key = _dedup_key(item)
        if key is None:
            # 没有正文的（关注了问题等）不参与跨条目去重
            kept.append(item)
            continue
        if key in in_window:
            if on_drop is not None:
                on_drop(item, "正文与另一条重复（dedupe_by_content）")
            continue
        first = _seen_time(registry.get(key))
        owner = _seen_owner(registry.get(key))
        # 只有「发布者是别人」才拦：发布者就是自己的，说明这条一直在窗口里、
        # 只是又走了一遍，得留着。老格式没记发布者（owner 为空）拿不准，宁可放行。
        if not ignore_owner and owner and owner != item.id:
            # 双胞胎里已经发过的那条早被裁掉了，只剩这条 —— 别再发一遍
            if on_drop is not None:
                on_drop(
                    item,
                    f"正文早先已发布过（首次 {first[:16]}，跨窗口去重）",
                )
            continue
        # 被跨窗口规则丢弃的旧动作不能占用名额，真正发过的那条可能排在后面。
        in_window.add(key)
        published[key] = f"{first or now}|{item.id}"
        kept.append(item)

    return sorted(kept, key=sort_key, reverse=True), published


def _dedupe_twins(
    items: list[Item],
    seen: dict[str, str] | None = None,
    published: dict[str, str] | None = None,
    on_drop=None,
) -> list[Item]:
    """同一个链接只留一条动态。

    同一条回答会以「回答了问题」和「收藏了回答」两条动态出现。正常情况下正文指纹
    一样（见 `_dedupe_by_content`），但指纹是在摘要阶段算的、算出来就粘在条目上
    （见 `_dedup_key`）：作者要是在两条动态被抓到之间改了正文，一条粘着改之前的
    摘要、另一条粘着改之后的，指纹就再也对不上，同一篇会被发两遍。链接不会变，
    到这一步同一链接的必然是同内容的孪生（同动作的多个版本已经由 `_prune_edits`
    收掉），所以按链接再兜一次底。

    留哪条：优先留**本轮之前就发过**的那条（`seen` 里记的 owner）—— 阅读器里
    已经有它的 guid，换成另一条等于老条目留着、新条目又收一遍；都没发过就留发布
    时间早的（单条内容的生命周期更长）。
    """
    owners = {_seen_owner(v) for v in (seen or {}).values()}
    groups: dict[str, list[Item]] = {}
    kept = [i for i in items if not i.link]
    for item in items:
        if item.link:
            groups.setdefault(item.link, []).append(item)

    for group in groups.values():
        if len(group) < 2:
            kept.extend(group)
            continue
        group.sort(key=lambda i: (i.id not in owners, sort_key(i)))
        kept.append(group[0])
        for other in group[1:]:
            if on_drop is not None:
                on_drop(other, "与同一链接的另一条动态重复（回答了问题 / 收藏了回答）")
            _forget_owner(published, other)
    return sorted(kept, key=sort_key, reverse=True)


def _forget_owner(published: dict[str, str] | None, item: Item) -> None:
    """把没进 feed 的孪生条目从指纹表里摘掉。

    不摘的话下一轮它会以「发布者」的身份留在表里，`_dedupe_twins` 就分不清谁才
    真的发过（两条都成了 owner），又退回按时间挑。
    """
    if not published:
        return
    key = _dedup_key(item)
    if key and _seen_owner(published.get(key)) == item.id:
        published.pop(key, None)


def _first_line(s: str, limit: int = 60) -> str:
    for line in (s or "").splitlines():
        line = line.strip()
        if line:
            return line[:limit]
    return ""
