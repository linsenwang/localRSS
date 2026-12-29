"""等 WebSub 投递后通过 Hammerspoon 后台刷新 NetNewsWire，不占用抓取锁。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .hub import DEFAULT_STATE

BUNDLE_ID = "com.ranchero.NetNewsWire-Evergreen"
# 只操作指定应用的菜单，不切前台，也不向用户当前的窗口发送按键。
REFRESH = f"""
local app = hs.application.get("{BUNDLE_ID}")
if not app then return "starting" end
if not hs.accessibilityState() then return "permission" end
local path = {{"File", "Refresh"}}
local menu = app:findMenuItem(path)
if not menu then return "no-menu" end
if not menu.enabled then return "busy" end
return app:selectMenuItem(path) and "ok" or "failed"
"""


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


def schedule_refresh(expected: dict[str, str], state: Path, log: Path) -> None:
    """每轮只发一次。使用独立会话和日志，父进程退出时不必等同步。"""
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a", encoding="utf-8") as out:
            subprocess.Popen(
                [sys.executable, "-u", "-m", "localrss.reader", "--published",
                 json.dumps(expected), str(state)],
                cwd=Path(__file__).resolve().parents[1],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                close_fds=True, start_new_session=True,
            )
        print(f"[刷新] 已安排后台刷新 NetNewsWire，日志：{log}")
    except OSError as exc:
        print(f"[刷新] 无法启动 NetNewsWire 后台任务：{exc}", file=sys.stderr)


def running(name: str) -> bool:
    return subprocess.run(["/usr/bin/pgrep", "-qx", name], timeout=2).returncode == 0


def refresh_nnw(timeout: float = 90) -> None:
    if not running("NetNewsWire"):
        subprocess.run(["/usr/bin/open", "-gj", "-b", BUNDLE_ID], check=True, timeout=5)
        print("[刷新] 已请求后台启动 NetNewsWire")

    hs = shutil.which("hs")
    if not hs or not running("Hammerspoon"):
        raise RuntimeError("请启动 Hammerspoon 并安装 hs 命令行工具")

    # 上一轮同步可能还占着菜单（本地订阅超时可达 60 秒）。在后台等它释放。
    deadline = time.monotonic() + timeout
    while True:
        proc = subprocess.run(
            [hs, "-q", "-c", REFRESH], capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=6,
        )
        status = proc.stdout.strip()
        if proc.returncode:
            raise RuntimeError(proc.stderr.strip() or f"hs 退出码 {proc.returncode}，请检查 hs.ipc")
        if status == "ok":
            print("[刷新] 已触发 NetNewsWire 刷新")
            return
        if status == "permission":
            raise RuntimeError("Hammerspoon 缺少辅助功能权限")
        if status not in {"busy", "starting", "no-menu"} or time.monotonic() >= deadline:
            raise RuntimeError(f"无法触发 NetNewsWire 刷新（{status}）")
        time.sleep(2 if status == "busy" else 0.5)


def main(argv: list[str]) -> int:
    print(time.strftime("[%Y-%m-%d %H:%M:%S]"), "等待本轮 WebSub 推送")
    try:
        if len(argv) == 3 and argv[0] == "--published":
            expected, state = json.loads(argv[1]), Path(argv[2])
        elif len(argv) == 1:
            # 兼容外部脚本传入 LOCAL_RSS_CHANGE_FILE 路径。
            expected = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
            state = Path(DEFAULT_STATE)
        else:
            raise ValueError("用法：python3 -m localrss.reader <更新标记文件>")
        delay = os.environ.get("NNW_REFRESH_DELAY")
        if delay:
            time.sleep(float(delay))
        else:
            wait_for_pushes(expected, state)
        refresh_nnw()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"[刷新] 失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
