"""命令行入口：读 config.yaml，逐个源抓取并生成 RSS。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from . import feed as feed_mod
from . import notify
from . import providers
from . import reader
from . import websub
from .archive import Archive, human_size
from .bilibili_history import backup_daily
from .bridge import Bridge, BridgeError, StopRequested, check_bridge
from .config import Config, load_config
from .models import Item
from .providers.base import plain_text
from .store import Store

DEFAULT_CONFIG = "config.yaml"


def _setup_signals(stop: threading.Event) -> None:
    """SIGINT/SIGTERM → 先记个标记，等当前这次 WebBridge 调用收尾再退出。

    不直接在 handler 里抛 KeyboardInterrupt，是因为信号往往正好打在某个调用
    中途（例如手动接管正在进行的定时刷新）。
    那次调用被丢下不管，浏览器那边照样会把标签页开出来，但 daemon 没把它记进
    session —— close_session 之后永远够不着，就成了得手动关的残留页面。
    详见 README「标签页清理」。

    连发两次信号才强制退出（恢复系统默认行为），免得哪次调用真卡住时杀不掉。
    """
    if threading.current_thread() is not threading.main_thread():
        return

    def handler(signum, _frame):
        if stop.is_set():
            signal.signal(signum, signal.SIG_DFL)
            os.kill(os.getpid(), signum)
            return
        stop.set()
        print(
            f"[停止] 收到信号 {signum}：等当前这步 WebBridge 调用做完就收尾"
            "（再发一次信号可立即强制退出）",
            file=sys.stderr,
        )

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, handler)


def _mute_signals() -> None:
    """收尾期间忽略 SIGINT/SIGTERM：清理就几秒，不能被第二个信号打断（标签页会漏）。"""
    if threading.current_thread() is not threading.main_thread():
        return
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, signal.SIG_IGN)


def _tab_label(tab: dict) -> str:
    """标签页在日志里怎么显示：优先 URL，没有就退到标题。"""
    return str(tab.get("url") or tab.get("title") or "?")


def _feed_url(cfg: Config, feed_cfg) -> str:
    """feed 的订阅地址 —— 阅读器订阅用它，WebSub 通知 hub 时也用同一个。"""
    if cfg.base_url:
        return f"{cfg.base_url}/{feed_cfg.filename}"
    return feed_cfg.filename


def _needs_browser(feed_cfg, types: dict) -> bool:
    """这个源要不要浏览器；未知类型按默认（要）处理。"""
    return getattr(types.get(feed_cfg.type), "needs_browser", True)


def _group_key(feed_cfg, types: dict) -> str:
    """并发调度的分组键。

    依赖浏览器的源按**站点**分组：同一个站点上的多个源共用一个标签页、组内
    串行（知乎的四个动态源就是一页，见 providers/zhihu.py 的 setup）。不同站点
    之间才并发 —— evaluate/navigate 作用于 session 的当前标签页，同站两个源
    同时跑会互相把页面切走。读本地/直连的源各自一组，互不影响。
    """
    if _needs_browser(feed_cfg, types):
        shared = getattr(types.get(feed_cfg.type), "browser_group", "")
        host = urlsplit(feed_cfg.site_url or "").netloc.lower()
        return shared or host or feed_cfg.id
    return f"feed:{feed_cfg.id}"


def _group_session(base: str, key: str, concurrency: int) -> str:
    """某个站点组用哪个 WebBridge session。

    concurrency=1 时沿用原来的 session 名，行为和以前完全一样；并发时按站点
    分开，免得两个站点的 navigate 抢同一个「当前标签页」。
    """
    if concurrency <= 1:
        return base
    return f"{base}-{re.sub(r'[^A-Za-z0-9._-]+', '-', key)}"


def _feed_groups(feeds, types: dict) -> dict[str, list]:
    """按 _group_key 分组，保持配置里的先后顺序。"""
    groups: dict[str, list] = {}
    for feed_cfg in feeds:
        groups.setdefault(_group_key(feed_cfg, types), []).append(feed_cfg)
    return groups


def _short(path: object) -> str:
    """日志里的路径：能算成相对当前目录就用相对的，否则原样返回。"""
    p = Path(path)
    try:
        rel = os.path.relpath(p)
    except ValueError:
        return str(p)
    return str(p) if rel.startswith("..") else rel


def _archive_for(feed_cfg, cfg: Config) -> Archive | None:
    """这个源要不要归档；返回对应的 Archive（关了则 None）。

    feed 自己的 `archive` 覆盖全局 `output.archive`。归档目录里每个源一份
    `archive/<feed-id>.jsonl`，滚出 history 窗口的条目按条追加进去。
    """
    enabled = cfg.archive if feed_cfg.archive is None else feed_cfg.archive
    if not enabled:
        return None
    return Archive(cfg.archive_dir, feed_cfg.id, cfg.archive_rotate_bytes)


def _notify_hub(feed_cfg, cfg: Config) -> bool:
    """ping 一次 hub，告诉它这个 feed 更新了。返回是否通知成功。

    没配 hub 就什么都不做（返回 True，不算失败）。通知失败也**不影响**抓取结果，
    只是打条日志 —— hub 挂了不该让整个定时任务算失败。
    """
    hub = feed_cfg.hub_url or cfg.hub_url
    if not hub:
        return True

    url = _feed_url(cfg, feed_cfg)
    if "://" not in url:
        print(
            f"[{feed_cfg.id}] WebSub 未通知：feed 地址不是完整 URL，"
            "请在 config.yaml 的 output.base_url 里填订阅地址",
            file=sys.stderr,
        )
        return False

    try:
        code = websub.ping(hub, url)
    except websub.WebSubError as e:
        print(f"[{feed_cfg.id}] WebSub 通知失败：{e}", file=sys.stderr)
        return False

    print(f"[{feed_cfg.id}] 已通知 hub（HTTP {code}）")
    return True


def _write_dropped_log(
    log_path: Path,
    feed_cfg,
    total: int,
    visible: int,
    records: list[tuple],
) -> None:
    """把本轮被过滤掉的条目写成一份清单，**覆盖**上一轮的（不追加）。

    每次运行都写，哪怕一条没丢 —— 否则上一轮的内容会一直留在文件里冒充本轮结果。
    条目是按「原因 | 时间 | 标题 | 链接」一行一条，方便 grep 和 diff。
    """
    lines = [
        f"# 过滤清单：每次运行覆盖写（生成于 {datetime.now():%Y-%m-%d %H:%M:%S}）",
        f"# feed = {feed_cfg.id} ({feed_cfg.type})  "
        f"本轮 {total} 条 → 可见 {visible} 条，过滤掉 {len(records)} 条",
        "# 原因 | 时间 | 标题 | 链接",
    ]
    for item, reason in records:
        when = item.published.strftime("%Y-%m-%d %H:%M") if item.published else "-"
        title = " ".join((item.title or "").split()) or "(无标题)"
        lines.append(f"{reason} | {when} | {title} | {item.link or '-'}")

    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _make_provider(feed_cfg, cfg: Config):
    return providers.create(
        feed_cfg.type,
        {"group_title": cfg.group_title, **feed_cfg.options},
        {
            # 全局关键词 + 该源自己的关键词（feed 级的只影响这个源）
            "exclude_keywords": cfg.exclude_keywords + feed_cfg.exclude_keywords,
            # 跨源去重要读另一个 feed 的 XML（见 ithome 的 dedupe_feed）
            "output_dir": str(cfg.output_dir),
            # 同一个 provider 的不同源不能共用增量缓存。
            "state_path": str(cfg.state_dir / f"{feed_cfg.id}.json"),
        },
    )


def _load_state(feed_cfg, cfg: Config):
    store = Store(cfg.state_dir / f"{feed_cfg.id}.json",
                  history=feed_cfg.history or cfg.history)
    return store, store.load()


def _run_feed(feed_cfg, cfg: Config, bridge: Bridge | None, force: bool = False,
              *, provider=None, peers=(), state=None) -> dict:
    provider = provider or _make_provider(feed_cfg, cfg)
    store, before = state or _load_state(feed_cfg, cfg)
    provider.previous_items = [] if force else before
    provider.setup(bridge)
    if peers:
        provider.prefetch(bridge, peers)

    # --force：假装本地什么都没有，翻满 max_pages 重抓一遍。
    # 但仍然合并进原有 state（不是清空），所以知乎全文这类补全过的内容不会丢。
    # before 是本轮之前 state 里有的条目（带着上一轮后处理的结果，比如知乎全文），
    # 用来算两件事：增量抓取的已知 id、以及本轮有哪些条目离开了 state（要归档）。
    before_ids = {i.id for i in before}
    known = set() if force else before_ids

    items = provider.fetch(bridge, known)
    # --force 只绕过抓取时的增量检查。后处理仍需区分已发布的通知和新通知。
    provider.previous_items = before
    merged, added = store.merge_items(before, items, trim_history=provider.trim_history)

    # 跨窗口的去重指纹：窗口内的对比靠条目本身，窗口外的靠这份表
    # （条目会被 history 裁掉，表不会 —— 见 providers/zhihu.py 的 _dedupe_by_content）
    provider.seen_content = store.seen_content()
    # provider 自己的旧条目清理（公众号按时间窗口，见 wechat_mp.prune_superseded）。
    # 知乎的编辑换代不在这里：要先补全文、比改动大小，见 postprocess 里的 _prune_edits。
    merged = provider.prune_superseded(merged)
    # 过滤/去重/补全放在合并之后：改规则时存量条目也会被重新筛一遍。
    visible = provider.postprocess(merged, bridge)
    # 被 postprocess 判定不该留在 state 里的（知乎被新版本取代的旧版本）：
    # 它们不进 RSS，也不该跟着 store.save 落盘，否则下一轮又会当存量条目处理。
    if provider.pruned_ids:
        merged = [i for i in merged if i.id not in provider.pruned_ids]
    # provider 填了新表才覆盖（None = 这个 provider 不玩跨窗口去重）
    fingerprints_changed = (provider.published_content is not None
                            and provider.published_content != store.seen_content())
    if fingerprints_changed:
        store.set_seen_content(provider.published_content)
    # 「过滤掉」只算真被规则丢掉的：被收进图片合集的条数不单条出现，但不是丢了信息
    grouped = provider.grouped_items
    # 扣住不发的（全文还没补上，见 zhihu 的 _enrich_fulltext）：不是被规则丢掉的，
    # 只是这轮先不出现在 RSS 里，所以要跟「过滤掉」分开算。
    held = len(provider.held_ids)
    # 「改了没几个字、不值得重发」而留在 state 里、这轮不进 RSS 的（知乎）。
    # 它们不是被规则丢掉的，所以要从「过滤掉」里减出去。
    suppressed = provider.suppressed_edits
    dropped = len(merged) - len(visible) - grouped - held - suppressed

    # 通知里要报的数字：筛选/合集之后**真正进了 RSS 的新条目数**。
    # 不能拿 added（那是抓到的原始条数）：被关键词过滤掉的不算，被并进合集的
    # 单条也不单算（合集自己是一条新条目，会正常算进来）。
    before_guids = {i.rss_guid for i in before}
    new_visible = sum(1 for item in visible if item.rss_guid not in before_guids)
    # 上一轮被扣住、这一轮进了 feed 的条目（见 zhihu 的 _publishable /
    # _enrich_fulltext）：全文补上了，或者确定补不到、不再扣。对阅读器来说同样是新
    # 内容。它们的 id 早就在 state 里了，光看 before_ids 认不出来，所以靠条目上那个
    # held 标记 —— 在这里摘掉，跟着下面 store.save(merged) 一起落盘。
    released = sum(1 for item in visible if item.extra.pop("held", False))
    new_visible += released

    # 过滤清单：丢了哪些、为什么丢，写一份到 logs/<id>.dropped.log（覆盖写）。
    # 这份文件只为人看，跟 RSS/state 无关，失败也不该让整轮算失败。
    dropped_log_path = ""
    if cfg.dropped_log:
        dropped_log_path = str(cfg.log_dir / f"{feed_cfg.id}.dropped.log")
        try:
            _write_dropped_log(
                Path(dropped_log_path), feed_cfg, len(merged), len(visible),
                provider.dropped_items,
            )
        except OSError as e:
            dropped_log_path = ""
            print(f"[{feed_cfg.id}] 过滤清单写入失败：{e}", file=sys.stderr)

    # postprocess 会就地补全条目（比如知乎全文），要把结果落盘，
    # 否则下次运行还得重抓一遍。注意存的是 merged（全量），不是 visible。
    if merged != before or fingerprints_changed or not store.path.exists():
        store.save(merged)

    # 持续归档：把「本轮离开了 state 的条目」追加进 archive/<id>.jsonl。
    # 离开 state = 被 history 挤出窗口（最常见）、或者被新版本取代的旧版本
    # （见 zhihu 的 `_prune_edits`）；它们还在上一轮的 before 里，带着当时后处理
    # 好的内容（比如知乎全文）。
    # 另外补一类极端的：本次抓到、但一进来就被挤出窗口的（history 小 + 一次抓一大批）。
    # 内容已经包含在别的条目里的（bilibili 的合集成员）由 provider 报出来跳过 ——
    # 那不是丢，是换了地方，见 Provider.absorbed_ids。
    # RSS 条数不受影响，只是这些内容不再随着下一轮运行消失。
    archived = 0
    archive_path = ""
    arch = _archive_for(feed_cfg, cfg)
    if arch is not None:
        saved_ids = {i.id for i in merged}
        absorbed = provider.absorbed_ids(merged)
        gone = [
            i for i in before
            if i.id not in saved_ids and i.id not in absorbed
        ]
        gone += [
            i for i in items
            if i.id not in saved_ids
            and i.id not in before_ids
            and i.id not in absorbed
        ]
        if gone:
            try:
                arch.append(gone)
                archived = len(gone)
                archive_path = str(arch.live)
            except OSError as e:
                # 归档失败不该让整轮算失败 —— RSS 已经生成了，只是这份历史没留下来
                print(f"[{feed_cfg.id}] 归档失败：{e}", file=sys.stderr)

    output_path = cfg.output_dir / feed_cfg.filename
    # feed 的订阅地址：既是 RSS 里的 <atom:link rel="self">，也是 WebSub 通知 hub 的 topic
    feed_url = _feed_url(cfg, feed_cfg)
    rss = feed_mod.build_rss(
        title=feed_cfg.title,
        link=feed_cfg.site_url or provider.page_url(),
        description=feed_cfg.description,
        items=visible,
        self_url=feed_url,
        hub_url=feed_cfg.hub_url or cfg.hub_url,
        image_url=provider.feed_image(bridge),
    )
    changed = feed_mod.write_if_changed(output_path, rss)
    provider.after_save(items, bridge)
    return {
        "path": str(output_path),
        "changed": changed,
        "digest": (hashlib.sha256(rss.encode("utf-8")).hexdigest()
                   if changed and (cfg.refresh_nnw or os.environ.get("LOCAL_RSS_CHANGE_FILE")) else None),
        "total": len(visible),
        "added": added,
        "new_visible": new_visible,
        "dropped": dropped,
        "grouped": grouped,
        "held": held,
        "suppressed": suppressed,
        "released": released,
        "derived": provider.derived_items,
        "dropped_log": dropped_log_path,
        "archived": archived,
        "archive_path": archive_path,
    }


def _archive_haystack(item: Item) -> str:
    return f"{plain_text(item)}\n{item.link or ''}\n{item.author or ''}".lower()


def _archive_line(item: Item) -> str:
    when = f"{item.published:%Y-%m-%d %H:%M}" if item.published else "-"
    title = " ".join((item.title or "").split()) or "(无标题)"
    return f"{when} | {title} | {item.link or '-'}"


def cmd_archive_stats(cfg: Config) -> int:
    """每个源一行：归档了几个文件、多大、多少条、时间范围。"""
    if cfg.archive:
        rotate = (
            f"单个文件满 {cfg.archive_rotate_mb} MB 压缩"
            if cfg.archive_rotate_mb else "不压缩轮转"
        )
    else:
        rotate = "全局已关闭"
    print(f"== 归档（{_short(cfg.archive_dir)}，{rotate}）==")
    for feed_cfg in cfg.feeds:
        arch = _archive_for(feed_cfg, cfg)
        if arch is None:
            print(f"  {feed_cfg.id:<24} 已关闭（archive: false）")
            continue
        s = arch.stats()
        if not s["files"]:
            print(f"  {feed_cfg.id:<24} 还没有归档"
                  "（条目滚出 history 窗口时才会进来）")
            continue
        span = "-"
        if s["first"] and s["last"]:
            span = f"{s['first']:%Y-%m-%d} ~ {s['last']:%Y-%m-%d}"
        print(f"  {feed_cfg.id:<24} {s['files']} 个文件  "
              f"{human_size(s['bytes']):>9}  {s['items']} 条  {span}")
    return 0


def cmd_archive_dump(
    cfg: Config, feed_id: str, limit: int = 0, grep: str = "", as_json: bool = False
) -> int:
    """打印某个源的历史条目（默认取**最新**的，`--limit` 限条数，`--grep` 过滤）。"""
    feed_cfg = next((f for f in cfg.feeds if f.id == feed_id), None)
    if feed_cfg is None:
        print(f"配置里没有这个源: {feed_id}", file=sys.stderr)
        return 2
    arch = _archive_for(feed_cfg, cfg)
    if arch is None:
        print(f"[{feed_id}] 这个源的归档已关闭（config 里 archive: false）",
              file=sys.stderr)
        return 2

    keyword = grep.strip().lower()
    records = (
        rec for rec in arch.iter_records()
        if not keyword
        or keyword in _archive_haystack(Item.from_dict(rec["item"]))
    )
    if limit > 0:
        # 要「最新的 N 条」，所以得读完才知道尾巴 —— deque 只留 N 条，内存是常数
        records = iter(deque(records, maxlen=limit))
    for rec in records:
        if as_json:
            print(json.dumps(rec, ensure_ascii=False))
        else:
            print(_archive_line(Item.from_dict(rec["item"])))
    return 0


def main(argv: list[str] | None = None) -> int:
    refresh_start = time.monotonic()
    parser = argparse.ArgumentParser(
        prog="rss.py",
        description="用 Kimi WebBridge 抓取动态并生成 RSS",
    )
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="配置文件路径")
    parser.add_argument("feeds", nargs="*", help="只处理这些源 id（默认全部）")
    parser.add_argument("--list", action="store_true", help="列出配置里的源")
    parser.add_argument("--list-types", action="store_true", help="列出已支持的源类型")
    parser.add_argument(
        "--keep-tabs",
        action="store_true",
        help="运行结束后保留浏览器标签页（默认会关掉本次打开的）",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="只清理本 session 遗留的浏览器标签页，不抓取",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="强制刷新：忽略本地缓存翻满 max_pages 重抓重渲（不清空 state）",
    )
    parser.add_argument(
        "--ping",
        action="store_true",
        help="只 ping hub 通知这些源有更新，不抓取（不占用浏览器，用来验证 WebSub 链路）",
    )
    parser.add_argument(
        "--archive-stats",
        action="store_true",
        help="看每个源的持续归档：文件数 / 体积 / 条数 / 时间范围（不抓取）",
    )
    parser.add_argument(
        "--archive-dump",
        metavar="FEED",
        help="把某个源的全部历史条目打印出来（不抓取）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="--archive-dump 最多打印多少条（默认 0 = 全部；给 N 时取最新的 N 条）",
    )
    parser.add_argument(
        "--grep",
        default="",
        help="--archive-dump 只打印标题/正文/链接/作者命中这个关键词的条目",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="--archive-dump 输出 JSONL（原始归档记录），不输出可读文本",
    )
    args = parser.parse_args(argv)

    # 停止信号先只置位，等当前这次 WebBridge 调用收尾再中断（见 _setup_signals）。
    stop = threading.Event()
    _setup_signals(stop)

    if args.list_types:
        for name, cls in sorted(providers.available_types().items()):
            print(f"{name:12} {cls.description}")
        return 0

    try:
        cfg = load_config(args.config)
    except (FileNotFoundError, ValueError) as e:
        print(f"配置错误: {e}", file=sys.stderr)
        return 2

    if args.list:
        for f in cfg.feeds:
            mark = " " if f.enabled else "x"
            print(f"[{mark}] {f.id:24} type={f.type:10} {f.title}")
        return 0

    # 归档查询：只读本地文件，不需要 WebBridge，所以放在建 bridge 之前
    if args.archive_stats:
        return cmd_archive_stats(cfg)
    if args.archive_dump:
        return cmd_archive_dump(
            cfg, args.archive_dump, limit=args.limit, grep=args.grep, as_json=args.json
        )

    if args.clean:
        # 并发时按站点分了 session（见 _group_session），残留的标签页也分散在
        # 这些 session 里；逐个清，别只清主 session 就以为干净了。
        types = providers.available_types()
        sessions = [cfg.session]
        if cfg.concurrency > 1:
            groups = _feed_groups([f for f in cfg.feeds if f.enabled], types)
            sessions += [
                _group_session(cfg.session, name, cfg.concurrency)
                for key, group in groups.items()
                if _needs_browser(group[0], types)
                # 兼容升级前分别以动态页、通知页域名命名的 session。
                for name in [key] + [urlsplit(f.site_url).netloc.lower() for f in group]
                if name
            ]
        closed = 0
        left: list[dict] = []
        for i, session in enumerate(dict.fromkeys(sessions)):
            bridge = Bridge(
                url=cfg.bridge_url, session=session, browser=cfg.browser,
                stop=stop.is_set,
            )
            if i == 0:
                try:
                    check_bridge(bridge)
                except BridgeError as e:
                    print(str(e), file=sys.stderr)
                    return 3
                except StopRequested:
                    print("[停止] 清理刚开始就被中断信号打断，本次什么也没关。",
                          file=sys.stderr)
                    return 130
            c, remaining = bridge.close_session()
            closed += c
            left.extend(remaining)
        print(f"[清理] 关闭了 {closed} 个标签页")
        # 关不掉的（没记进 session 的孤儿标签页）得让用户知道，别以为清干净了
        for tab in left:
            print(f"[清理] 没关掉，需要手动关：{_tab_label(tab)}", file=sys.stderr)
        return 0

    try:
        feeds = cfg.enabled_feeds(args.feeds)
    except ValueError as e:
        print(f"参数错误: {e}", file=sys.stderr)
        return 2

    if not feeds:
        print("没有需要处理的源。", file=sys.stderr)
        return 1

    # --ping：只通知 hub，不抓取。不需要 WebBridge，所以放在创建 bridge 之前。
    if args.ping:
        if not any(f.hub_url or cfg.hub_url for f in feeds):
            print(
                "没有配置 hub（config.yaml 的 output.hub_url），无从通知。",
                file=sys.stderr,
            )
            return 2
        failed = 0
        for feed_cfg in feeds:
            output_path = cfg.output_dir / feed_cfg.filename
            if not output_path.exists():
                # feed 文件都没有，hub 抓过去只会 404，别白白发通知
                print(f"[{feed_cfg.id}] 跳过：{output_path} 还不存在", file=sys.stderr)
                continue
            if not _notify_hub(feed_cfg, cfg):
                failed += 1
        return 1 if failed else 0

    # 只有依赖浏览器的源才建 Bridge。读本地文件的源（type 的 needs_browser=False）
    # 不该因为 WebBridge 没开就整个跑不了 —— 比如只想刷新公众号推送的时候。
    types = providers.available_types()
    groups = _feed_groups(feeds, types)
    concurrency = max(1, min(cfg.concurrency, len(groups)))

    # 同站共用一个 Bridge/session，允许同页预取，导航和后处理仍然串行。
    browser_groups = {key: group for key, group in groups.items() if _needs_browser(group[0], types)}
    bridges: dict[str, Bridge] = {}

    def prepare_bridges() -> None:
        probe = Bridge(
            url=cfg.bridge_url, session=cfg.session, browser=cfg.browser,
            stop=stop.is_set,
        )
        check_bridge(probe)
        for key in browser_groups:
            bridges[key] = Bridge(
                url=cfg.bridge_url,
                session=_group_session(cfg.session, key, concurrency),
                browser=cfg.browser, stop=stop.is_set,
            )

    close_tabs = cfg.close_session and not args.keep_tabs
    failed = 0
    interrupted = False
    #: 本轮有新内容的源，抓完汇总成一条 macOS 通知（见文件末尾）
    news: list[str] = []
    changed = False
    published: dict[str, str] = {}
    closed = 0
    left: list[dict] = []

    def close_group(key: str) -> None:
        nonlocal closed
        bridge = bridges.pop(key)
        count, remaining = bridge.close_session()
        closed += count
        left.extend(remaining)

    def run_group(key: str, group: list) -> list[tuple]:
        """按组串行抓；返回 [(feed, result, error)]，不抛给线程池。"""
        out: list[tuple] = []
        pending = []
        for feed_cfg in group:
            try:
                provider = _make_provider(feed_cfg, cfg)
                # 同站预取前就要知道哪些源已有历史，整轮复用同一份快照。
                state = _load_state(feed_cfg, cfg)
                provider.previous_items = [] if args.force else state[1]
                pending.append((feed_cfg, provider, state))
            except Exception as e:
                out.append((feed_cfg, None, e))
        for index, (feed_cfg, provider, state) in enumerate(pending):
            # 停止信号在两次调用之间生效：要么整源跳过，要么由 bridge 在源内部抛出
            if stop.is_set():
                out.append((feed_cfg, None, StopRequested()))
                break
            try:
                started = time.monotonic()
                peers = []
                if index == 0:
                    peers = [p for _, p, _ in pending[1:] if type(p) is type(provider)]
                r = _run_feed(feed_cfg, cfg, bridges.get(key), force=args.force,
                              provider=provider, peers=peers, state=state)
            except StopRequested as e:
                out.append((feed_cfg, None, e))
                break
            except Exception as e:
                out.append((feed_cfg, None, e))
            else:
                r["elapsed"] = time.monotonic() - started
                out.append((feed_cfg, r, None))
        # 复用 B 站组的登录态。历史备份独立于 RSS 的过滤、推送和归档窗口。
        if (not stop.is_set() and os.environ.get("LOCAL_RSS_SCHEDULED") == "1"
                and any(f.type == "bilibili" and f.options.get("backup_history") for f in group)):
            try:
                backup_daily(bridges[key], cfg.archive_dir, cfg.group_title)
            except StopRequested as e:
                out.append((group[0], None, e))
            except Exception as e:
                print(f"[bilibili-history] 备份失败，下轮重试：{e}", file=sys.stderr)
        return out

    executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="feed")
    try:
        # 本地和直连源在 daemon/浏览器就绪前就能开工。串行模式保留配置顺序。
        futures = {}
        pending_groups = groups
        if browser_groups:
            if concurrency > 1:
                pending_groups = browser_groups
                for key, group in groups.items():
                    if key not in browser_groups:
                        futures[executor.submit(run_group, key, group)] = key
            try:
                prepare_bridges()
            except BridgeError as e:
                print(str(e), file=sys.stderr)
                if not futures:
                    return 3
                # 已启动的源仍要正常汇总和推送。
                failed += sum(len(group) for group in browser_groups.values())
                pending_groups = {}

        for key, group in pending_groups.items():
            futures[executor.submit(run_group, key, group)] = key
        for fut in as_completed(futures):
            # 并发组有独立 session，抓完即关，不等其他站点、全文或 hub。
            key = futures[fut]
            if close_tabs and concurrency > 1 and key in bridges:
                close_group(key)
            try:
                results = fut.result()
            except StopRequested:
                interrupted = True
                continue
            except Exception as e:
                # run_group 里已经兜过单个源的异常，走到这里基本是代码问题；
                # 记成整组失败，别让线程池的异常把整轮中断掉。
                group = groups[futures[fut]]
                failed += len(group)
                print(f"[{group[0].id}] 组内抓取失败: {e}", file=sys.stderr)
                continue

            for feed_cfg, r, err in results:
                if isinstance(err, StopRequested):
                    interrupted = True
                    continue
                if err is not None:
                    failed += 1
                    print(f"[{feed_cfg.id}] 失败: {err}", file=sys.stderr)
                    continue

                extras = [f"共 {r['total']} 条"]
                if r["added"] != r["new_visible"]:
                    extras.append(f"抓到 {r['added']} 条新记录")
                if r["dropped"]:
                    extras.append(f"过滤 {r['dropped']} 条")
                if r["grouped"]:
                    extras.append(f"并入合集 {r['grouped']} 条")
                if r["held"]:
                    extras.append(f"另有 {r['held']} 条等全文，本轮不发")
                if r["suppressed"]:
                    extras.append(f"{r['suppressed']} 条只改了少量文字，不重发")
                if r["released"]:
                    extras.append(f"放出上轮扣住的 {r['released']} 条")
                extras.append(f"耗时 {r['elapsed']:.2f}s")
                print(f"[{feed_cfg.id}] 新增 {r['new_visible']} 条"
                      f"（{'，'.join(extras)}）-> {_short(r['path'])}")
                if r["archived"]:
                    print(f"    [归档] {r['archived']} 条 -> {_short(r['archive_path'])}")
                # 编辑、合集、补全也可能改变订阅。仅 state 变化时不唤醒下游。
                if r["changed"]:
                    changed = True
                    if _notify_hub(feed_cfg, cfg) and r.get("digest") and (feed_cfg.hub_url or cfg.hub_url):
                        published[_feed_url(cfg, feed_cfg)] = r["digest"]
                    # 桌面提醒仍只报真正新增的可见内容。
                    if r["new_visible"] and (r["added"] or r["derived"] or r["released"]):
                        name = feed_cfg.title or feed_cfg.id
                        news.append(f"{name} +{r['new_visible']}")
    except (KeyboardInterrupt, StopRequested):
        # 被 pm2 stop / Ctrl-C / kill 打断（关机、手动重跑等）：不打 traceback
        # 污染日志，但仍然走下面的清理。KeyboardInterrupt 还留着兜底 —— 信号 handler
        # 之外（比如非主线程）抛出来的中断也得收干净。
        interrupted = True
    finally:
        # 中断可能来自任意一个 worker（StopRequested 作为 future 的异常返回），
        # 也可能直接打断主线程；统一在这里报一次，别漏掉。
        if interrupted:
            print("[中断] 收到停止信号，正在清理本次打开的标签页...", file=sys.stderr)
            # 先让还没开工的任务别开工，再等已经在跑的任务收尾（它们会在下一次
            # 调用前看到停止标志）。不等它们就跑清理的话，收完尾的源可能又打开
            # 新标签页。
            stop.set()
        executor.shutdown(wait=True, cancel_futures=interrupted)

        # 收尾：只关掉本次运行各 session 打开的标签页，用户自己的页面不受影响；
        # daemon 不在线时静默跳过。清理期间忽略信号 —— 第二个信号（pm2 等不及时的
        # SIGKILL 之前那一发）不该把清理打断，否则标签页就漏在浏览器里了。
        if close_tabs and bridges:
            _mute_signals()
            try:
                for key in list(bridges):
                    close_group(key)
            finally:
                # 收完把 handler 装回去：此时 stop 已置位，再收到信号就是强制退出 ——
                # 别让后面发通知（osascript，最长 15s）这段没人杀得动。
                _setup_signals(stop)
        if closed:
            print(f"[清理] 关闭本次打开的 {closed} 个标签页")
        for tab in left:
            print(f"[清理] 没关掉，需要手动关：{_tab_label(tab)}", file=sys.stderr)

    if interrupted:
        return 130
    # 仅当外部调用方明确指定路径时导出本轮更新标记。
    marker = os.environ.get("LOCAL_RSS_CHANGE_FILE")
    if changed and marker:
        try:
            Path(marker).write_text(json.dumps(published), encoding="utf-8")
        except OSError as e:
            print(f"[刷新] 无法写入更新标记：{e}", file=sys.stderr)
    if changed and cfg.refresh_nnw:
        reader.schedule_refresh(published, cfg.state_dir / "hub.json", cfg.log_dir / "nnw.log")
    # 有新内容就发一条 macOS 通知（桌面上一眼看到，不用翻日志）。
    # 汇总成一条：五个源各发一条会刷屏。中断的那次不发 —— 结果不完整。
    if cfg.notify and news:
        subtitle = f"{len(news)} 个源有新内容"
        body = " · ".join(news)
        if notify.send("local_rss", body, subtitle, cfg.notify_app):
            print("[通知] 已发送 macOS 通知")
    # 日志末尾留一行本轮汇总。报的是和通知同一份内容 —— 筛选/合集/全文之后
    # 真正进了 RSS 的新条目；通知关着、没发出去、或者根本没新内容时也能翻日志确认。
    if news:
        line = f"[本轮] {len(news)} 个源有新内容：{' · '.join(news)}"
    else:
        line = "[本轮] 没有新条目进 RSS"
    if failed:
        line += f"；{failed} 个源失败"
    print(f"{line}（抓取总耗时 {time.monotonic() - refresh_start:.2f}s）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
