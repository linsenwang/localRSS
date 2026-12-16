"""等本轮 WebSub 推送，再把刷新请求交给有辅助功能权限的 SwiftBar。"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from .hub import DEFAULT_STATE

REQUEST = Path.home() / "Library/Caches/swiftbar-netnewswire.request"


def wait_for_pushes(expected: dict[str, str], state: Path, timeout: float = 8) -> None:
    # hub 的 204 只表示接收通知。成功推送后才会原子更新 digests。
    deadline = time.monotonic() + timeout
    while expected:
        try:
            hub = json.loads(state.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # 没有本地 hub
        now = time.time()
        pending = [
            topic for topic, digest in expected.items()
            if hub.get("digests", {}).get(topic) != digest
            and any(sub.get("lease_end", 0) > now
                    for sub in hub.get("subscriptions", {}).get(topic, []))
        ]
        if not pending:
            return
        left = deadline - time.monotonic()
        if left <= 0:
            print(f"[刷新] 仍有 {len(pending)} 个源未确认推送，先刷新已到达的内容")
            return
        time.sleep(min(left, 0.2))


def listener_running(path: Path) -> bool:
    # 插件可能正在等上一轮同步。此时让它稍后读取新请求，避免 URL 重启插件。
    try:
        with path.with_suffix(".listener").open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def request_refresh(path: Path) -> None:
    # 目录监听器可能在文件创建时立即读取，必须先写完再改名。
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(f"{time.time()}\n")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)

    # 常驻插件直接接收文件事件。旧版插件或 SwiftBar 未启动时再用 URL 唤醒。
    for attempt in range(2):
        for _ in range(10):
            if not path.exists():
                print("[刷新] SwiftBar 已接收 NetNewsWire 刷新请求")
                return
            time.sleep(0.1)
        if attempt == 0 and path.exists():
            if listener_running(path):
                print("[刷新] SwiftBar 正在运行，已排队等待处理")
                return
            name = os.environ.get("NNW_PLUGIN_NAME") or "netnewswire_unread"
            try:
                subprocess.run(["/usr/bin/open", "-g", "swiftbar://refreshplugin?name=" +
                                quote(name, safe="")], timeout=2, check=True)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"[刷新] 未能唤醒 SwiftBar：{exc}")
    if path.exists():
        print("[刷新] SwiftBar 暂未接收，保留请求供插件稍后处理")


def main(marker: Path) -> None:
    if subprocess.run(["/usr/bin/pgrep", "-qx", "NetNewsWire"], timeout=2).returncode:
        print("[刷新] NetNewsWire 未运行，跳过刷新")
        return
    delay = os.environ.get("NNW_REFRESH_DELAY")
    if delay:
        time.sleep(float(delay))
    else:
        wait_for_pushes(json.loads(marker.read_text(encoding="utf-8")), Path(DEFAULT_STATE))
    request_refresh(REQUEST)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
