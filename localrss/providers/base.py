"""Provider 基类。

新增一个网站 = 在 providers/ 下新建一个模块，实现一个 Provider 子类并用
@register 装饰；`config.yaml` 里把该源的 type 写成对应的 type 即可。
"""

from __future__ import annotations

import html
import re
import sys
import time
from threading import Event

from ..bridge import Bridge, BridgeError, StopRequested, same_page
from ..models import Item


def _pause(seconds: float, stop: Event | None) -> None:
    if stop is None:
        if seconds > 0:
            time.sleep(seconds)
    elif stop.wait(seconds):
        raise StopRequested()


def retry_call(fn, attempts: int = 3, delay_s: float = 15.0, label: str = "",
               *, stop_event: Event | None = None):
    """重试 fn()，最后一次仍失败就把异常抛出去。

    用于平台偶发的风控响应（知乎会返回「请求参数异常，请升级客户端后重试。」），
    这种通常等十几秒就自己好了，不值得白等下一个 30 分钟的周期。
    """
    if attempts < 1:
        raise ValueError("attempts 至少为 1")
    for i in range(1, attempts + 1):
        if stop_event is not None and stop_event.is_set():
            raise StopRequested()
        try:
            return fn()
        except StopRequested:
            # 收工信号不是「这次调用失败」，别拿它当风控重试 —— 否则光 sleep
            # 就能把退出拖长几十秒（并发时每个撞上信号的源都这样）。
            raise
        except Exception as e:
            if i >= attempts:
                raise
            print(f"    [重试] {label} 第 {i}/{attempts - 1} 次失败：{e}"
                  f"，{delay_s:.0f}s 后重来", file=sys.stderr)
            _pause(delay_s, stop_event)


class Provider:
    #: 配置里 `type:` 的取值
    type: str = ""
    #: 该 provider 的说明，用于 `rss.py --list-types`
    description: str = ""
    #: 是否依赖 WebBridge/浏览器。读本地文件的源设成 False，
    #: 这样单独跑它时不用把浏览器拉起来，cli 也不会去 check_bridge。
    needs_browser: bool = True
    # 同一组的源共用浏览器会话。只读列表可以在同站静态页上请求，省去整页渲染。
    browser_group = ""
    lightweight_url = ""
    _lightweight = False

    def __init__(self, options: dict | None = None, common: dict | None = None):
        self.options = dict(options or {})
        self.stop_event: Event | None = None
        # 与具体站点无关的公共配置（目前只有全局关键词过滤）
        self.common = dict(common or {})
        # 只读快照。--force 在预取和抓取期间置空，后处理时恢复。
        self.previous_items: list[Item] = []
        #: postprocess 自己新造出来的条目数（比如图片合集）。
        #: fetch 抓到的新增走返回值，这个用来认「没抓到新动态、但 RSS 里多了内容」的情况。
        self.derived_items = 0
        #: 被 postprocess 收进合集的条目数（不是被过滤掉，只是不单条出现）。
        #: cli 用它把「过滤掉 N 条」和「合并进合集」分开报，免得看起来像丢了信息。
        self.grouped_items = 0
        #: 被 postprocess 真丢掉的条目：(条目, 原因)。
        #: cli 拿它写「过滤清单」日志（见 config.yaml 的 output.dropped_log），
        #: 用来回头核对规则是不是误伤 —— 光看「过滤掉 N 条」看不出丢的是哪些。
        self.dropped_items: list[tuple[Item, str]] = []
        #: 跨窗口的正文指纹表 {指纹: "首次发布时间|发布它的条目 id"}，postprocess
        #: 之前由 cli 从 state 里读出来塞进来。这份表不跟着 history 一起裁，所以
        #: 「这条正文已经发出去过」不会随着条目滚出窗口就忘掉；值里带上发布者，
        #: 才分得清「同一条又走了一遍」和「孪生那条发过了」（见 _dedupe_by_content）。
        self.seen_content: dict[str, str] = {}
        #: 本轮过后「已经发出去过」的指纹表，由用它的 provider 填写；
        #: None = 这个 provider 不用跨窗口去重，cli 就不会覆盖 state 里那份。
        self.published_content: dict[str, str] | None = None
        #: postprocess 判定「不该再留在 state 里」的条目 id（目前是知乎被新版本
        #: 取代的旧版本）。cli 用它把条目从本轮要落盘的 merged 里剔掉 —— 站点上
        #: 已经没有这一版了，留着只会白占 history 的位置。
        self.pruned_ids: set[str] = set()
        #: postprocess 判定「改了没几个字、不值得重发」而留在 state 里、但不进
        #: RSS 的条目数（见 zhihu 的 `_prune_edits`）。cli 拿它把这类条目从
        #: 「过滤掉」的条数里减掉 —— 它们不是被规则筛掉的。
        self.suppressed_edits = 0
        #: 本轮**故意不发**的条目 id：内容还是平台给的那半截、全文又没取到，
        #: 与其发一条阅读器会按 guid 永久收下的残篇，不如扣在 state 里等下一轮。
        #: 它们不算「过滤掉」（cli 单独报）。扣住的只是「下一轮还会再补」的条目，
        #: 补上全文就正常发出去；确定补不到全文的（见 zhihu 的 `_publishable`）
        #: 照摘要发，扣着只会让它永远不进 feed。
        self.held_ids: set[str] = set()

    def retry(self, fn, **options):
        return retry_call(fn, stop_event=self.stop_event, **options)

    def pause(self, seconds: float) -> None:
        """允许手动接管打断重试等待，正在执行的浏览器请求仍由 Bridge 收尾。"""
        _pause(seconds, self.stop_event)

    def opt(self, key: str, default=None):
        value = self.options.get(key)
        return default if value is None else value

    def note_drop(self, item: Item, reason: str) -> None:
        """记下一条被丢掉的条目，以及丢它的原因（写过滤清单日志用）。"""
        self.dropped_items.append((item, reason))

    def drop_unless(self, items: list[Item], keep, reason: str) -> list[Item]:
        """只保留 keep(item) 为真的条目，其余按 reason 记进 dropped_items。"""
        kept: list[Item] = []
        for item in items:
            if keep(item):
                kept.append(item)
            else:
                self.note_drop(item, reason)
        return kept

    def require(self, key: str):
        value = self.options.get(key)
        if value in (None, ""):
            raise ValueError(f"{self.type}: options.{key} 为必填项")
        return value

    # ---------- 需要子类实现 ----------

    def page_url(self) -> str:
        """抓取时浏览器需要停留的页面。

        fetch 必须与该页面同源（或对方允许跨域），并且能带上登录 cookie。
        """
        raise NotImplementedError

    def fetch(self, bridge: Bridge, known_ids: set[str]) -> list[Item]:
        """抓取条目。

        known_ids 是本地已有的 ID 集合，用于增量：某页全部已存在时即可停止翻页。
        """
        raise NotImplementedError

    def prefetch(self, bridge: Bridge, peers: list[Provider]) -> None:
        """组内首个源准备好页面后，可为同类型的源预取只读数据。"""

    # ---------- 可选 ----------

    def validate_options(self) -> None:
        """只验证配置，不访问网络、浏览器或账户。离线检查与正式刷新共用。"""

    def after_save(self, items: list[Item], bridge: Bridge | None) -> None:
        """state 和 RSS 保存成功后调用，含内容未变的轮次。items 是本轮抓取结果。"""

    def setup(self, bridge: Bridge) -> None:
        """切换到正确的标签页；默认实现足够，一般不用改。"""
        if not self._try_lightweight(bridge):
            self._setup_regular(bridge)

    def _try_lightweight(self, bridge: Bridge) -> bool:
        if not self.lightweight_url or not self.opt("lightweight", True):
            return False
        try:
            bridge.ensure_tab(self.lightweight_url, group_title=self.opt("group_title"))
            self._lightweight = same_page(bridge.evaluate("location.href"), self.lightweight_url)
            return self._lightweight
        except BridgeError as e:
            print(f"    [标签页] 轻量页不可用，改用原页面：{e}", file=sys.stderr)
            return False

    def _setup_regular(self, bridge: Bridge) -> None:
        self._lightweight = False
        bridge.ensure_tab(self.page_url(), group_title=self.opt("group_title"))

    def _evaluate_list(self, bridge: Bridge, code: str):
        """静态页被重定向、无法执行脚本或请求受限时，回原入口再试一次。"""
        try:
            result = bridge.evaluate(code)
        except BridgeError:
            if not self._lightweight:
                raise
            result = None
        if self._lightweight and (not result or not result.get("ok")):
            self._setup_regular(bridge)
            return bridge.evaluate(code)
        return result

    def feed_image(self, bridge: Bridge | None) -> str:
        """RSS channel 的 <image>：阅读器里的源图标。返回空字符串 = 不写。

        需要浏览器才能拿到的（比如知乎用户头像）在 fetch 里顺手取好、这里返回；
        别在这里发请求 —— 抓取已经结束，这时候失败会让整轮白跑。
        """
        return ""

    def absorbed_ids(self, items: list[Item]) -> set[str]:
        """这些 id 的内容已经包含在列表里别的条目中了 —— 归档时跳过它们。

        bilibili 的图片合集是典型：合集的成员条目自己也在 state 里（合成后并没有删掉），
        但轮到自己被 history 裁掉时，正文早就拼进那条合集条目、跟着合集一起留着
        （合集按最新成员的时间排序，会晚一步被裁，那时整份合集才进归档）。
        所以成员滚出窗口时不必再单独归档一份 —— 内容没丢，只是换了地方。
        """
        return set()

    def trim_history(self, items: list[Item], limit: int) -> list[Item]:
        """合并后按时间从新到旧保留历史。等待汇总的通知可以单独保留。"""
        return items[:limit]

    def prune_superseded(self, items: list[Item]) -> list[Item]:
        """剔掉不该再留在 state 里的旧条目；默认什么都不做。

        由 cli 在「合并进 state 之后、postprocess 之前」调用，所以丢掉的条目
        不会再进 state，也不会出现在 RSS 里。

        公众号那边用它按时间窗口清理（见 wechat_mp.py）。知乎的编辑换代不在这里
        做 —— 那要先补全文、比改动大小，只能在 postprocess 里（见 zhihu.py 的
        `_prune_edits`）。
        """
        return items

    def postprocess(self, items: list[Item], bridge: Bridge) -> list[Item]:
        """对条目列表做过滤/去重/补全。

        传入的是「历史状态 + 本次新增」合并后的完整列表，
        所以调整规则后，存量条目也会被重新处理一遍。

        这里实现的是所有站点通用的关键词过滤；子类覆盖本方法时
        请先调用 super().postprocess(items, bridge) 再叠加自己的规则。
        """
        return exclude_by_keywords(
            items,
            self.common.get("exclude_keywords"),
            on_drop=self.note_drop,
            text_of=self.keyword_text,
        )

    def keyword_text(self, item: Item) -> str:
        """关键词过滤看的文本；默认标题 + 正文，正文容易误伤的源可以只给标题。"""
        return plain_text(item)


def plain_text(item: Item) -> str:
    """条目的可见文本（标题 + 正文去掉 HTML 标签），用于关键词匹配。"""
    raw = f"{item.title or ''}\n{item.content or ''}"
    return html.unescape(re.sub(r"<[^>]+>", " ", raw))


def exclude_by_keywords(items: list[Item], keywords, on_drop=None,
                        text_of=None) -> list[Item]:
    """丢掉标题或正文命中任一关键词的条目（大小写不敏感的子串匹配）。

    on_drop(item, reason) 每丢一条调一次，reason 里带上命中的那个关键词
    （用配置里原本的大小写），给过滤清单日志用。
    """
    words = [
        (str(k).strip().lower(), str(k).strip())
        for k in (keywords or [])
        if str(k).strip()
    ]
    if not words:
        return items

    text_of = text_of or plain_text
    kept: list[Item] = []
    for item in items:
        text = text_of(item).lower()
        hit = next((orig for low, orig in words if low in text), None)
        if hit is None:
            kept.append(item)
        elif on_drop is not None:
            on_drop(item, f"关键词「{hit}」")
    return kept
