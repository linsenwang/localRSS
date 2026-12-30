"""命令行入口：读 config.yaml，逐个源抓取并生成 RSS。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import datetime
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import feed as feed_mod
from . import notify
from . import providers
from . import reader
from . import schedule
from . import websub
from .archive import Archive, human_size
from .atomic import atomic_write_text
from .bilibili_history import backup_daily
from .bridge import Bridge, BridgeError, StopRequested, check_bridge
from .config import Config, FeedConfig, load_config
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


@contextmanager
def _stop_signals():
    """给清理和抓取临时安装退出处理器，作为库调用 main 时不改变调用方环境。"""
    stop = threading.Event()
    previous = {}
    if threading.current_thread() is threading.main_thread():
        previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        _setup_signals(stop)
        yield stop
    finally:
        for sig, handler in previous.items():
            if handler is not None and signal.getsignal(sig) is not handler:
                signal.signal(sig, handler)


def _tab_label(tab: dict) -> str:
    """仅展示可定位标签页的站点和路径，不把查询参数、用户名或片段写入日志。"""
    label = str(tab.get("title") or "?")
    try:
        url = urlsplit(str(tab.get("url") or ""))
        if url.scheme in ("http", "https") and url.hostname:
            label = f"{url.scheme}://{url.netloc.rsplit('@', 1)[-1]}{url.path}"
    except ValueError:
        pass
    text = "".join(ch if ch.isprintable() else " " for ch in label)
    return " ".join(text.split())[:240] or "?"


def _feed_url(cfg: Config, feed_cfg) -> str:
    """feed 的订阅地址 —— 阅读器订阅用它，WebSub 通知 hub 时也用同一个。"""
    filename = quote(feed_cfg.filename)
    return f"{cfg.base_url}/{filename}" if cfg.base_url else filename


def _needs_browser(feed_cfg, types: dict) -> bool:
    """未知类型会在创建 provider 时单独报错，无需提前启动浏览器。"""
    return (not feed_cfg.mirror_ssh and feed_cfg.type in types
            and getattr(types[feed_cfg.type], "needs_browser", True))


def _group_key(feed_cfg, types: dict) -> str:
    """并发调度的分组键。

    依赖浏览器的源按**站点**分组：同一个站点上的多个源共用一个标签页、组内
    串行（知乎的四个动态源就是一页，见 providers/zhihu.py 的 setup）。不同站点
    之间才并发 —— evaluate/navigate 作用于 session 的当前标签页，同站两个源
    同时跑会互相把页面切走。读本地/直连的源各自一组，互不影响。
    """
    if feed_cfg.mirror_ssh:
        return "mirror:" + feed_cfg.mirror_ssh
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


def _group_plan(groups: dict[str, list]) -> tuple[list[str], dict[str, str]]:
    """先提交被依赖的源，保证即使只有一个工作线程也不会互相等。

    IT之家只在合成合集时读取商品清单。单独刷新 IT之家时照常读取磁盘快照，
    不额外抓取未选中的源。
    """
    by_id = {f.id: key for key, feeds in groups.items() for f in feeds}
    dependencies = {}
    for key, feeds in groups.items():
        for f in feeds:
            if f.type == "ithome" and not f.mirror_ssh:
                target = str(f.options.get("dedupe_feed") or "").strip()
                try:
                    days = float(f.options.get("dedupe_days", 30))
                except (ValueError, TypeError):
                    days = 30
                if target in by_id and days > 0:
                    dependencies[key] = by_id[target]
    graph = {key: [dependencies[key]] if key in dependencies else [] for key in groups}
    try:
        return list(TopologicalSorter(graph).static_order()), dependencies
    except CycleError as exc:
        raise ValueError(f"dedupe_feed 出现循环依赖：{' → '.join(exc.args[1])}") from exc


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

    atomic_write_text(log_path, "\n".join(lines) + "\n", mode=0o600)


def _make_provider(feed_cfg, cfg: Config):
    provider = providers.create(
        feed_cfg.type,
        {"group_title": cfg.group_title, **feed_cfg.options},
        {
            # 全局关键词 + 该源自己的关键词（feed 级的只影响这个源）
            "exclude_keywords": cfg.exclude_keywords + feed_cfg.exclude_keywords,
            # 跨源去重要读另一个 feed 的 XML（见 ithome 的 dedupe_feed）
            "output_dir": str(cfg.output_dir),
            "feed_paths": cfg.feed_paths,
            "history": feed_cfg.history or cfg.history,
            # 同一个 provider 的不同源不能共用增量缓存。
            "state_path": str(cfg.state_dir / f"{feed_cfg.id}.json"),
        },
    )
    provider.validate_options()
    return provider


def _check_url(name: str, url: str, *, allow_fragment: bool = False) -> None:
    try:
        parts = urlsplit(url)
        valid = (parts.scheme in {"http", "https"} and parts.hostname
                 and parts.port != 0 and parts.username is None and (allow_fragment or "#" not in url)
                 and not any(ch.isspace() or ord(ch) < 32 for ch in url))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(f"{name} 需要完整的 HTTP(S) 地址")


def cmd_check(cfg: Config, only: list[str], *, quiet: bool = False) -> int:
    """离线检查源的必填项与地址，不调用 setup/fetch 或创建任何目录。"""
    feeds = cfg.enabled_feeds(only)
    if not feeds:
        raise ValueError("没有启用的源")
    types = providers.available_types()
    _group_plan(_feed_groups(feeds, types))
    if any(_needs_browser(f, types) for f in feeds):
        _check_url("bridge.url", cfg.bridge_url)
    if cfg.base_url:
        _check_url("output.base_url", cfg.base_url)
        if "?" in cfg.base_url:
            raise ValueError("output.base_url 不能包含查询参数或片段")
    errors = []
    for f in feeds:
        try:
            provider = _make_provider(f, cfg)
            if f.type == "wechat_mp":
                provider.require("db_dir")
            page_url = provider.page_url()
            path = Path(f.filename)
            if (path.suffix.lower() not in {".xml", ".rss", ".atom"}
                    or any(part.startswith(".") for part in path.parts)):
                print(f"[{f.id}] 内置 HTTP 服务不会提供这个文件：{f.filename}", file=sys.stderr)
            _check_url("site_url", f.site_url or page_url, allow_fragment=True)
            hub = f.hub_url or cfg.hub_url
            if hub:
                _check_url("hub", hub)
                if not cfg.base_url:
                    raise ValueError("启用 WebSub 需要配置 output.base_url")
        except (ValueError, OSError, TypeError, OverflowError) as exc:
            errors.append(f"[{f.id}] {exc}")
    if errors:
        raise ValueError("\n".join(errors))
    if not quiet:
        print(f"配置检查通过，{len(feeds)} 个启用源（离线检查，未抓取）")
    return 0


def _load_state(feed_cfg, cfg: Config):
    store = Store(cfg.state_dir / f"{feed_cfg.id}.json",
                  history=feed_cfg.history or cfg.history)
    return store, store.load()


def _archive_evicted(
    arch: Archive, state_dir: Path, before: list[Item], items: list[Item],
    merged: list[Item], absorbed: set[str],
) -> int:
    """先保住窗口外的旧版本和本轮直接滚出窗口的条目，再允许更新 state。"""
    saved = {i.id for i in merged} | absorbed
    evicted = {i.id: i for i in before if i.id not in saved}
    gone = list(evicted.values())
    for item in items:
        if not item.id or item.id in saved:
            continue
        old = evicted.get(item.id)
        if old is not None:
            # 同一轮抓到的编辑可能直接滚出窗口。原文和有效的新版本都要保留。
            item = Store.merge_version(old, item)
            if item == old:
                continue
        gone.append(item)

    # 归档盘可能临时不可用。待补写的数据和源状态放在同一个盘，恢复后一并归档。
    pending = state_dir / ".pending" / f"{arch.feed_id}.archive.json"
    try:
        rows = json.loads(pending.read_text(encoding="utf-8"))
    except FileNotFoundError:
        rows = []
    if not isinstance(rows, list) or not all(Item.valid_record(row) for row in rows):
        raise ValueError(f"待归档数据损坏，请检查 {pending}")
    if not rows and not gone:
        return 0
    batch = [Item.from_dict(row) for row in rows] + gone
    try:
        count = arch.append(batch, dedupe_recent=True)
    except OSError as exc:
        if gone:
            # 只在两个位置都不能落盘时中止这个源，保留原状态供下一轮重试。
            # 长期离线时，同一批超出窗口的记录可能每轮都被抓到。
            seen = {}
            for row in rows:
                seen.setdefault(row["id"], []).append(row)
            size = len(rows)
            for item in gone:
                row = item.to_dict()
                versions = seen.setdefault(item.id, [])
                if row not in versions:
                    rows.append(row)
                    versions.append(row)
            if len(rows) != size:
                atomic_write_text(pending, json.dumps(rows, ensure_ascii=False), mode=0o600)
        print(f"[{arch.feed_id}] 归档暂不可用，{len(rows)} 条下轮重试：{exc}", file=sys.stderr)
        return 0
    if rows:
        pending.unlink(missing_ok=True)
    return count


def _run_feed(feed_cfg, cfg: Config, bridge: Bridge | None, force: bool = False,
              *, provider=None, peers=(), state=None, dependency: Future | None = None) -> dict:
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

    started = int(time.time())
    items = provider.fetch(bridge, known)
    # --force 只绕过抓取时的增量检查。后处理仍需区分已发布的通知和新通知。
    provider.previous_items = before
    # 使用默认窗口时先裁剪再复制嵌套字段，避免 --force 对大量出窗条目做深拷贝。
    trim = None if type(provider).trim_history is providers.Provider.trim_history else provider.trim_history
    merged, added = store.merge_items(before, items, trim_history=trim)

    # 跨窗口的去重指纹：窗口内的对比靠条目本身，窗口外的靠这份表
    # （条目会被 history 裁掉，表不会 —— 见 providers/zhihu.py 的 _dedupe_by_content）
    provider.seen_content = store.seen_content()
    # provider 自己的旧条目清理（公众号按时间窗口，见 wechat_mp.prune_superseded）。
    # 知乎的编辑换代不在这里：要先补全文、比改动大小，见 postprocess 里的 _prune_edits。
    merged = provider.prune_superseded(merged)
    if dependency is not None:
        # 抓取阶段仍可并行，只在真正读 XML 前等待。上游失败时仍可用上次成功的文件。
        dependency.exception()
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
    new_guids = {item.rss_guid for item in visible} - before_guids
    # 上一轮被扣住、这一轮进了 feed 的条目（见 zhihu 的 _publishable /
    # _enrich_fulltext）：全文补上了，或者确定补不到、不再扣。对阅读器来说同样是新
    # 内容。它们的 id 早就在 state 里了，光看 before_ids 认不出来，所以靠条目上那个
    # held 标记 —— 在这里摘掉，跟着下面 store.save(merged) 一起落盘。
    released_guids = {item.rss_guid for item in visible if item.extra.pop("held", False)}
    released_guids.update(item.rss_guid for item in visible if item.extra.pop("rss_unreported", False))
    released = len(released_guids & before_guids)
    new_visible = len(new_guids | released_guids)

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
        as_bytes=True,  # 内容比较、写盘和摘要复用同一份字节。
    )
    # 先完整生成 RSS 再提交：正文构建失败或输出盘已满时，不要让增量窗口提前推进。
    dirty = merged != before or fingerprints_changed or not store.path.exists()
    arch = _archive_for(feed_cfg, cfg)
    archived = 0
    saved = False
    digest = None

    def commit(*, replacing: bool = True) -> None:
        nonlocal archived, saved, digest
        if arch is not None:
            archived = _archive_evicted(
                arch, cfg.state_dir, before, items, merged, provider.absorbed_ids(merged),
            )
        # 频道标题、关键词规则也可能单独改变 XML。同步推进状态版本，使并发旧快照失效。
        if dirty or replacing:
            store.save(merged)
            saved = True
        if replacing and (feed_cfg.hub_url or cfg.hub_url):
            # 在 XML 可见前记录意图。若进程在更名时退出，补投会核对磁盘的真实摘要。
            digest = hashlib.sha256(rss).hexdigest()
            websub.Delivery(cfg.state_dir, feed_cfg.id, feed_url).remember(digest)

    with store.publication():
        try:
            changed = feed_mod.write_if_changed(output_path, rss, before_replace=commit)
        except OSError:
            # 临时 XML 和 state 均已落盘，最后一步更名仍可能失败。保留已补的全文，
            # 同时让下轮成功上架的条目还能触发通知。使用独立标记，不干预全文过滤。
            if saved and new_visible and (added or provider.derived_items or released):
                for item in merged:
                    if item.rss_guid in new_guids or item.rss_guid in released_guids:
                        item.extra["rss_unreported"] = True
                store.save(merged)
            raise
        if not changed:
            # 过滤、补全文进度和待发布记录只影响 state。
            commit(replacing=False)

        if cfg.adaptive_schedule:
            # 只有成功提交的抓取才推进时间。按原始新增记录学习，排除本地合成的合集。
            retry = bool(provider.held_ids) or any(
                i.pending_scans or i.extra.get("rss_unreported")
                or (i.extra.get("edit_retry") and not i.extra.get("digest_member"))
                for i in merged
            )
            schedule.record(cfg, feed_cfg, started, (i for i in items if i.id not in before_ids), retry)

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

    try:
        provider.after_save(items, bridge)
    except StopRequested:
        raise
    except Exception as exc:
        # 已成功发布的 XML 仍需通知下游，不能被标记已读等附带操作拦住。
        print(f"[{feed_cfg.id}] 保存后操作失败：{exc}", file=sys.stderr)
    return {
        "path": str(output_path),
        "changed": changed,
        "digest": digest,
        "total": len(visible),
        "added": added,
        "new_visible": new_visible,
        "dropped": dropped,
        "grouped": grouped,
        "held": held,
        "pending_scans": sum(i.pending_scans for i in merged),
        "suppressed": suppressed,
        "released": released,
        "derived": provider.derived_items,
        "dropped_log": dropped_log_path,
        "archived": archived,
        "archive_path": str(arch.live) if archived else "",
    }


def _archive_haystack(item: Item) -> str:
    return f"{plain_text(item)}\n{item.link or ''}\n{item.author or ''}".lower()


def _archive_line(item: Item) -> str:
    when = f"{item.published:%Y-%m-%d %H:%M}" if item.published else "-"
    title = " ".join((item.title or "").split()) or "(无标题)"
    return f"{when} | {title} | {item.link or '-'}"


def _archive_incomplete(feed_id: str, action: str, issues: dict) -> bool:
    if not (issues["invalid_rows"] or issues["read_errors"]):
        return False
    print(f"[{feed_id}] 归档{action}不完整，跳过 {issues['invalid_rows']} 条无效记录，"
          f"{issues['read_errors']} 个文件未完整读取", file=sys.stderr)
    return True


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
    incomplete = False
    for feed_cfg in cfg.feeds:
        arch = _archive_for(feed_cfg, cfg)
        if arch is None:
            print(f"  {feed_cfg.id:<24} 已关闭（archive: false）")
            continue
        try:
            s = arch.stats()
        except OSError as exc:
            incomplete = True
            print(f"[{feed_cfg.id}] 归档读取失败（{type(exc).__name__}）", file=sys.stderr)
            continue
        if _archive_incomplete(feed_cfg.id, "统计", s):
            incomplete = True
        if not s["files"]:
            print(f"  {feed_cfg.id:<24} 还没有归档"
                  "（条目滚出 history 窗口时才会进来）")
            continue
        span = "-"
        if s["first"] and s["last"]:
            span = f"{s['first']:%Y-%m-%d} ~ {s['last']:%Y-%m-%d}"
        print(f"  {feed_cfg.id:<24} {s['files']} 个文件  "
              f"{human_size(s['bytes']):>9}  {s['items']} 条  {span}")
    return int(incomplete)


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
    def matches(rec: dict) -> bool:
        return not keyword or keyword in _archive_haystack(Item.from_dict(rec["item"]))

    issues = Counter()
    try:
        if limit > 0:
            records = arch.tail_records(limit, predicate=matches if keyword else None, issues=issues)
        else:
            records = (rec for rec in arch.iter_records(issues=issues) if matches(rec))
        for rec in records:
            if as_json:
                print(json.dumps(rec, ensure_ascii=False))
            else:
                print(_archive_line(Item.from_dict(rec["item"])))
    except OSError as exc:
        print(f"[{feed_id}] 归档导出失败（{type(exc).__name__}）", file=sys.stderr)
        return 1
    return int(_archive_incomplete(feed_id, "导出", issues))


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="rss.py", allow_abbrev=False,
        description="用 Kimi WebBridge 抓取动态并生成 RSS",
    )
    parser.add_argument("-c", "--config", default=DEFAULT_CONFIG, help="配置文件路径")
    parser.add_argument("feeds", nargs="*", help="只处理这些源 id（默认全部）")
    parser.add_argument("--list", action="store_true", help="列出配置里的源")
    parser.add_argument("--schedule", action="store_true", help="离线查看今天各源的自动抓取时刻")
    parser.add_argument("--status", action="store_true", help="只读查看输出、状态、归档大小和 WebSub 确认情况")
    parser.add_argument("--check", action="store_true", help="离线检查配置、地址和源必填项，不抓取")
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
        help="--archive-dump 最多打印多少条（默认 0 = 全部；给 N 时取最新的 N 条）",
    )
    parser.add_argument(
        "--grep",
        help="--archive-dump 只打印标题/正文/链接/作者命中这个关键词的条目",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="--archive-dump 输出 JSONL 原始归档记录，--status 输出 JSON 数组",
    )
    args = parser.parse_intermixed_args(argv)
    dump = args.archive_dump is not None
    actions = (args.list, args.list_types, args.schedule, args.status, args.check, args.clean,
               args.ping, args.archive_stats, dump)
    if sum(actions) > 1:
        raise ValueError("一次只能执行一个查询或维护命令")
    args.maintenance = any(actions)
    if args.maintenance and (args.keep_tabs or args.force):
        raise ValueError("--keep-tabs 和 --force 只用于抓取")
    if args.json and not (args.status or dump):
        raise ValueError("--json 需要配合 --status 或 --archive-dump")
    if not dump and (args.limit is not None or args.grep is not None):
        raise ValueError("--limit 和 --grep 需要配合 --archive-dump")
    if args.limit is not None and args.limit < 0:
        raise ValueError("--limit 不能为负数")
    if args.feeds and (args.list or args.list_types or args.clean or args.archive_stats or dump):
        raise ValueError("此命令不接受额外的源 id")
    return args


def check_refresh_request(argv: list[str]) -> int:
    """仅在需要接管其他任务时调用，先确认本次参数和目标可以用于抓取。"""
    try:
        args = _parse_args(argv)
        if args.maintenance:
            raise ValueError("维护命令不能接管抓取任务")
        return cmd_check(load_config(args.config), args.feeds, quiet=True)
    except (OSError, ValueError) as exc:
        print(f"接管前检查失败，原任务继续运行：{exc}", file=sys.stderr)
        return 2


def cmd_clean(cfg: Config, stop: threading.Event) -> int:
    # 并发时按站点分了 session（见 _group_session），残留的标签页也分散在
    # 这些 session 里；逐个清，别只清主 session 就以为干净了。
    types = providers.available_types()
    sessions = [cfg.session]
    try:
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
    except ValueError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 2
    closed = 0
    left: list[dict] = []
    for i, session in enumerate(dict.fromkeys(sessions)):
        if stop.is_set():
            return 130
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
    return 130 if stop.is_set() else int(bool(left))


def cmd_ping(cfg: Config, feeds: list[FeedConfig]) -> int:
    """手动通知 Hub，不执行抓取或启动浏览器。"""
    if not any(f.mirror_ssh or f.hub_url or cfg.hub_url for f in feeds):
        print(
            "没有配置 hub（config.yaml 的 output.hub_url），无从通知。",
            file=sys.stderr,
        )
        return 2
    failed = 0
    for host in sorted({f.mirror_ssh for f in feeds if f.mirror_ssh}):
        from .mirror import request
        try:
            request(host, [f for f in feeds if f.mirror_ssh == host], ping=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[{host}] 远端 Hub 通知失败：{exc}", file=sys.stderr)
            failed += 1
    for feed_cfg in feeds:
        if feed_cfg.mirror_ssh or not (feed_cfg.hub_url or cfg.hub_url):
            continue
        output_path = cfg.output_dir / feed_cfg.filename
        if not output_path.is_file():
            failed += 1
            print(f"[{feed_cfg.id}] 无法通知，缺少 RSS 文件：{output_path}", file=sys.stderr)
            continue
        delivery = websub.Delivery(cfg.state_dir, feed_cfg.id, _feed_url(cfg, feed_cfg))
        digest = delivery.pending(output_path)
        if not _notify_hub(feed_cfg, cfg):
            failed += 1
        elif digest:
            delivery.accepted(digest)
    return 1 if failed else 0


def _run_group(group: list[FeedConfig], cfg: Config, bridge: Bridge | None, stop: threading.Event,
               force: bool, dependency: Future | None) -> list[tuple]:
    """按组串行抓；返回 [(feed, result, error)]，不抛给线程池。"""
    if group[0].mirror_ssh:
        from .mirror import sync
        return sync(group, cfg, stop, force, _feed_url)
    out: list[tuple] = []
    pending = []
    for feed_cfg in group:
        if stop.is_set():
            raise StopRequested()
        try:
            provider = _make_provider(feed_cfg, cfg)
            provider.stop_event = stop
            # 同站预取前就要知道哪些源已有历史，整轮复用同一份快照。
            state = _load_state(feed_cfg, cfg)
            provider.previous_items = [] if force else state[1]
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
            r = _run_feed(feed_cfg, cfg, bridge, force=force,
                          provider=provider, peers=peers, state=state, dependency=dependency)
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
            and any(f.type == "bilibili" and f.options.get("backup_history") is True for f in group)):
        try:
            backup_daily(bridge, cfg.archive_dir, cfg.group_title)
        except StopRequested as e:
            out.append((group[0], None, e))
        except Exception as e:
            print(f"[bilibili-history] 备份失败，下轮重试：{e}", file=sys.stderr)
    return out


def _report_source(feed_cfg: FeedConfig, r: dict) -> None:
    extras = [f"共 {r['total']} 条"]
    if feed_cfg.mirror_ssh:
        extras.append(f"同步自 {feed_cfg.mirror_ssh}")
    if r["added"] != r["new_visible"]:
        extras.append(f"抓到 {r['added']} 条新记录")
    if r["dropped"]:
        extras.append(f"过滤 {r['dropped']} 条")
    if r["grouped"]:
        extras.append(f"并入合集 {r['grouped']} 条")
    if r["held"]:
        extras.append(f"另有 {r['held']} 条待发")
    if r.get("pending_scans"):
        extras.append(f"待补分页 {r['pending_scans']} 处")
    if r["suppressed"]:
        extras.append(f"{r['suppressed']} 条只改了少量文字，不重发")
    if r["released"]:
        extras.append(f"补发 {r['released']} 条")
    extras.append(f"耗时 {r['elapsed']:.2f}s")
    print(f"[{feed_cfg.id}] 新增 {r['new_visible']} 条"
          f"（{'，'.join(extras)}）-> {_short(r['path'])}")
    if r["archived"]:
        print(f"    [归档] {r['archived']} 条 -> {_short(r['archive_path'])}")


def _refresh(cfg: Config, feeds: list[FeedConfig], stop: threading.Event, refresh_start: float,
             *, force: bool, keep_tabs: bool) -> int:
    # 只有依赖浏览器的源才建 Bridge。读本地文件的源（type 的 needs_browser=False）
    # 不该因为 WebBridge 没开就整个跑不了 —— 比如只想刷新公众号推送的时候。
    types = providers.available_types()
    try:
        groups = _feed_groups(feeds, types)
        order, dependencies = _group_plan(groups)
    except ValueError as e:
        print(f"配置错误: {e}", file=sys.stderr)
        return 2
    concurrency = max(1, min(cfg.concurrency, len(groups)))

    # 同站共用一个 Bridge/session，允许同页预取，导航和后处理仍然串行。
    browser_groups = {key: group for key, group in groups.items() if _needs_browser(group[0], types)}
    bridges: dict[str, Bridge] = {}

    def prepare_bridges() -> None:
        if cfg.chrome_profiles:
            from .chrome import ChromeBridge
            for key in browser_groups:
                bridges[key] = ChromeBridge(cfg.state_dir / "chrome", key, stop.is_set)
            return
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

    close_tabs = cfg.chrome_profiles or (cfg.close_session and not keep_tabs)
    failed = 0
    completed = []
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

    executor = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="feed")
    # 通知只发送轻量表单，实际投递仍由 Hub 限流。慢请求不应阻塞其他站点关标签页。
    publisher = ThreadPoolExecutor(max_workers=4, thread_name_prefix="publish")
    publishing = {}
    submitted = {}
    browser_only_failure = False

    def publish(f, digest: str | None = None) -> None:
        if stop.is_set() or not (f.hub_url or cfg.hub_url):
            return
        delivery = websub.Delivery(cfg.state_dir, f.id, _feed_url(cfg, f))
        if not digest:
            digest = delivery.pending(cfg.output_dir / f.filename)
            if not digest:
                return
            print(f"[{f.id}] 重试上轮未确认的 WebSub 通知")
        job = publisher.submit(_notify_hub, f, cfg)
        publishing[job] = (delivery, digest)

    def submit(key: str) -> None:
        dependency = submitted.get(dependencies.get(key))
        submitted[key] = executor.submit(
            _run_group, groups[key], cfg, bridges.get(key), stop, force, dependency,
        )

    try:
        # 无需浏览器的源提前开工。若浏览器不可用，串行模式也继续处理这些源。
        if browser_groups:
            if concurrency > 1:
                for key in order:
                    if key not in browser_groups and (
                        key not in dependencies or dependencies[key] in submitted
                    ):
                        submit(key)
            try:
                prepare_bridges()
            except BridgeError as e:
                print(str(e), file=sys.stderr)
                browser_only_failure = len(browser_groups) == len(groups)
                failed += sum(len(group) for group in browser_groups.values())
                for group in browser_groups.values():
                    for source in group:
                        publish(source)

        for key in order:
            if key not in submitted and (key not in browser_groups or key in bridges):
                submit(key)
        futures = {future: key for key, future in submitted.items()}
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
                for source in group:
                    publish(source)
                continue

            for feed_cfg, r, err in results:
                if isinstance(err, StopRequested):
                    interrupted = True
                    continue
                if err is not None:
                    failed += 1
                    print(f"[{feed_cfg.id}] 失败: {err}", file=sys.stderr)
                    # 抓取失败不妨碍补投磁盘上次成功发布的 XML。
                    publish(feed_cfg)
                    continue

                _report_source(feed_cfg, r)
                completed.append(feed_cfg.id)
                # 编辑、合集、补全也可能改变订阅。仅 state 变化时不唤醒下游。
                if r["changed"]:
                    changed = True
                    # 桌面提醒仍只报真正新增的可见内容。
                    if r["new_visible"] and (r["added"] or r["derived"] or r["released"]):
                        name = feed_cfg.title or feed_cfg.id
                        news.append(f"{name} +{r['new_visible']}")
                publish(feed_cfg, r.get("digest"))
    except (KeyboardInterrupt, StopRequested):
        # 被 pm2 stop / Ctrl-C / kill 打断（关机、手动重跑等）：不打 traceback
        # 污染日志，但仍然走下面的清理。KeyboardInterrupt 还留着兜底 —— 信号 handler
        # 之外（比如非主线程）抛出来的中断也得收干净。
        interrupted = True
    finally:
        # 中断可能来自任意一个 worker（StopRequested 作为 future 的异常返回），
        # 也可能直接打断主线程；统一在这里报一次，别漏掉。
        interrupted = interrupted or stop.is_set()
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
        publisher.shutdown(wait=True, cancel_futures=interrupted or stop.is_set())

    if interrupted or stop.is_set():
        return 130
    for job, (delivery, digest) in publishing.items():
        try:
            if job.result():
                delivery.accepted(digest)
                published[delivery.topic] = digest
        except Exception as exc:
            print(f"[{delivery.feed_id}] WebSub 通知异常，下轮重试：{exc}", file=sys.stderr)
    changed = changed or bool(published)
    # 仅当外部调用方明确指定路径时导出本轮更新标记。
    marker = os.environ.get("LOCAL_RSS_CHANGE_FILE")
    if changed and marker:
        try:
            atomic_write_text(Path(marker), json.dumps(published), mode=0o600)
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
    if failed and os.environ.get("LOCAL_RSS_MIRROR_RESULT") == "1":
        # 仅凭退出码 1 无法区分哪些源已完成发布。
        print("LOCAL_RSS_COMPLETED=" + json.dumps(completed))
    if browser_only_failure:
        return 3
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    refresh_start = time.monotonic()
    try:
        args = _parse_args(argv)
    except ValueError as exc:
        print(f"参数错误：{exc}", file=sys.stderr)
        return 2

    if args.list_types:
        for name, cls in sorted(providers.available_types().items()):
            print(f"{name:12} {cls.description}")
        return 0

    try:
        cfg = load_config(args.config)
        if args.check:
            return cmd_check(cfg, args.feeds)
        if args.status:
            from .status import show_status
            return show_status(cfg, args.feeds, as_json=args.json)
    except (OSError, ValueError) as e:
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
    if args.archive_dump is not None:
        return cmd_archive_dump(
            cfg, args.archive_dump, limit=args.limit or 0, grep=args.grep or "", as_json=args.json
        )

    if args.clean:
        with _stop_signals() as stop:
            return cmd_clean(cfg, stop)

    try:
        feeds = cfg.enabled_feeds(args.feeds)
    except ValueError as e:
        print(f"参数错误: {e}", file=sys.stderr)
        return 2

    if not feeds:
        print("没有需要处理的源。", file=sys.stderr)
        return 1

    if args.ping:
        return cmd_ping(cfg, feeds)
    if args.schedule:
        if not cfg.adaptive_schedule:
            print("未启用 adaptive_schedule，每次定时触发均刷新全部启用源。")
            return 0
        schedule.show(cfg, feeds, int(time.time()))
        return 0
    if (cfg.adaptive_schedule and os.environ.get("LOCAL_RSS_SCHEDULED") == "1"
            and not args.feeds and not args.force):
        now = int(time.time())
        due = [f for f in feeds if f.mirror_ssh or schedule.due(cfg, f, now)]
        mirrors = sum(bool(f.mirror_ssh) for f in due)
        print(f"[调度] {len(due) - mirrors} 个源到期，{mirrors} 个远端镜像")
        if not due:
            return 0
        feeds = due
    with _stop_signals() as stop:
        return _refresh(cfg, feeds, stop, refresh_start, force=args.force, keep_tabs=args.keep_tabs)


if __name__ == "__main__":
    sys.exit(main())
