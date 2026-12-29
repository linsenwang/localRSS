"""安装当前 Mac 的取流服务。只安装 LaunchAgent，HTTPS 入口由 Tailscale Serve 管理。"""

import argparse
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from localrss.atomic import atomic_write_bytes  # noqa: E402
from localrss.bili_video import player_clients, valid_player_host, valid_player_origin  # noqa: E402

LABEL = "com.localrss.bili-media"
MODULES = ("__init__.py", "atomic.py", "bili_video.py", "models.py", "feed.py",
           "http_server.py", "bili_player.py")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page-origin", required=True, help="PowerLinux 播放页所在的 HTTPS 源")
    parser.add_argument("--key-file", type=Path, default=Path.home() / ".config/localrss/bili-player.key")
    args = parser.parse_args(argv)
    if not valid_player_origin(args.page_origin):
        parser.error("--page-origin 需要 Tailscale Serve 的 HTTPS 地址，不能包含路径")
    key = args.key_file.expanduser().resolve()
    if not key.is_file() or key.stat().st_size != 32:
        parser.error("播放器密钥需要 32 字节")
    try:
        node = json.loads(subprocess.check_output(["tailscale", "status", "--json"], timeout=10))["Self"]
        host = str(node["DNSName"]).rstrip(".").lower() + ":8443"
        ips = ",".join(player_clients(",".join(node["TailscaleIPs"])))
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
        parser.error("无法获得本机 Tailscale 节点信息，请检查连接")
    if not valid_player_host(host):
        parser.error("缺少有效的 Tailscale Serve 主机名")
    # launchd 不能直接从 Downloads 加载代码，也不需要访问 RSS 和其他订阅状态。
    base = Path.home() / "Library/Application Support/local-rss-bili"
    app = base / "localrss"
    # 开始替换前先确认安装包没有缺文件。每个模块写完再改名，入口放最后。
    modules = {name: (ROOT / "localrss" / name).read_bytes() for name in MODULES}
    app.mkdir(parents=True, exist_ok=True, mode=0o700)
    for filename, data in modules.items():
        atomic_write_bytes(app / filename, data, mode=0o600)
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    plist.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(plist, plistlib.dumps(dict(
        Label=LABEL, WorkingDirectory=str(base),
        ProgramArguments=[shutil.which("python3") or sys.executable, "-B", "-s", "-m", "localrss.bili_player",
                          "--port", "8670", "--https-host", host, "--key-file", str(key),
                          "--page-origin", args.page_origin, "--mac-clients", ips],
        RunAtLoad=True, KeepAlive=True, ThrottleInterval=10,
    )), mode=0o600)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    print(f"BILI_MAC_ORIGIN=https://{host}\nBILI_MAC_CLIENTS={ips}")


if __name__ == "__main__":
    main()
