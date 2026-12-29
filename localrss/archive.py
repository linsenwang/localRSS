"""持续归档：把滚出 RSS 窗口的条目永久留在本地。

`state/<id>.json` 只保留最近 `history` 条 —— 那是给阅读器的 RSS 窗口，条数上限
是它那边的量级。更老的条目本来会在下一次 merge 时被裁掉，内容再也找不回来。
归档把「本轮从 state 里消失的条目」追加进 `archive/<id>.jsonl`，一直留着：
RSS 还是原来那么多条，历史一条不丢。

单个文件涨到 `output.archive_rotate_mb`（默认 100 MB）就压成
`archive/<id>.<时间戳>.jsonl.gz`，可用 `gzip -dc` / `zgrep` 直接读。
进程中断时尚未压完的 .rotating 也能直接读取，下次写入会继续压缩。
"""

from __future__ import annotations

import fcntl
import glob
import gzip
import json
import os
import re
import shutil
import sys
import zlib
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from .atomic import atomic_write_text, file_version
from .models import Item, published_key

#: 一行一条记录：{"archived_at": "...", "item": {...Item.to_dict()...}}
Record = dict
_SEGMENT = re.compile(r"(\d{8}-\d{6})-(\d+)\.jsonl\.gz(?:\.rotating)?")
_RECENT = 64
_INDEX_BYTES = 64 * 1024


def _reverse_lines(stream: BinaryIO) -> Iterator[bytes]:
    """从明文末尾分块向前读，完整拼好跨块的行再解码（中文可能横跨块边界）。"""
    end = stream.seek(0, os.SEEK_END)
    fragments = deque()
    while end:
        size = min(end, 64 * 1024)
        end -= size
        stream.seek(end)
        parts = stream.read(size).split(b"\n")
        if len(parts) > 1:
            fragments.appendleft(parts.pop())
            yield b"".join(fragments)
            fragments.clear()
            yield from reversed(parts[1:])
        fragments.appendleft(parts[0])
    if fragments:
        yield b"".join(fragments)


def _parse_record(line: bytes) -> Record | None:
    try:
        rec = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if isinstance(rec, dict) and Item.valid_record(rec.get("item")):
        return rec
    return None


def _records(source: Path | BinaryIO, *, reverse: bool = False,
             issues: Counter | None = None) -> Iterator[Record]:
    """压缩文件正向流式读取，已打开的明文可从尾部读。坏行不影响同一缓冲区的好行。"""
    try:
        with ExitStack() as stack:
            if isinstance(source, Path):
                lines = stack.enter_context(gzip.open(source, "rb"))
            else:
                lines = _reverse_lines(source) if reverse else source
            for line in lines:
                if (rec := _parse_record(line)) is not None:
                    yield rec
                elif issues is not None and line.strip():
                    issues["invalid_rows"] += 1
    except (OSError, EOFError, zlib.error):
        # 损坏或截断的 gzip 只影响该段，后续文件仍然可用。
        if issues is not None:
            issues["read_errors"] += 1
        return


def _gzip_tail(path: Path, limit: int, predicate, issues: Counter | None = None) -> list[Record]:
    """gzip 必须从头解压。无筛选的小窗口只解析末尾几行，避免逐条反序列化历史。"""
    if predicate is None and limit <= 512:
        try:
            with gzip.open(path, "rb") as stream:
                rows = deque(stream, maxlen=limit)
            parsed = []
            while rows:
                rec = _parse_record(rows.popleft())
                if rec is None:
                    break
                parsed.append(rec)
            else:
                return parsed
        except (OSError, EOFError, zlib.error):
            pass
    # 遇到坏行时从有效记录中取满 limit 条。
    records = (rec for rec in _records(path, issues=issues) if predicate is None or predicate(rec))
    return list(deque(records, maxlen=limit))


class Archive:
    """一个源一份归档：`archive/<feed-id>.jsonl` + 若干个轮转出来的 `.gz`。"""

    def __init__(
        self,
        directory: Path,
        feed_id: str,
        rotate_bytes: int = 100 * 1024 * 1024,
    ):
        self.dir = Path(directory)
        self.feed_id = feed_id
        #: 单个文件超过这么多字节就压缩轮转；<= 0 表示不轮转（一直追加一个文件）
        self.rotate_bytes = max(0, int(rotate_bytes))
        self.live = self.dir / f"{feed_id}.jsonl"
        self.rotating = self.dir / f"{feed_id}.jsonl.rotating"  # 兼容旧版中断留下的明文
        self._lock_path = self.dir / f".{feed_id}.archive.lock"
        self.tail_index = self.dir / f".{feed_id}.tail.json"

    @contextmanager
    def _lock(self, *, write: bool):
        # 每个源的锁都独立于会改名的 live 文件。只读旧归档时不创建任何文件。
        try:
            lock = self._lock_path.open("ab" if write else "rb")
        except FileNotFoundError:
            if write:
                raise
            yield
            return
        with lock:
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield

    # ---------- 写 ----------

    def append(self, items: list[Item], *, dedupe_recent: bool = False) -> int:
        """返回实际写入条数。可选跳过最近已写入的相同版本，压缩失败时保留明文。"""
        if not items:
            return 0
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._lock(write=True):
            recovered = True
            try:
                self._recover()
            except OSError as error:
                recovered = False
                print(f"[{self.feed_id}] 恢复归档压缩失败，继续保存明文：{error}", file=sys.stderr)
            if dedupe_recent:
                items = self._dedupe_recent(items)
                if not items:
                    return 0
            self._append_rows(items)
            try:
                if recovered:
                    self._rotate_if_needed()
            except OSError as error:
                print(f"[{self.feed_id}] 归档已写入，压缩下次重试：{error}", file=sys.stderr)
        return len(items)

    def _dedupe_recent(self, items: list[Item]) -> list[Item]:
        # force 重抓、归档成功后 state 提交失败重跑，都可能让同一批条目再次滚出窗口。
        # 检查与写入共用一个排他锁；仅按 id 分组，完整内容相等时才跳过。
        versions = defaultdict(list)
        candidates = {item.id for item in items}
        with self._sources(locked=True) as sources:
            limit = max(_RECENT, 2 * len(items))
            for rec in self._newest(sources, limit, None, candidates=candidates):
                row = rec["item"]
                if row["id"] in candidates:
                    versions[row["id"]].append(Item.from_dict(row))
        kept = []
        for item in items:
            if item not in versions[item.id]:
                versions[item.id].append(item)
                kept.append(item)
        return kept

    def _append_rows(self, items: list[Item]) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        fd = os.open(self.live, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
        size = None
        try:
            size = os.fstat(fd).st_size
            with os.fdopen(fd, "a+b", closefd=False) as stream:
                # 崩溃时最后一行可能没写完，别让它和下一批的第一条粘在一起。
                if size:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        stream.write(b"\n")
                for item in items:
                    rec = {"archived_at": now, "item": item.to_dict()}
                    stream.write((json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8"))
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            # 磁盘写满时 close 也可能失败。缓冲区关闭后再回滚，避免部分记录被补写。
            if size is not None:
                os.ftruncate(fd, size)
            raise
        finally:
            os.close(fd)

    def _recover(self) -> None:
        if self.rotating.exists():
            ts = datetime.fromtimestamp(self.rotating.stat().st_mtime)
            self._rotate(self.rotating, ts)
        for pending in self._segments(pending_only=True):
            self._finish_rotation(pending)

    def _rotate_if_needed(self) -> Path | None:
        if self.rotate_bytes <= 0 or self.live.stat().st_size < self.rotate_bytes:
            return None
        return self._rotate(self.live, datetime.now())

    def _rotate(self, source: Path, when: datetime) -> Path:
        target = self._rotated_name(when)
        # 把目标文件名带进暂存名。压缩成功但还没删明文时中断，恢复时就能识别同一份。
        pending = target.with_name(target.name + ".rotating")
        os.replace(source, pending)
        self._finish_rotation(pending)
        return target

    def _finish_rotation(self, pending: Path) -> None:
        target = pending.with_suffix("")
        # 两者同时存在说明上一次在发布压缩段后中断。不能只凭文件存在就删明文，
        # 重新从这一段的原始明文原子发布，覆盖截断的 .gz。
        self._compress(pending, target)
        self._index_tail(pending, target)
        pending.unlink()

    def _index_tail(self, pending: Path, target: Path) -> None:
        """只记一个压缩段末尾的 ID。新明文没攒够 64 条时，全新 ID 也无需解压大段。"""
        try:
            ids = []
            with pending.open("rb") as stream:
                for rec in _records(stream, reverse=True):
                    ids.append(rec["item"]["id"])
                    if len(ids) == _RECENT:
                        break
            if len(ids) == _RECENT:
                data = json.dumps({"version": file_version(target.stat()), "ids": ids})
                if len(data) <= _INDEX_BYTES:
                    atomic_write_text(self.tail_index, data, mode=0o600)
        except (OSError, ValueError):
            pass  # 索引可丢弃，不能影响已经写完的归档。

    def _disjoint_tail(self, path: Path, candidates: set[str]) -> bool:
        """索引只用于排除全新 ID。只要可能重叠，就必须读取原记录逐字段核对。"""
        try:
            with self.tail_index.open("rb") as stream:
                data = json.loads(stream.read(_INDEX_BYTES + 1))
            if not isinstance(data, dict) or data.get("version") != list(file_version(path.stat())):
                return False
            ids = data.get("ids")
            return (isinstance(ids, list) and len(ids) == _RECENT
                    and all(isinstance(i, str) and i for i in ids) and candidates.isdisjoint(ids))
        except (OSError, ValueError, RecursionError):
            return False

    def _rotated_name(self, when: datetime) -> Path:
        ts = when.strftime("%Y%m%d-%H%M%S")
        n = 1
        while True:
            target = self.dir / f"{self.feed_id}.{ts}-{n}.jsonl.gz"
            if not target.exists() and not target.with_name(target.name + ".rotating").exists():
                return target
            n += 1

    @staticmethod
    def _compress(src: Path, dst: Path) -> None:
        # 写锁保证每段同一时间只有一个压缩者。临时名对应这一段，崩溃后可定点清理。
        tmp = dst.with_name(dst.name + ".tmp")
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                with src.open("rb") as fin, gzip.GzipFile(
                    filename="", fileobj=stream, mode="wb", compresslevel=6,
                ) as fout:
                    shutil.copyfileobj(fin, fout)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, dst)
        finally:
            tmp.unlink(missing_ok=True)

    # ---------- 读 ----------

    def _segments(self, *, pending_only: bool = False) -> list[Path]:
        suffix = ".rotating" if pending_only else "*"
        pattern = f"{glob.escape(self.feed_id)}.*.jsonl.gz{suffix}"
        segments = {}
        for path in self.dir.glob(pattern):
            # 不能误读带点的其他源（例如 a 和 a.news），同秒第 10 段在第 9 段后面。
            match = _SEGMENT.fullmatch(path.name[len(self.feed_id) + 1:])
            if match:
                order = (match[1], int(match[2]))
                if order not in segments or path.suffix == ".rotating":
                    segments[order] = path
        return [segments[key] for key in sorted(segments)]

    def files(self) -> list[Path]:
        """归档文件，从旧到新，尚未压完的段也可读。"""
        return self._segments() + [p for p in (self.rotating, self.live) if p.exists()]

    @contextmanager
    def _sources(self, *, locked: bool = False, issues: Counter | None = None):
        # 只在列文件、打开明文时持共享锁。即使慢速导出期间轮转，已打开的
        # 文件描述符依然指向同一份内容，新写入也不必等待导出完成。
        with ExitStack() as handles:
            sources = []
            with nullcontext() if locked else self._lock(write=False):
                for path in self.files():
                    if path.suffix == ".gz":
                        sources.append(path)
                    else:
                        try:
                            sources.append(handles.enter_context(path.open("rb")))
                        except OSError:
                            if issues is not None:
                                issues["read_errors"] += 1
                            continue
            yield sources

    def iter_records(self, *, issues: Counter | None = None) -> Iterator[Record]:
        """逐条读出 {"archived_at": ..., "item": {...}}，坏行跳过。"""
        with self._sources(issues=issues) as sources:
            for source in sources:
                yield from _records(source, issues=issues)

    def tail_records(
        self, limit: int, *, predicate: Callable[[Record], bool] | None = None,
        issues: Counter | None = None,
    ) -> list[Record]:
        """取最后 limit 条符合条件的记录，保持原顺序，无需解压更早的分段。"""
        if limit <= 0:
            return []
        with self._sources(issues=issues) as sources:
            found = list(self._newest(sources, limit, predicate, issues))
        found.reverse()
        return found

    def _newest(self, sources, limit: int, predicate, issues: Counter | None = None,
                *, candidates: set[str] | None = None) -> Iterator[Record]:
        """新到旧逐条返回。去重时不必在内存里存整个窗口的全文。"""
        for source in reversed(sources):
            if isinstance(source, Path):
                if candidates and limit <= _RECENT and self._disjoint_tail(source, candidates):
                    return
                matches = reversed(_gzip_tail(source, limit, predicate, issues))
            else:
                matches = (rec for rec in _records(source, reverse=True, issues=issues)
                           if predicate is None or predicate(rec))
            for rec in matches:
                yield rec
                limit -= 1
                if not limit:
                    return

    def iter_items(self) -> Iterator[Item]:
        for rec in self.iter_records():
            yield Item.from_dict(rec["item"])

    def summary(self) -> dict:
        """只数文件和体积（不读内容），`main.sh status` 用它。"""
        sizes = {}
        with self._lock(write=False):
            for path in self.files():
                try:
                    sizes[path] = path.stat().st_size
                except FileNotFoundError:
                    continue
        return {"files": len(sizes), "bytes": sum(sizes.values()),
                "live_bytes": sizes.get(self.live, 0)}

    def stats(self) -> dict:
        """文件/体积 + 条目数 + 发布时间范围（要解压读完，慢一点）。"""
        s = self.summary()
        count = 0
        issues = Counter()
        first = last = None
        first_time, last_time = float("inf"), float("-inf")
        for rec in self.iter_records(issues=issues):
            count += 1
            published = Item.published_from_dict(rec["item"])
            if published is None:
                continue
            # 含时区和不含时区的历史数据沿用 RSS 的排序规则，保留原始显示时间。
            key = published_key(published)
            if key < first_time:
                first, first_time = published, key
            if key > last_time:
                last, last_time = published, key
        s.update({"items": count, "first": first, "last": last,
                  "invalid_rows": issues["invalid_rows"], "read_errors": issues["read_errors"]})
        return s


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"
