"""在目标目录内写完整份文件后再替换，不让并发读者看到半份内容。"""

from __future__ import annotations

import os
import secrets
import stat
from collections.abc import Callable
from pathlib import Path


def file_version(info: os.stat_result) -> tuple[int, ...]:
    """标识文件版本。同大小、同修改时间的原子替换也要重新读取。"""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def atomic_write_bytes(
    path: Path, data: bytes, *, mode: int | None = None,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """默认保留普通文件的读写权限，新文件遵循 umask。可显式指定私有文件权限。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            current = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISREG(current.st_mode):
                mode = current.st_mode & 0o777

    # 固定的 .tmp 名会让两个写入者互相截断。独占创建，不跟随已有链接。
    tmp = path.with_name(f".rss-{secrets.token_hex(12)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666 if mode is None else 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            if mode is not None:
                os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        if before_replace is not None:
            before_replace()
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)
