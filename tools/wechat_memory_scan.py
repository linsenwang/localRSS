#!/usr/bin/env python3
"""从微信主进程内存里提取当前订阅号信息流（bizmsgresortv2h5 响应）。

新版微信把订阅号推送留在了内存里的信息流缓存中，不写 biz_message 库；
这里扫描 WeChat 进程可读可写内存里的文章 JSON 和图文 XML，把标题、链接、
来源公众号、发布时间写到缓存文件，供 wechat_mp provider 补漏。

优先用 tools/wechat_memory_reader.c 编译出的 helper（task_for_pid +
mach_vm_read_overwrite，约 1 秒，不暂停微信）；helper 不可用时退回 lldb
附加扫描（约 10 秒，期间微信会暂停响应）。直接用 python3 运行时会自动
切到 /usr/bin/python3 并设置 lldb 的 PYTHONPATH。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

REPO = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO / "state" / "wechat-mp.memory.json"
CHUNK_SIZE = 8 * 1024 * 1024
MAX_OBJECT = 128 * 1024
MSG_START, MSG_END = b"<msg>", b"</msg>"
HEADER = re.compile(rb'\{\s*(\\?)"AppMsgId\1"\s*:')
BATCH_HEADER = re.compile(rb'\{\s*(\\?)"BaseInfo\1"\s*:\s*\{\s*\1"AppMsgId\1"\s*:')
DECODER = json.JSONDecoder()
HELPER_SRC = REPO / "tools" / "wechat_memory_reader.c"
HELPER_ENT = REPO / "tools" / "wechat_memory_reader.entitlements"
HELPER_BIN = REPO / "tools" / "wechat_memory_reader"
FRAME = struct.Struct("<II")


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


def _json_text(raw: bytes, escaped: bool) -> str:
    text = raw.decode("utf-8", "replace")
    # 有的对象嵌在 JSON 字符串里。交给标准库解外层转义，保留标题中的
    # 引号、反斜杠和 Unicode 代理对。片段末尾可能还有数组或其它字段。
    if escaped:
        text, _ = DECODER.raw_decode('"' + text + '"')
    return text


def _record(raw: bytes) -> dict | None:
    header = HEADER.match(raw)
    if not header:
        return None
    text = _json_text(raw, bool(header[1]))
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


def _xml_records(raw: bytes):
    """信息流 JSON 可能只有头条或已被清理。检查同一公众号的单篇及多图文消息。"""
    root = ET.fromstring(raw)
    source = root.findtext("fromusername")
    reader = root.find("appmsg/mmreader")
    if not source or reader is None or reader.findtext("publisher/username") != source:
        return
    items = reader.findall("category/item")
    head = _article(root.findtext("appmsg/url"))
    if not head:
        return
    for item in items:
        article = _article(item.findtext("url"))
        if not article or article[:2] != head[:2]:
            continue
        if len(items) == 1 and article[2] != head[2]:
            continue
        yield {
            "url": article[3], "title": item.findtext("title"),
            "source": source, "show": reader.findtext("category/name") or "",
            "datetime": item.findtext("pub_time"), "appmsgid": head[1],
            "json": False,
        }


def _batch_records(raw: bytes, escaped: bool):
    """只补同批多图文。DetailInfo 也可能是多次独立发布的头条集合。"""
    data, _ = DECODER.raw_decode(_json_text(raw, escaped))
    base = data["BaseInfo"]
    items = data.get("DetailInfo")
    if not isinstance(items, list) or len(items) < 2:
        return
    mid = int(base["AppMsgId"])
    biz = None
    batch = []
    for index, item in enumerate(items, 1):
        if not isinstance(item, dict) or item.get("is_private"):
            continue
        article = _article(item.get("ContentUrl"))
        if not article or article[1] != mid:
            continue
        idx = dict(parse_qsl(urlsplit(article[3]).query)).get("idx")
        if idx != str(index) or item.get("ItemIndex") != index:
            continue
        if index == 1:
            biz = article[0]
        elif article[0] != biz:
            continue
        # 完整 JSON 的公开链接由 provider 再按 __biz 核对关注列表。
        batch.append({
            "url": article[3], "title": item.get("Title"),
            "source": "", "show": "", "json": True, "appmsgid": mid,
            "datetime": item.get("send_time") or base.get("CreateTime"),
        })
    if len(batch) >= 2:
        yield from batch


def _fragments(buf: bytes, stop: int):
    """只采集起点在 stop 前的候选，保留跨块对象所需的后续字节。"""
    # 与 JSON 一样，起点在 stop 前就处理，允许标签本身跨过 stop。
    pos = 0
    while pos < stop:
        start = buf.find(MSG_START, pos, stop + len(MSG_START) - 1)
        if start < 0:
            break
        pos = start + len(MSG_START)
        end = buf.find(MSG_END, pos, start + MAX_OBJECT)
        if (end >= 0 and buf.find(b"<mmreader>", pos, end) >= 0
                and buf.find(b"\0", pos, end) < 0):
            yield buf[start:end + len(MSG_END)]

    # 绝大多数块没有文章。两种格式共用一次字节查找，只在命中处检查对象头。
    pos = 0
    start = None
    while pos < stop or start is not None:
        marker = buf.find(b"AppMsgId", pos)
        if marker < 0:
            break
        brace = buf.rfind(b"{", pos, marker)
        # 只截取内层 BaseInfo 会丢掉后面的 DetailInfo，必须从外层起点跨块保留。
        if brace >= 0:
            outer = buf.rfind(b"{", max(pos, brace - 128), brace)
            if outer >= 0 and BATCH_HEADER.match(buf, outer):
                brace = outer
            elif not HEADER.match(buf, brace):
                brace = -1
        pos = marker + len(b"AppMsgId")
        if brace < 0:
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


def _helper_binary() -> Path | None:
    """返回可用的内存读取 helper；源码变了或还没编译时就地编译并签名。"""
    try:
        fresh = HELPER_BIN.is_file() and HELPER_BIN.stat().st_mtime >= max(
            HELPER_SRC.stat().st_mtime, HELPER_ENT.stat().st_mtime
        )
    except OSError:
        return None
    if fresh:
        return HELPER_BIN
    tmp = HELPER_BIN.with_name(f"{HELPER_BIN.name}.{os.getpid()}.tmp")
    try:
        subprocess.run(
            ["/usr/bin/clang", "-O2", "-Wall", "-Wextra", "-o", str(tmp), str(HELPER_SRC)],
            check=True, capture_output=True, text=True,
        )
        subprocess.run(
            ["/usr/bin/codesign", "--force", "--sign", "-",
             "--entitlements", str(HELPER_ENT), str(tmp)],
            check=True, capture_output=True, text=True,
        )
        os.chmod(tmp, 0o755)
        tmp.replace(HELPER_BIN)
        return HELPER_BIN
    except (OSError, subprocess.CalledProcessError):
        tmp.unlink(missing_ok=True)
        return None


def _frames(stream):
    while True:
        head = stream.read(FRAME.size)
        if len(head) < FRAME.size:
            return
        tag, size = FRAME.unpack(head)
        if tag == 1:
            data = stream.read(size)
            if len(data) < size:
                return
            yield tag, data
        else:
            yield tag, size


def _read_fragments_stream(stream):
    """把 helper 的帧流还原成候选片段，分块和空洞语义与 _read_fragments 一致。"""
    carry = b""
    remaining = 0
    for tag, payload in _frames(stream):
        if tag == 0:
            carry = b""
            remaining = payload
        elif tag == 2:
            yield from _fragments(carry, len(carry))
            carry = b""
            remaining -= payload
        else:
            buf = carry + payload
            remaining -= len(payload)
            stop = len(buf) if remaining <= 0 else max(0, len(buf) - MAX_OBJECT)
            yield from _fragments(buf, stop)
            carry = buf[stop:]
    if carry:
        yield from _fragments(carry, len(carry))


def _capture_helper(pid: int, max_region_mb: int) -> tuple[list[bytes], float] | None:
    helper = _helper_binary()
    if helper is None:
        return None
    try:
        proc = subprocess.Popen(
            [str(helper), str(pid), str(max_region_mb)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError:
        return None
    t0 = time.monotonic()
    try:
        fragments = list(dict.fromkeys(
            raw for raw in _read_fragments_stream(proc.stdout) if raw
        ))
        stderr = proc.stderr.read().decode("utf-8", "replace").strip()
        rc = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        for pipe in (proc.stdout, proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass
    elapsed = time.monotonic() - t0
    if rc != 0:
        reason = stderr.splitlines()[-1] if stderr else f"退出码 {rc}"
        print(f"[微信内存] 内存读取 helper 失败：{reason}，改用 lldb", file=sys.stderr)
        return None
    return fragments, elapsed


def _records(fragments: list[bytes]):
    for raw in fragments:
        try:
            if raw.startswith(MSG_START):
                yield from _xml_records(raw)
            elif batch := BATCH_HEADER.match(raw):
                yield from _batch_records(raw, bool(batch[1]))
            else:
                rec = _record(raw)
                if rec:
                    yield rec
        except (ET.ParseError, ValueError, TypeError, OverflowError, RecursionError):
            continue


def _articles(fragments: list[bytes], days: float) -> list[dict]:
    now = time.time()
    min_ts = now - days * 86400 if days > 0 else 0
    candidates: dict[str, tuple[tuple, dict]] = {}
    for rec in _records(fragments):
        try:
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

    t0 = time.monotonic()
    captured = _capture_helper(pid, args.max_region_mb)
    if captured is not None:
        fragments, read_elapsed = captured
        mode = f"读取 {read_elapsed:.2f}s，不暂停微信"
    else:
        lldb = _ensure_lldb()
        debugger = lldb.SBDebugger.Create()
        debugger.SetAsync(False)
        target = debugger.CreateTarget("")
        error = lldb.SBError()
        attach_at = time.monotonic()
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
        mode = f"附加 {time.monotonic() - attach_at:.2f}s"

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
    print(f"[微信内存] 扫描 {pid} 用时 {time.monotonic() - t0:.2f}s（{mode}），"
          f"{len(items)} 篇 -> {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
