#!/usr/bin/env python3
"""从微信主进程内存里提取当前订阅号信息流（bizmsgresortv2h5 响应）。

新版微信把订阅号推送留在了内存里的信息流缓存中，不写 biz_message 库；
这里用 lldb 附加到 WeChat 进程，扫描可读可写内存里的文章 JSON 对象，
把标题、链接、来源公众号、发布时间写到缓存文件，供 wechat_mp provider 补漏。

需要 lldb（Xcode 自带）和 /usr/bin/python3（lldb 的 Python 模块版本）。
直接用 python3 运行时会自动切到 /usr/bin/python3 并设置 PYTHONPATH。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / "state" / "wechat-mp.memory.json"
CHUNK_SIZE = 8 * 1024 * 1024
MAX_OBJECT = 128 * 1024
HEADER = re.compile(rb'\{\s*(\\?)"AppMsgId\1"\s*:')
DECODER = json.JSONDecoder()


def _ensure_lldb():
    try:
        import lldb
        return lldb
    except ImportError:
        pass
    if os.environ.get("LOCALRSS_MEMORY_REEXEC") == "1":
        raise SystemExit("无法导入 lldb（需要 Xcode 自带的 lldb Python 模块）")
    probe = subprocess.run(["/usr/bin/lldb", "-P"], capture_output=True, text=True)
    pythonpath = probe.stdout.strip()
    if probe.returncode != 0 or not pythonpath:
        raise SystemExit(f"lldb -P 失败：{probe.stderr.strip() or 'lldb 不可用'}")
    env = os.environ.copy()
    env["PYTHONPATH"] = pythonpath + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["LOCALRSS_MEMORY_REEXEC"] = "1"
    os.execve("/usr/bin/python3", ["/usr/bin/python3", str(Path(__file__).resolve()), *sys.argv[1:]], env)


def _balanced_object(text: str) -> str | None:
    """只给非标准 JSON 兜底。字符串里的括号和转义引号不参与配平。"""
    depth = 0
    in_str = False
    esc = False
    for i, c in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return text[:i + 1]
    return None


def _field(text: str, name: str):
    m = re.search(r'"%s"\s*:\s*"((?:[^"\\]|\\.)*)"' % name, text)
    if m:
        try:
            return json.loads('"' + m.group(1) + '"')
        except ValueError:
            return m.group(1)
    m = re.search(r'"%s"\s*:\s*(-?\d+)' % name, text)
    return int(m.group(1)) if m else None


def _record(raw: bytes) -> dict | None:
    text = raw.decode("utf-8", "replace")
    # 有的对象嵌在 JSON 字符串里。交给标准库解外层转义，保留标题中的
    # 引号、反斜杠和 Unicode 代理对。片段末尾可能还有数组或其它字段。
    header = HEADER.match(raw)
    if not header:
        return None
    if header[1]:
        text, _ = DECODER.raw_decode('"' + text + '"')
    try:
        data, _ = DECODER.raw_decode(text)
    except json.JSONDecodeError:
        # 仅在完整 JSON 损坏时逐字节配平大括号，不从截断对象拼凑字段。
        text = _balanced_object(text)
        if not text:
            return None
        return {
            "url": _field(text, "ContentUrl"),
            "title": _field(text, "Title"),
            "source": _field(text, "sourceUsername") or "",
            "show": _field(text, "showName") or "",
            "datetime": _field(text, "DateTime"),
            "appmsgid": _field(text, "AppMsgId") or 0,
            "json": False,
        }
    detail = data.get("detailInfo")
    if not isinstance(detail, dict):
        detail = {}
    return {
        "url": detail.get("ContentUrl") or data.get("ContentUrl"),
        "title": detail.get("Title") or data.get("Title"),
        "source": data.get("sourceUsername") or data.get("userName") or "",
        "show": data.get("showName") or "",
        "datetime": data.get("DateTime"),
        "appmsgid": data.get("AppMsgId") or 0,
        "json": True,
    }


def _article(url: str) -> tuple[str, int, str, str] | None:
    """返回 (__biz, mid, 规范化的文章标识, 公开链接)；不是有效的公众号图文链接则 None。"""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    if not url.isascii() or not url.isprintable() or " " in url:
        return None
    url = url.split("#", 1)[0]
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.netloc.lower() != "mp.weixin.qq.com" or parts.path != "/s":
        return None
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if not all(query.get(k) for k in ("__biz", "mid", "idx", "sn")):
        return None
    biz, mid, idx, sn = query["__biz"], query["mid"], query["idx"], query["sn"]
    if not biz.isprintable() or not mid.isdecimal() or not idx.isdecimal():
        return None
    # 与 provider 的 public_article 保持一致，缓存中也不落会话、设备参数。
    params = {k: query[k] for k in ("__biz", "mid", "idx", "sn", "chksm") if k in query}
    link = "https://mp.weixin.qq.com/s?" + urlencode(params, safe="=")
    return biz, int(mid), f"{biz}\0{mid}\0{idx}\0{sn}", link


def _clean_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title).strip()
    if (not title or len(title) > 200
            or any(ord(c) < 32 for c in title) or "\ufffd" in title):
        return ""
    return title


def _fragments(buf: bytes, stop: int):
    """只采集起点在 stop 前的候选，保留跨块对象所需的后续字节。"""
    # 绝大多数块没有文章。两种格式共用一次字节查找，只在命中处检查对象头。
    pos = 0
    start = None
    while pos < stop or start is not None:
        marker = buf.find(b"AppMsgId", pos)
        if marker < 0:
            break
        brace = buf.rfind(b"{", pos, marker)
        pos = marker + len(b"AppMsgId")
        if brace < 0 or not HEADER.match(buf, brace):
            continue
        if start is not None:
            # detailInfo 自己也可能以 AppMsgId 开头，不能在嵌套对象前截断外层。
            prev = brace - 1
            while prev > start and buf[prev] in b" \t\n\r":
                prev -= 1
            nested = buf[prev] in b":["
            yield _clip(buf, start, len(buf) if nested else brace)
        if brace >= stop:
            return
        start = brace
    if start is not None:
        yield _clip(buf, start, len(buf))


def _clip(buf: bytes, start: int, end: int) -> bytes:
    end = min(end, start + MAX_OBJECT)
    nul = buf.find(b"\0", start, end)
    if nul >= 0:
        end = nul
    # 排除对象之后的非 JSON 字节，避免它们干扰外层字符串解码。
    last = buf.rfind(b"}", start, end)
    return buf[start:last + 1] if last >= 0 else b""


def _read_fragments(process, lldb, max_region_mb: int):
    """附加期间只定位并暂存候选片段，不解析文章，也不保存整块内存。"""
    regions = process.GetMemoryRegions()
    info = lldb.SBMemoryRegionInfo()
    error = lldb.SBError()
    limit = max_region_mb * 1024 * 1024
    read_any = False
    for i in range(regions.GetSize()):
        if not regions.GetMemoryRegionAtIndex(i, info):
            continue
        if not info.IsReadable() or not info.IsWritable():
            continue
        addr, end = info.GetRegionBase(), info.GetRegionEnd()
        size = end - addr
        if not 0 < size < 512 * 1024 * 1024 or (limit > 0 and size > limit):
            continue
        carry = b""
        while addr < end:
            n = min(CHUNK_SIZE, end - addr)
            data = process.ReadMemory(addr, n, error)
            if not data or not error.Success():
                # 不能把空洞两侧的数据拼成同一个对象。
                yield from _fragments(carry, len(carry))
                carry = b""
                addr += n
                continue
            read_any = True
            addr += len(data)
            buf = carry + data
            # 尾部留到下一块再处理，跨块的标记和对象只匹配一次。
            stop = len(buf) if addr == end else max(0, len(buf) - MAX_OBJECT)
            yield from _fragments(buf, stop)
            carry = buf[stop:]
    if not read_any:
        raise RuntimeError("没有读到可扫描的内存，保留原缓存")


def _capture(process, lldb, max_region_mb: int) -> list[bytes]:
    # 相同的完整副本只存一份，保留首次出现的顺序。
    fragments = _read_fragments(process, lldb, max_region_mb)
    return list(dict.fromkeys(raw for raw in fragments if raw))


def _articles(fragments: list[bytes], days: float) -> list[dict]:
    now = time.time()
    min_ts = now - days * 86400 if days > 0 else 0
    candidates: dict[str, tuple[tuple, dict]] = {}
    for raw in fragments:
        try:
            rec = _record(raw)
            if not rec:
                continue
            ts = int(rec["datetime"])
            if not 0 < ts <= now + 3600 or ts < min_ts:
                continue
            appmsgid = int(rec["appmsgid"])
            article = _article(rec["url"])
            if not article:
                continue
            biz, mid, key, link = article
            if appmsgid and appmsgid != mid:
                continue
            if not all(isinstance(rec[k], str) for k in ("title", "source", "show")):
                continue
            title = _clean_title(rec["title"])
            source = rec["source"]
            if not title or (source and not source.startswith("gh_")):
                continue
            if not rec["json"] and not source:
                continue
            # 孤立代理字符会使整个缓存写入失败。
            (title + source + rec["show"]).encode("utf-8")
        except (ValueError, TypeError, OverflowError, RecursionError):
            continue
        rec.update(title=title, url=link, datetime=ts, appmsgid=appmsgid, biz=biz, mid=mid)
        rank = (rec["json"], bool(source), bool(rec["show"]))
        old = candidates.get(key)
        if old is None or rank > old[0]:
            candidates[key] = (rank, rec)
    return sorted((rec for _, rec in candidates.values()), key=lambda r: r["datetime"], reverse=True)


def _wechat_pid() -> int | None:
    r = subprocess.run(["pgrep", "-x", "WeChat"], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if line.strip().isdigit():
            return int(line.strip())
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--pid", type=int)
    parser.add_argument("--max-region-mb", type=int, default=16)
    parser.add_argument("--days", type=float, default=14,
                        help="只保留最近这么多天的文章，0 表示不过滤")
    args = parser.parse_args()

    pid = args.pid or _wechat_pid()
    if not pid:
        print("[微信内存] WeChat 没有运行，跳过", file=sys.stderr)
        return 0

    lldb = _ensure_lldb()
    debugger = lldb.SBDebugger.Create()
    debugger.SetAsync(False)
    target = debugger.CreateTarget("")
    error = lldb.SBError()
    t0 = time.monotonic()
    process = target.AttachToProcessWithID(debugger.GetListener(), pid, error)
    if not error.Success():
        print(f"[微信内存] 无法附加到 WeChat({pid})：{error.GetCString()}", file=sys.stderr)
        return 1
    try:
        fragments = _capture(process, lldb, args.max_region_mb)
    except RuntimeError as e:
        print(f"[微信内存] {e}", file=sys.stderr)
        return 1
    finally:
        process.Detach()

    paused = time.monotonic() - t0
    items = _articles(fragments, args.days)
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "scanned_at": int(time.time()),
        "pid": pid,
        "items": items,
    }
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out)
    print(f"[微信内存] 扫描 {pid} 用时 {time.monotonic() - t0:.2f}s（附加 {paused:.2f}s），"
          f"{len(items)} 篇 -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
