"""B 站观看历史。每天复用一次 RSS 的浏览器会话，私有数据只进 archive。"""

from __future__ import annotations

import csv
import json
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from .bridge import Bridge
from .providers.bilibili import BILIBILI_LIGHT_URL

CST = timezone(timedelta(hours=8))
API = "https://api.bilibili.com/x/web-interface/"
HEADER = ["观看时间（北京时间）", "类型", "标题", "UP主", "播放进度", "总时长", "链接",
          "分区", "BV号", "分P序号", "分集或分P标题", "UP主UID", "播放位置（秒）", "总时长（秒）"]


def _data(bridge: Bridge, endpoint: str) -> dict:
    result = bridge.fetch_json(API + endpoint)
    body = result.get("body") or {}
    if not result.get("ok") or body.get("code") != 0 or not isinstance(body.get("data"), dict):
        raise RuntimeError(f"B 站请求失败，HTTP {result.get('status')}，业务码 {body.get('code')}")
    return body["data"]


def _account(bridge: Bridge) -> int:
    nav = _data(bridge, "nav")
    if not nav.get("isLogin") or not nav.get("mid"):
        raise RuntimeError("请先在 Chrome 登录 B 站")
    return int(nav["mid"])


def _key(item: dict) -> tuple:
    # 同一次观看跨页或跨天只保留最新进度。相同视频不同时间的观看分别保留。
    h = item["history"]
    return h["business"], h["oid"], h.get("epid"), h.get("cid"), item["view_at"]


def _update(bridge: Bridge, records: dict) -> None:
    cursor = {"max": 0, "view_at": 0, "business": ""}
    previous = set(records)
    seen = set()
    while True:
        params = urlencode(dict(cursor, ps=30, type="all"))
        data = _data(bridge, "history/cursor?" + params)
        page = data.get("list")
        if not isinstance(page, list):
            raise ValueError("历史列表格式异常")
        if not page:
            return
        batch = {_key(item): item for item in page}
        known = batch.keys() <= previous
        records.update(batch)
        if known:
            return
        cursor = {k: data["cursor"][k] for k in ("max", "view_at", "business")}
        marker = tuple(cursor.values())
        if marker in seen or not cursor["view_at"]:
            raise ValueError("历史记录分页游标异常")
        seen.add(marker)
        time.sleep(0.5)


def _hms(seconds: int) -> str:
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"


def _safe(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def _row(item: dict) -> list:
    h = item["history"]
    kind = h["business"]
    label = {"archive": "视频", "live": "直播", "article": item.get("badge") or "专栏",
             "pgc": item.get("badge") or "影视", "cheese": "课程", "article-list": "文集"}
    page = h.get("page") or 0
    url = item.get("uri") or ""
    if kind == "article" and not url:
        url = f"https://www.bilibili.com/read/cv{h['oid']}"
    if kind == "archive":
        if not url and h.get("bvid"):
            url = "https://www.bilibili.com/video/" + h["bvid"]
        if url and page > 1 and "p=" not in url:
            url += ("&" if "?" in url else "?") + f"p={page}"
    if kind in ("pgc", "cheese") and h.get("epid"):
        section = "bangumi" if kind == "pgc" else "cheese"
        url = f"https://www.bilibili.com/{section}/play/ep{h['epid']}"
    if url.startswith("//"):
        url = "https:" + url
    video = kind in ("archive", "pgc", "cheese")
    seconds = item.get("progress") if video else None
    length = item.get("duration") if video else None
    progress = "已看完" if seconds == -1 else ""
    if seconds is not None and seconds >= 0:
        progress = _hms(seconds)
    part = h.get("part") if h.get("part") != item["title"] else ""
    return [_safe(v) for v in [
        datetime.fromtimestamp(item["view_at"], CST).strftime("%Y-%m-%d %H:%M:%S"),
        label.get(kind, kind), item["title"], item.get("author_name"), progress,
        _hms(length) if length and length > 0 else "", url, item.get("tag_name"), h.get("bvid"),
        page if page and (page > 1 or item.get("videos", 0) > 1) else "",
        item.get("show_title") or item.get("long_title") or part, item.get("author_mid") or "",
        seconds if seconds is not None and seconds >= 0 else "", length if length and length > 0 else "",
    ]]


@contextmanager
def _atomic(path: Path, encoding="utf-8"):
    tmp = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding=encoding,
                                      newline="", delete=False)
    try:
        with tmp as f:
            yield f
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def backup_daily(bridge: Bridge, archive_dir: Path, group_title: str) -> None:
    """由 run.sh 的单实例锁保护。两个文件均落盘后才登记成功，失败留待下轮重试。"""
    folder = archive_dir / "bilibili-history"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    raw, table, stamp = (folder / name for name in ("history.json", "history.csv", "status.json"))
    now = datetime.now(CST)
    status = json.loads(stamp.read_text(encoding="utf-8")) if stamp.exists() else {}
    if status and not raw.exists():
        raise RuntimeError("历史归档缺失，请检查 history.json")
    if status.get("date") == now.date().isoformat() and table.exists():
        return

    bridge.ensure_tab(BILIBILI_LIGHT_URL, group_title=group_title)
    uid = _account(bridge)
    if status and status["uid"] != uid:
        raise RuntimeError("B 站账号已切换，跳过备份以免混入其他账号的记录")
    previous = json.loads(raw.read_text(encoding="utf-8")) if raw.exists() else []
    records = {_key(i): i for i in previous}
    if len(records) != len(previous) or len(records) < status.get("total", 0):
        raise ValueError("历史归档条数异常，保留原文件")
    _update(bridge, records)
    if _account(bridge) != uid:
        raise RuntimeError("备份期间 B 站账号发生变化")
    items = sorted(records.values(), key=lambda i: i["view_at"], reverse=True)
    added = len(items) - len(previous)
    with _atomic(table, "utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(HEADER)
        writer.writerows(_row(item) for item in items)
    with _atomic(raw) as f:
        json.dump(items, f, ensure_ascii=False, separators=(",", ":"))
    with _atomic(stamp) as f:
        json.dump(dict(date=now.date().isoformat(), uid=uid, total=len(items), added=added,
                       completed_at=datetime.now(CST).isoformat(timespec="seconds")), f)
    print(f"[bilibili-history] 新增 {added} 条，共 {len(items)} 条 -> {folder}")
