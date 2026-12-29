"""生成独立服务器配置，不携带本地微信和桌面配置。"""
import ipaddress
import sys
from pathlib import Path

import yaml

ip = ipaddress.IPv4Address(sys.argv[1])
if ip not in ipaddress.IPv4Network("100.64.0.0/10"):
    sys.exit("需要 Tailscale IPv4")
cfg = yaml.safe_load(Path("config.yaml").read_text())
feeds = [f for f in cfg["feeds"] if f.get("enabled", True) and f["type"] != "wechat_mp"]
for feed in feeds:
    feed.pop("mirror_ssh", None)
    options = feed.get("options", {})
    if options.get("embed_player") == "self_hosted":
        options["player_key_file"] = "~/docker/local-rss-bili/player.key"
out = cfg["output"]
remote = dict(adaptive_schedule=True, concurrency=cfg["concurrency"],
              bridge={"chrome_profiles": True, "browser": False},
              output=dict(history=out["history"], archive=out["archive"],
                          archive_rotate_mb=out["archive_rotate_mb"], dropped_log=True,
                          notify=False, refresh_nnw=False, base_url=f"http://{ip}:8666",
                          hub_url=f"http://{ip}:8667"),
              exclude_keywords=cfg.get("exclude_keywords", []), feeds=feeds)
print(yaml.safe_dump(remote, sort_keys=False, allow_unicode=True))
