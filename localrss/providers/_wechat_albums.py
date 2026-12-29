"""订阅号信息流不一定落到 biz_message。用已关注账号的公开合集补齐图文。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit


def subscriptions(db_dir: Path, allowed: set[str]) -> dict[str, str]:
    """只取当前关注的订阅号，返回公开 __biz 到微信用户名的映射。"""
    contact = db_dir / "contact/contact.db"
    if not contact.exists():
        return {}
    result = {}
    try:
        with closing(sqlite3.connect(f"file:{contact}?mode=ro", uri=True)) as con:
            for user, info in con.execute(
                "SELECT c.username, b.brand_info FROM contact c JOIN biz_info b"
                " ON b.username=c.username WHERE (c.local_type & 1)=1 AND b.type=0"
            ):
                if user not in allowed:
                    continue
                match = re.search(r"__biz=([\w+/=-]+)", info or "")
                if match:
                    result[match[1]] = user
    except sqlite3.Error as e:
        print(f"    [订阅号] 无法读取关注列表：{e}", file=sys.stderr)
    return result


def public_article(url: str) -> tuple[str, str, str] | None:
    """返回 (__biz, 缓存键, 公开链接)。分享缓存可能包含会话及设备参数。"""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if (parts.scheme not in ("http", "https") or parts.netloc.lower() != "mp.weixin.qq.com"
            or parts.path != "/s"):
        return None
    query = dict(parse_qsl(parts.query))
    if not all(query.get(k) for k in ("__biz", "mid", "idx", "sn")):
        return None
    params = {k: query[k] for k in ("__biz", "mid", "idx", "sn", "chksm") if k in query}
    key = hashlib.sha256(f"{params['mid']}:{params['idx']}".encode()).hexdigest()[:20]
    return params["__biz"], key, "https://mp.weixin.qq.com/s?" + urlencode(params, safe="=")


def _discover(page: str) -> list[str]:
    # 只看文章自己的合集信息，避免正文里引用的别家合集。验证页不能缓存为空集。
    if not re.search(r"""id=["']js_content["']""", page):
        raise ValueError("没有文章正文")
    block = re.search(r"var\s+album_info_list\s*=\s*\[(.*?)\]\s*;", page, re.S)
    if not block:
        return []
    return sorted(set(re.findall(r"""albumId(?:Str)?:\s*['"](\d+)['"]""", block[1])))


def _articles(page: str, biz: str):
    data = json.loads(page)
    if data.get("base_resp", {}).get("ret") != 0:
        raise ValueError("微信未返回合集")
    for row in data["getalbum_resp"]["article_list"]:
        article = public_article(row.get("url"))
        if not article or article[0] != biz or not isinstance(row.get("title"), str):
            continue
        ts = str(row.get("create_time"))
        if row["title"].strip() and ts.isdecimal() and 0 < int(ts) <= time.time():
            yield row["title"], article[2], int(ts), article[1]


def _load(path: Path | None) -> dict:
    if path and path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {biz: row for biz, row in data.items()
                        if isinstance(row, dict) and isinstance(row.get("articles"), dict)
                        and isinstance(row.get("albums"), dict)
                        and isinstance(row.get("latest", {}), dict)
                        and all(isinstance(t, int) for field in ("albums", "latest")
                                for t in row.get(field, {}).values())}
        except (OSError, ValueError) as e:
            print(f"    [订阅号] 合集缓存读取失败：{e}", file=sys.stderr)
    return {}


def updates(path: Path | None, accounts: dict[str, str], links: list[str],
            min_ts: int | None, download) -> list[tuple[str, str, int, str]]:
    """从近期文章发现合集。按账号缓存，原消息滚出 RSS 窗口后仍继续更新。"""
    if not accounts:
        return []
    cache = _load(path)
    now = int(time.time())
    probes = {}
    for link in links:
        article = public_article(link)
        if not article or article[0] not in accounts:
            continue
        biz, key, url = article
        entry = cache.setdefault(biz, {"albums": {}, "articles": {}})
        if key not in entry["articles"]:
            probes.setdefault(biz, (biz, key, url))

    def probe(job):
        _, _, url = job
        try:
            return _discover(download(url, timeout=8))
        except Exception as e:
            print(f"    [订阅号] 合集识别失败：{e}", file=sys.stderr)
            return None

    def poll(job):
        biz, aid = job
        query = urlencode({"action": "getalbum", "__biz": biz, "album_id": aid,
                           "count": 20, "f": "json"})
        try:
            page = download("https://mp.weixin.qq.com/mp/appmsgalbum?" + query, timeout=8)
            return list(_articles(page, biz))
        except Exception as e:
            print(f"    [订阅号] 合集 {aid} 暂不可用：{e}", file=sys.stderr)
            return None

    result = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        # 首次启动也不重复下载整周的正文。每轮每号最多一篇，总计最多四篇。
        seeds = list(probes.values())[:4]
        for (biz, key, _), ids in zip(seeds, pool.map(probe, seeds)):
            if ids is None:
                continue
            entry = cache[biz]
            entry["articles"][key] = ids
            for aid in ids:
                entry["albums"].setdefault(aid, 0)

        jobs = []
        for biz in accounts:
            entry = cache.get(biz, {})
            for aid, checked in entry.get("albums", {}).items():
                latest = entry.get("latest", {}).get(aid, 0)
                # 最近一周没更新的合集降频，避免每半小时检查全部历史专题。
                interval = 1200 if now - latest < 7 * 86400 else 6 * 3600
                if now - checked >= interval:
                    jobs.append((biz, aid))
        for (biz, aid), rows in zip(jobs, pool.map(poll, jobs)):
            if rows is None:
                continue
            entry = cache[biz]
            entry["albums"][aid] = now
            entry.setdefault("latest", {})[aid] = max((r[2] for r in rows), default=0)
            for title, link, ts, key in rows:
                if min_ts is None or ts >= min_ts:
                    # 消息库迟到时，无需再下载同一篇文章来识别合集。
                    entry["articles"].setdefault(key, [aid])
                    result.append((title, link, ts, accounts[biz]))

    if path and (seeds or jobs):
        for entry in cache.values():
            entry["articles"] = dict(list(entry["articles"].items())[-300:])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError as e:
            print(f"    [订阅号] 合集缓存写入失败：{e}", file=sys.stderr)
    return result
