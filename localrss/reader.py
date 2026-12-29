"""等 WebSub 投递后通过 Hammerspoon 后台刷新 NetNewsWire，不占用抓取锁。"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .hub import DEFAULT_STATE
from .websub import live_digests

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


def wait_for_pushes(
    expected: dict[str, str], state: Path, timeout: float = 8,
) -> dict[str, str]:
    """短等待后返回尚未确认的版本。Hub 返回 204 时后台可能仍在投递。"""
    deadline = time.monotonic() + timeout
    while expected:
        live = live_digests(state)
        pending = {topic: digest for topic, digest in expected.items()
                   if topic in live and live[topic] != digest}
        if not pending:
            break
        left = deadline - time.monotonic()
        if left <= 0:
            print(f"[刷新] 仍有 {len(pending)} 个源未确认推送，先刷新已到达的内容")
            return pending
        time.sleep(min(left, 0.2))
    return {}


def _late_delivery(expected: dict[str, str], state: Path, timeout: float = 150) -> bool:
    """后台等慢回调，至多补一次刷新。租期届满或退订都不算投递成功。"""
    deadline = time.monotonic() + timeout
    delivered = False
    while expected:
        live = live_digests(state)
        pending = {}
        for topic, digest in expected.items():
            if live.get(topic) == digest:
                delivered = True
            elif topic in live:
                pending[topic] = digest
        left = deadline - time.monotonic()
        if not pending or left <= 0:
            break
        expected = pending
        time.sleep(min(1, left))
    return delivered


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
        if not isinstance(expected, dict) or not all(
            isinstance(digest, str) and digest for digest in expected.values()
        ):
            raise ValueError("更新标记需要是 topic 与摘要的映射")
        delay = os.environ.get("NNW_REFRESH_DELAY")
        pending = None
        if delay:
            seconds = float(delay)
            if not math.isfinite(seconds) or seconds < 0:
                raise ValueError("NNW_REFRESH_DELAY 必须是非负秒数")
            time.sleep(seconds)
        else:
            pending = wait_for_pushes(expected, state)
        refresh_nnw()
        if pending and _late_delivery(pending, state):
            print("[刷新] 已确认迟到的推送，补一次刷新")
            refresh_nnw()
    except (OSError, ValueError, OverflowError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"[刷新] 失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
