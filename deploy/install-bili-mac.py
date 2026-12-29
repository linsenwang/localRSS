"""安装当前 Mac 的取流服务。只安装 LaunchAgent，HTTPS 入口由 Tailscale Serve 管理。"""

import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess

LABEL = "com.localrss.bili-media"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page-origin", required=True, help="PowerLinux 播放页所在的 HTTPS 源")
    parser.add_argument("--key-file", type=Path, default=Path.home()/".config/localrss/bili-player.key")
    args = parser.parse_args()
    key = args.key_file.expanduser().resolve(strict=True)
    if key.stat().st_size != 32:
        parser.error("播放器密钥需要 32 字节")
    node = json.loads(subprocess.check_output(["tailscale", "status", "--json"]))["Self"]
    host = node["DNSName"].rstrip(".") + ":8443"
    ips = ",".join(node["TailscaleIPs"])
    # launchd 不能直接从 Downloads 加载代码，也不需要访问 RSS 和其他订阅状态。
    base = Path.home() / "Library/Application Support/local-rss-bili"
    app = base / "localrss"
    app.mkdir(parents=True, exist_ok=True, mode=0o700)
    source = Path(__file__).resolve().parents[1] / "localrss"
    for filename in ("__init__.py", "bili_player.py", "bili_video.py", "feed.py", "models.py"):
        shutil.copyfile(source / filename, app / filename)
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(dict(
        Label=LABEL, WorkingDirectory=str(base),
        ProgramArguments=[shutil.which("python3"), "-B", "-s", "-m", "localrss.bili_player",
                          "--port", "8670", "--https-host", host, "--key-file", str(key),
                          "--page-origin", args.page_origin, "--mac-clients", ips],
        RunAtLoad=True, KeepAlive=True, ThrottleInterval=10,
    )))
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], stderr=subprocess.DEVNULL)
    subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    print(f"BILI_MAC_ORIGIN=https://{host}\nBILI_MAC_CLIENTS={ips}")


if __name__ == "__main__":
    main()
