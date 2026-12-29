"""用本地历史选择每个源的抓取时刻。调度数据可丢弃，不能影响 RSS 提交。"""
from __future__ import annotations

import json
import math
import re
import sys
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from pathlib import Path

from .archive import Archive
from .atomic import atomic_write_text
from .config import Config, FeedConfig
from .models import Item
from .store import Store

DAYS = 42
STEP = 15 * 60
OFFSET = 6 * 60
GRACE = 5 * 60
SLOTS = 24 * 3600 // STEP
# 上架日期可能只有年月日或指向未来，晚点的分钟也常常只是月份。
_OBSERVED = {"xiaomi_shop", "latepost"}
_DIGESTS = {"image_digest", "ithome_digest", "zhihu_like_digest"}


def _tick(stamp: float) -> int:
    """最近已到的触发时刻，和 launchd 的 :06/:21/:36/:51 对齐。"""
    return int((stamp - OFFSET) // STEP) * STEP + OFFSET


def _published(item: Item) -> int | None:
    if not item.published or item.extra.get("kind") in _DIGESTS:
        return None
    try:
        stamp = math.ceil(item.published.timestamp())
    except (ValueError, OverflowError, OSError):
        return None
    # 发稿后留五分钟给列表更新。00:00 的定时稿会安排在 00:06。
    return _tick(stamp + GRACE + STEP - 1)


def _discoveries(cfg: Config, feed: FeedConfig):
    """首次启动时从 PM2 日志恢复发现新记录的时刻，不把合集发布算作新增。"""
    match = re.compile(r"^(.{19}): \[" + re.escape(feed.id) + r"\] 新增 (\d+) 条")
    try:
        with (cfg.log_dir / "pm2-out.log").open("rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - 16 * 1024 * 1024))
            for raw in stream:
                line = raw.decode("utf-8", "replace")
                m = match.match(line)
                if not m:
                    continue
                added = re.search(r"抓到 (\d+) 条新记录", line)
                if int(added[1] if added else m[2]):
                    try:
                        yield _tick(datetime.fromisoformat(m[1]).timestamp() + STEP // 2)
                    except ValueError:
                        continue
    except FileNotFoundError:
        return
    except OSError as exc:
        print(f"[{feed.id}] 无法读取历史日志：{exc}", file=sys.stderr)


def _seed(cfg: Config, feed: FeedConfig, now: int) -> set[int]:
    if feed.type in _OBSERVED:
        events = _discoveries(cfg, feed)
    else:
        # 仅在首次建模时读取归档，限制解压和内存开销。按 ID 去掉重复版本。
        rows = Archive(cfg.archive_dir, feed.id).tail_records(4500)
        items = {row["item"]["id"]: Item.from_dict(row["item"]) for row in rows}
        items.update((i.id, i) for i in Store(cfg.state_dir / f"{feed.id}.json").load())
        events = (_published(i) for i in items.values())
    return {t for t in events if t and now - (DAYS + 1) * 86400 <= t <= now}


def plan(feed: FeedConfig, samples: set[int], day: date, *, cold: bool = False) -> list[int]:
    """返回当日 96 个候选时刻中应抓取的下标。每个时段每天最多计一次。"""
    if cold:
        return list(range(0, SLOTS, 2))
    weights = {}
    for age in range(1, DAYS + 1):
        past = day - timedelta(days=age)
        same = (past.weekday() < 5) == (day.weekday() < 5)
        weights[past] = 2 ** (-age / 14) * (1 if same else 0.5)
    total = sum(weights.values())
    probability = [0.0] * SLOTS
    for stamp in samples:
        t = datetime.fromtimestamp(stamp)
        slot = t.hour * 4 + t.minute // 15
        probability[slot] += weights.get(t.date(), 0) / total

    # 每天 00:06 保留一次同步（含 B 站每日备份）。从上一个抓取点 i 到 j，
    # 中间每个有更新的时段 k 要多等 j-k 个刻度。用动态规划最小化加权等待
    # 和请求成本之和，低峰最多隔一小时，通知最多半小时。
    alerts = feed.type == "bilibili_notify" or feed.options.get("mode") == "notifications"
    gap = 2 if alerts else 4
    # 低频源也应能学到每周几次的固定发稿时刻，避免请求成本淹没小样本。
    request_cost = min(0.24, max(0.06, sum(probability) / 55))
    # 通知通常在 :06/:36 刷新。同站的其他源优先共用标签页，明显高峰才加开。
    extra_cost = 0.10 if feed.type in {"bilibili", "bilibili_notify", "zhihu"} else 0.01
    cost, parent = [0.0], [-1]
    for j in range(1, SLOTS + 1):
        wait = 0.0
        choices = []
        for i in range(j - 1, max(-1, j - gap - 1), -1):
            choices.append((cost[i] + wait, i))
            wait += probability[i] * (j - i)
        best, prev = min(choices)
        cost.append(best + request_cost + (extra_cost if j % 2 else 0))
        parent.append(prev)
    slots = []
    j = SLOTS
    while j:
        j = parent[j]
        slots.append(j)
    return slots[::-1]


def _path(cfg: Config, feed: FeedConfig) -> Path:
    return cfg.state_dir / ".schedule" / f"{feed.id}.json"


def _load(cfg: Config, feed: FeedConfig, now: int) -> dict | None:
    try:
        data = json.loads(_path(cfg, feed).read_text(encoding="utf-8"))
        if (isinstance(data, dict) and data.get("type") == feed.type
                and all(type(data.get(k)) is int and 0 <= data[k] <= now for k in ("last", "start"))
                and type(data.get("retry")) is bool and isinstance(data.get("samples"), list)
                and all(type(t) is int and 0 < t <= now + STEP for t in data["samples"])):
            return data
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError):
        pass
    print(f"[{feed.id}] 调度记录不可用，将从历史重新学习", file=sys.stderr)
    return None


def record(cfg: Config, feed: FeedConfig, started: int, fresh: Iterable[Item], retry: bool) -> None:
    """每次成功后保存时间，包含无新增和手动刷新。失败保留上次成功时间。"""
    now = int(started)
    try:
        data = _load(cfg, feed, now)
        samples = set(data["samples"]) if data else _seed(cfg, feed, now)
        start = data["start"] if data else min(samples, default=now)
        for item in fresh:
            if item.extra.get("kind") in _DIGESTS:
                continue
            t = None if feed.type in _OBSERVED else _published(item)
            samples.add(t if t and t <= now + STEP else _tick(now))
        cutoff = now - (DAYS + 1) * 86400
        payload = dict(type=feed.type, last=now, start=start, retry=retry,
                       samples=sorted(t for t in samples if t >= cutoff))
        atomic_write_text(_path(cfg, feed), json.dumps(payload), mode=0o600)
    except (OSError, ValueError, OverflowError, TypeError, RecursionError) as exc:
        print(f"[{feed.id}] 调度记录更新失败，保留重试机会：{exc}", file=sys.stderr)


def _today(feed: FeedConfig, data: dict, now: int) -> list[int]:
    return plan(feed, set(data["samples"]), datetime.fromtimestamp(now).date(),
                cold=now - data["start"] < 7 * 86400)


def due(cfg: Config, feed: FeedConfig, now: int) -> bool:
    data = _load(cfg, feed, now)
    pending = cfg.state_dir / ".pending"
    if (not data or data["retry"] or not (cfg.output_dir / feed.filename).is_file()
            or not (cfg.state_dir / f"{feed.id}.json").is_file()
            or (pending / f"{feed.id}.archive.json").exists()
            or (pending / f"{feed.id}.websub").exists()):
        return True
    # 唤醒时只补跑一次。用成功抓取的时间，不能用内容未变时不会写盘的 XML 时间。
    tick = datetime.fromtimestamp(_tick(now))
    if data["last"] >= tick.timestamp():
        return False
    slot = tick.hour * 4 + tick.minute // 15
    latest = max(i for i in _today(feed, data, int(tick.timestamp())) if i <= slot)
    return data["last"] < (tick - timedelta(minutes=15 * (slot - latest))).timestamp()


def show(cfg: Config, feeds: list[FeedConfig], now: int) -> None:
    """不写调度记录，便于在首次定时刷新前预览。"""
    day = datetime.fromtimestamp(now).date()
    print(f"{day} 本地时间，按小时列出抓取分钟（不含失败重试和唤醒补跑）")
    for feed in feeds:
        data = _load(cfg, feed, now)
        if data is None:
            try:
                samples = _seed(cfg, feed, now)
            except (OSError, ValueError) as exc:
                print(f"[{feed.id}] 无法读取历史，使用初始计划：{exc}", file=sys.stderr)
                samples = set()
            data = dict(samples=samples, start=min(samples, default=now))
        slots = _today(feed, data, now)
        where = feed.mirror_ssh or ("服务器" if cfg.chrome_profiles else "本机")
        print(f"[{feed.id}] {where} {len(slots)} 次，历史活跃时段 {len(data['samples'])} 个")
        groups = []
        for h in range(24):
            minute = OFFSET // 60 + int(sys.platform == "darwin" and not feed.mirror_ssh)
            minutes = "/".join(f"{i % 4 * 15 + minute:02}" for i in slots if i // 4 == h)
            if groups and groups[-1][2] == minutes:
                groups[-1][1] = h
            else:
                groups.append([h, h, minutes])
        print("  " + "  ".join((f"{a:02}" if a == b else f"{a:02}-{b:02}") + f":{m}"
                               for a, b, m in groups))
