"""离线汇总已配置源的输出、状态和归档，不读取文章正文供展示或扫描整份归档。"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from xml.parsers import expat

from .archive import Archive, human_size
from .config import Config, FeedConfig
from .store import Store
from .websub import live_digests


class _ChannelStats:
    """流式统计内置 RSS 的直接子项。只接收 guid 的文本，避免构造整棵全文树。"""

    def __init__(self):
        self.tags = []
        self.seen = set()
        self.items = self.missing = self.duplicates = 0
        self.has_channel = False
        self.parser = expat.ParserCreate(namespace_separator="}")

    @staticmethod
    def _reject_doctype(*_):
        raise ValueError("不支持带文档类型声明的 RSS")

    def _start(self, name, _attrs):
        if self.tags == ["rss", "channel", "item", "guid"]:
            raise ValueError("RSS guid 包含子元素")
        self.tags.append(name)
        if name == "channel" and self.tags == ["rss", "channel"]:
            if self.has_channel:
                raise ValueError("RSS 有多个 channel")
            self.has_channel = True
        elif name == "item" and self.tags == ["rss", "channel", "item"]:
            self.items += 1
            self.guid = None
        elif name == "guid" and self.tags == ["rss", "channel", "item", "guid"]:
            if self.guid is not None:
                raise ValueError("RSS 同一条目有多个 guid")
            self.guid = []
            self.parser.CharacterDataHandler = self.guid.append

    def _end(self, name):
        if name == "guid":
            self.parser.CharacterDataHandler = None
        elif name == "item" and self.tags == ["rss", "channel", "item"]:
            guid = "".join(self.guid or ()).strip()
            if not guid:
                self.missing += 1
            elif guid in self.seen:
                self.duplicates += 1
            else:
                self.seen.add(guid)
        self.tags.pop()

    def read(self, stream, checksum):
        self.parser.StartDoctypeDeclHandler = self._reject_doctype
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        try:
            while block := stream.read(128 * 1024):
                if checksum is not None:
                    checksum.update(block)
                self.parser.Parse(block, False)
            self.parser.Parse(b"", True)
        finally:
            self.parser = None  # 立即释放解析器与绑定回调的循环引用。
        if not self.has_channel:
            raise ValueError("缺少 RSS channel")


def _output(path: Path, check_digest: bool) -> dict:
    checksum = hashlib.sha256() if check_digest else None
    channel = _ChannelStats()
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        channel.read(stream, checksum)
    return {
        "items": channel.items,
        "missing_guids": channel.missing,
        "duplicate_guids": channel.duplicates,
        "bytes": info.st_size,
        "modified": datetime.fromtimestamp(info.st_mtime).astimezone().isoformat(timespec="seconds"),
        "digest": checksum.hexdigest() if checksum is not None else None,
    }


def _source(cfg: Config, source: FeedConfig, live: dict | None) -> dict:
    errors = []
    topic = f"{cfg.base_url}/{quote(source.filename)}"
    output = state = archive = None
    try:
        output = _output(cfg.output_dir / source.filename, live is not None and topic in live)
    except FileNotFoundError:
        pass
    except (expat.ExpatError, ValueError, OSError, LookupError, OverflowError) as exc:
        errors.append(f"RSS 读取失败（{type(exc).__name__}）")
    else:
        if output["missing_guids"] or output["duplicate_guids"]:
            errors.append("RSS 存在缺失或重复的 guid")

    path = cfg.state_dir / f"{source.id}.json"
    try:
        timestamp = path.stat().st_mtime
        items = Store(path).load()
        state = {
            "items": len(items),
            "fulltext": sum(bool(i.extra.get("content_locked")) for i in items),
            "held": sum(bool(i.extra.get("held")) for i in items),
            "pending_scans": sum(i.pending_scans for i in items),
            "unreported": sum(bool(i.extra.get("rss_unreported")) for i in items),
            "modified": datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds"),
        }
    except FileNotFoundError:
        pass
    except (ValueError, OSError) as exc:
        errors.append(f"状态读取失败（{type(exc).__name__}）")
    if not errors and (state is None) != (output is None):
        errors.append("缺少源状态" if state is None else "缺少 RSS 输出")

    archive_enabled = cfg.archive if source.archive is None else source.archive
    if archive_enabled:
        try:
            archive = Archive(cfg.archive_dir, source.id).summary()
        except OSError:
            errors.append("无法读取归档目录")

    pending = cfg.state_dir / ".pending"
    if not (source.hub_url or cfg.hub_url):
        delivery = "未启用"
    elif live is None:
        errors.append("本地 Hub 状态暂不可读")
        delivery = "状态不可读"
    elif topic in live and output and live[topic] == output["digest"]:
        delivery = "已确认"
    elif (pending / f"{source.id}.websub").exists():
        delivery = "待确认"
    elif topic in live:
        delivery = "摘要不符"
    else:
        delivery = "无本地订阅"
    if output:
        output.pop("digest")
    return {
        "id": source.id, "type": source.type, "file": source.filename,
        "output": output, "state": state, "archive": archive,
        "pending_archive": (pending / f"{source.id}.archive.json").exists(),
        "delivery": delivery, "errors": errors,
    }


def show_status(cfg: Config, only: list[str], *, as_json: bool = False) -> int:
    """按配置定位实际目录。只报告数量和时间，避免输出带身份信息的内容和回调地址。"""
    try:
        live = live_digests(cfg.state_dir / "hub.json", strict=True)
    except ValueError:
        live = None
    rows = [_source(cfg, source, live) for source in cfg.enabled_feeds(only)]
    if as_json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
    else:
        print("== 启用源（时间为 RSS 上次变化时间）==")
        for row in rows:
            output, state, archive = row["output"], row["state"], row["archive"]
            if output:
                when = output["modified"][5:16].replace("T", " ")
                rss = f"{output['items']:>4} 条  {when}  {human_size(output['bytes']):>9}"
            else:
                rss = "尚无可读的 RSS"
            state_msg = f"状态 {state['items']} 条" if state else "暂无状态"
            if state and state["fulltext"]:
                state_msg += f"（全文 {state['fulltext']}）"
            if state and state["held"]:
                state_msg += f" 待发 {state['held']}"
            if state and state["pending_scans"]:
                state_msg += f" 待补分页 {state['pending_scans']} 处"
            if state and state["unreported"]:
                state_msg += f" 待重新发布 {state['unreported']} 条"
            archived = human_size(archive["bytes"]) if archive else "关闭或不可读"
            if row["pending_archive"]:
                archived += "（待补写）"
            print(f"  {row['file']:<28} {rss}  {state_msg}  归档 {archived}  WebSub {row['delivery']}")
            for problem in row["errors"]:
                print(f"    [{row['id']}] {problem}")
        print(f"共 {len(rows)} 个源。归档条数和时间范围可用 --archive-stats 查看。")
    return int(any(row["errors"] for row in rows))
