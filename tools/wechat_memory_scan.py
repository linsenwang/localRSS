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
from urllib.parse import parse_qsl, urlsplit

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / "state" / "wechat-mp.memory.json"
NORMAL_RE = re.compile(rb"\{\s*\"AppMsgId\"\s*:")
ESCAPED_RE = re.compile(rb"\{\\\"AppMsgId\\\"\s*:")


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


def _parse_normal(buf: bytes, start: int) -> bytes | None:
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(buf)):
        c = buf[i]
        if in_str:
            if esc:
                esc = False
            elif c == 0x5C:
                esc = True
            elif c == 0x22:
                in_str = False
        elif c == 0x22:
            in_str = True
        elif c == 0x7B:
            depth += 1
        elif c == 0x7D:
            depth -= 1
            if depth == 0:
                return buf[start:i + 1]
    return None


def _parse_escaped(buf: bytes, start: int) -> bytes | None:
    out = bytearray()
    depth = 0
    in_str = False
    i = start
    n = len(buf)
    while i < n and i - start <= 100000:
        c = buf[i]
        if c == 0x5C and i + 1 < n:
            nxt = buf[i + 1]
            if nxt in (0x22, 0x5C, 0x2F):
                ch = nxt
                i += 2
            elif nxt == 0x6E:
                ch = 0x0A
                i += 2
            elif nxt == 0x72:
                ch = 0x0D
                i += 2
            elif nxt == 0x74:
                ch = 0x09
                i += 2
            elif nxt == 0x75 and i + 5 < n:
                try:
                    out.extend(chr(int(buf[i + 2:i + 6], 16)).encode("utf-8"))
                    i += 6
                    continue
                except ValueError:
                    ch = nxt
                    i += 2
            else:
                ch = nxt
                i += 2
            out.append(ch)
            if in_str:
                if ch == 0x22:
                    in_str = False
            else:
                if ch == 0x22:
                    in_str = True
                elif ch == 0x7B:
                    depth += 1
                elif ch == 0x7D:
                    depth -= 1
                    if depth == 0:
                        return bytes(out)
            continue
        out.append(c)
        i += 1
        if in_str:
            if c == 0x22:
                in_str = False
        else:
            if c == 0x22:
                in_str = True
            elif c == 0x7B:
                depth += 1
            elif c == 0x7D:
                depth -= 1
                if depth == 0:
                    return bytes(out)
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


def _record_from_text(text: str, json_ok: bool) -> dict | None:
    if json_ok:
        try:
            data = json.loads(text)
        except ValueError:
            json_ok = False
        else:
            detail = data.get("detailInfo") or {}
            return {
                "url": detail.get("ContentUrl") or data.get("ContentUrl") or "",
                "title": detail.get("Title") or data.get("Title") or "",
                "source": data.get("sourceUsername") or data.get("userName") or "",
                "show": data.get("showName") or "",
                "datetime": data.get("DateTime") or 0,
                "appmsgid": data.get("AppMsgId") or 0,
                "json": True,
            }
    return {
        "url": _field(text, "ContentUrl") or "",
        "title": _field(text, "Title") or "",
        "source": _field(text, "sourceUsername") or "",
        "show": _field(text, "showName") or "",
        "datetime": _field(text, "DateTime") or 0,
        "appmsgid": _field(text, "AppMsgId") or 0,
        "json": False,
    }


def _article(url: str) -> tuple[str, int, str] | None:
    """返回 (__biz, mid, 规范化的文章标识)；不是有效的公众号图文链接则 None。"""
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    if not url.isascii() or any(ord(c) < 33 or ord(c) > 126 for c in url):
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
    if not biz.isprintable() or not mid.isdigit() or not idx.isdigit():
        return None
    return biz, int(mid), f"{biz}\0{mid}\0{idx}\0{sn}"


def _clean_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title or "").strip()
    if (not title or len(title) > 200
            or any(ord(c) < 32 for c in title) or "\ufffd" in title):
        return ""
    return title


def parse_memory(process, lldb, max_region_mb: int, days: float) -> list[dict]:
    info = lldb.SBMemoryRegionInfo()
    addr = 0
    regions = []
    while True:
        err = process.GetMemoryRegionInfo(addr, info)
        if err.Fail():
            break
        base = info.GetRegionBase()
        end = info.GetRegionEnd()
        if end <= base:
            break
        if info.IsReadable() and info.IsWritable():
            size = end - base
            limit = 512 * 1024 * 1024
            if 0 < size < limit and (max_region_mb <= 0 or size <= max_region_mb * 1024 * 1024):
                regions.append((base, size))
        addr = end
        if addr >= 0x0000FFFFFFFFFF00:
            break

    now = time.time()
    min_ts = now - days * 86400 if days > 0 else 0
    candidates: dict[str, tuple[tuple, dict]] = {}
    chunk = 8 * 1024 * 1024
    overlap = 128 * 1024
    read_error = lldb.SBError()
    total = 0

    def consider(raw: bytes, json_ok: bool):
        nonlocal total
        rec = _record_from_text(raw.decode("utf-8", "replace"), json_ok)
        if rec is None:
            return
        article = _article(rec["url"])
        if article is None:
            return
        biz, mid, key = article
        title = _clean_title(rec["title"])
        if not title:
            return
        ts = int(rec["datetime"] or 0)
        if not 0 < ts <= now + 3600 or (min_ts and ts < min_ts):
            return
        appmsgid = int(rec["appmsgid"] or 0)
        if appmsgid and appmsgid != mid:
            return
        source = rec["source"] if isinstance(rec["source"], str) else ""
        if source and not source.startswith("gh_"):
            return
        if not rec["json"] and not source:
            return
        rec.update({"title": title, "datetime": ts, "appmsgid": appmsgid,
                    "source": source, "biz": biz, "mid": mid})
        rank = (bool(rec["json"]), bool(source), bool(rec["show"]))
        old = candidates.get(key)
        if old is None or rank > old[0]:
            candidates[key] = (rank, rec)

    for base, size in regions:
        offset = 0
        carry = b""
        while offset < size:
            n = min(chunk, size - offset)
            data = process.ReadMemory(base + offset, n, read_error)
            offset += n
            total += n
            if not read_error.Success() or not data:
                carry = b""
                continue
            buf = carry + data
            for m in NORMAL_RE.finditer(buf):
                seg = _parse_normal(buf, m.start())
                if seg:
                    consider(seg, True)
            for m in ESCAPED_RE.finditer(buf):
                seg = _parse_escaped(buf, m.start())
                if seg:
                    consider(seg, True)
            carry = buf[-overlap:] if len(buf) > overlap else buf

    return [rec for _, rec in candidates.values()]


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

    lldb = _ensure_lldb()
    pid = args.pid or _wechat_pid()
    if not pid:
        print("[微信内存] WeChat 没有运行，跳过", file=sys.stderr)
        return 0

    debugger = lldb.SBDebugger.Create()
    debugger.SetAsync(False)
    target = debugger.CreateTarget("")
    error = lldb.SBError()
    t0 = time.time()
    process = target.AttachToProcessWithID(debugger.GetListener(), pid, error)
    if not error.Success():
        print(f"[微信内存] 无法附加到 WeChat({pid})：{error.GetCString()}", file=sys.stderr)
        return 1
    try:
        items = parse_memory(process, lldb, args.max_region_mb, args.days)
    finally:
        process.Detach()

    items.sort(key=lambda r: r["datetime"], reverse=True)
    out = Path(args.out).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "scanned_at": int(time.time()),
        "pid": pid,
        "items": [{k: r[k] for k in ("url", "title", "source", "show", "datetime",
                                     "appmsgid", "biz", "mid", "json")} for r in items],
    }
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out)
    print(f"[微信内存] 扫描 {pid} 用时 {time.time() - t0:.1f}s，"
          f"{len(items)} 篇 -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
