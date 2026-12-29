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
SNAPSHOT = ("history.json", "history.csv", "status.json")


def _data(bridge: Bridge, endpoint: str) -> dict:
    result = bridge.fetch_json(API + endpoint)
    if not isinstance(result, dict) or not isinstance(result.get("body"), dict):
        raise RuntimeError("B 站请求失败，接口未返回有效数据")
    body = result["body"]
    status, code = result.get("status"), body.get("code")
    if type(code) is not int or (status is not None and type(status) is not int):
        raise RuntimeError("B 站请求失败，接口状态码无效")
    if result.get("ok") is not True or code != 0 or not isinstance(body.get("data"), dict):
        raise RuntimeError(f"B 站请求失败，HTTP {status}，业务码 {code}")
    return body["data"]


def _account(bridge: Bridge) -> int:
    nav = _data(bridge, "nav")
    mid = str(nav.get("mid", ""))
    if nav.get("isLogin") is not True or not mid.isdecimal() or int(mid) <= 0:
        raise RuntimeError("请先在 Chrome 登录 B 站")
    return int(mid)


def _key(item: dict) -> tuple:
    # 同一次观看跨页或跨天只保留最新进度。相同视频不同时间的观看分别保留。
    try:
        h = item["history"]
        key = h["business"], h["oid"], h.get("epid"), h.get("cid"), item["view_at"]
        hash(key)
        return key
    except (KeyError, TypeError) as exc:
        raise ValueError("历史记录缺少有效的标识或观看时间") from exc


def _update(bridge: Bridge, records: dict) -> None:
    cursor = {"max": 0, "view_at": 0, "business": ""}
    fetched = {}
    seen = set()
    while True:
        params = urlencode(dict(cursor, ps=30, type="all"))
        data = _data(bridge, "history/cursor?" + params)
        page = data.get("list")
        if not isinstance(page, list):
            raise ValueError("历史列表格式异常")
        known = True
        for item in page:
            key = _key(item)
            # 接口从新到旧。后续重叠页不能把首屏的已看完（-1）换成旧进度。
            fetched.setdefault(key, item)
            if key not in records:
                known = False
        if known:
            # 只与上轮归档判断重合，本轮分页完整后再一次性更新。
            records.update(fetched)
            return
        next_cursor = data.get("cursor")
        if (not isinstance(next_cursor, dict)
                or type(next_cursor.get("max")) not in (int, str)
                or type(next_cursor.get("view_at")) is not int
                or not isinstance(next_cursor.get("business"), str)):
            raise ValueError("历史记录分页游标异常")
        cursor = {k: next_cursor[k] for k in cursor}
        marker = tuple(cursor.values())
        if marker in seen or cursor["view_at"] <= 0:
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
def _stage(path: Path, encoding="utf-8"):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
        yield f
        f.flush()
        os.fsync(f.fileno())


def _status(path: Path) -> dict:
    status = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(status, dict) or type(status.get("uid")) is not int or status["uid"] <= 0
            or type(status.get("total", 0)) is not int or status.get("total", 0) < 0):
        raise ValueError("历史备份状态无效，保留原文件")
    return status


def _publish(folder: Path, status: dict) -> dict:
    """只有三份文件都已写完才会出现 .pending。中断后继续未完成的改名，最后发布状态。"""
    pending = folder / ".pending"
    if pending.is_symlink():
        raise RuntimeError("待提交的历史归档目录无效，保留原文件")
    if not pending.exists():
        return status
    # 恢复前核对尚未移动的文件及原账号。不能把错误目录或残缺的旧快照当本轮提交。
    files = list(pending.iterdir())
    if files:
        remaining = SNAPSHOT[-len(files):]
        if ({p.name for p in files} != set(remaining)
                or any(p.is_symlink() or not p.is_file() for p in files)
                or any(not (folder / name).is_file() for name in SNAPSHOT if name not in remaining)):
            raise RuntimeError("待提交的历史归档不完整，保留原文件")
        ready = _status(pending / SNAPSHOT[-1])
        if status and (status["uid"] != ready["uid"] or status.get("total", 0) > ready.get("total", 0)):
            raise RuntimeError("待提交的历史归档账号或条数不符，保留原文件")
        for name in remaining:
            os.replace(pending / name, folder / name)
        status = ready
    pending.rmdir()
    return status


def backup_daily(bridge: Bridge, archive_dir: Path, group_title: str) -> None:
    """由 run.sh 的单实例锁保护。两个文件均落盘后才登记成功，失败留待下轮重试。"""
    folder = archive_dir / "bilibili-history"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    # 先完成已核对过登录账号的上轮提交，避免只剩一份无账号标识的 history.json。
    raw, table, stamp = (folder / name for name in SNAPSHOT)
    status = _publish(folder, _status(stamp) if stamp.exists() else {})
    now = datetime.now(CST)
    if status and not raw.exists():
        raise RuntimeError("历史归档缺失，请检查 history.json")
    if status.get("date") == now.date().isoformat() and table.exists():
        return

    bridge.ensure_tab(BILIBILI_LIGHT_URL, group_title=group_title)
    uid = _account(bridge)
    if status and status["uid"] != uid:
        raise RuntimeError("B 站账号已切换，跳过备份以免混入其他账号的记录")
    previous = json.loads(raw.read_text(encoding="utf-8")) if raw.exists() else []
    if not isinstance(previous, list):
        raise ValueError("历史归档格式异常，保留原文件")
    records = {_key(i): i for i in previous}
    if len(records) != len(previous) or len(records) < status.get("total", 0):
        raise ValueError("历史归档条数异常，保留原文件")
    _update(bridge, records)
    if _account(bridge) != uid:
        raise RuntimeError("备份期间 B 站账号发生变化")
    items = sorted(records.values(), key=lambda i: i["view_at"], reverse=True)
    added = len(items) - len(previous)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".writing-") as temp:
        stage = Path(temp)
        with _stage(stage / table.name, "utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(HEADER)
            writer.writerows(_row(item) for item in items)
        with _stage(stage / raw.name) as f:
            json.dump(items, f, ensure_ascii=False, separators=(",", ":"))
        with _stage(stage / stamp.name) as f:
            json.dump(dict(date=now.date().isoformat(), uid=uid, total=len(items), added=added,
                           completed_at=datetime.now(CST).isoformat(timespec="seconds")), f)
        os.replace(stage, folder / ".pending")
    _publish(folder, status)
    print(f"[bilibili-history] 新增 {added} 条，共 {len(items)} 条 -> {folder}")
