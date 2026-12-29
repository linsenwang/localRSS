"""B 站动态与独立播放器共用的视频卡片格式。"""

from __future__ import annotations

import base64
import hmac
import json
import re
from ipaddress import ip_address
from pathlib import Path

BV = r"BV[A-Za-z0-9]{10}"

VIDEO_URL = "https://www.bilibili.com/video/"

_TAILNET_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+ts\.net(?::([0-9]{1,5}))?")


def valid_player_host(host: str) -> bool:
    """播放页与可选取流节点使用统一的主机和端口规则。"""
    match = _TAILNET_HOST.fullmatch(host)
    return bool(match and (not match[1] or 0 < int(match[1]) <= 65535))


def valid_player_origin(origin: str) -> bool:
    return origin.startswith("https://") and valid_player_host(origin[8:])


def player_clients(addresses: str) -> tuple[str, ...]:
    """只接收非空 IP，防止误把没有客户端地址的请求当成已配置设备。"""
    return tuple(dict.fromkeys(str(ip_address(part.strip())) for part in addresses.split(",")))


# 对应 _content_html 的视频卡片。简介只含转义文本和 <br>，不能吃掉下一张卡片
# 或合集的作者行。按卡片逐个处理，同一 BV 号在多个转发里出现时各有一个播放器。
VIDEO_CARD_RE = re.compile(
    r'(?P<body><p>(?:投稿视频|合集更新)：<a href="(?P<url>https://www\.bilibili\.com/video/'
    r'(?P<bvid>BV[A-Za-z0-9]+))">(?P<title>[^<]*)</a></p>'
    r'(?:<p>[^<]*(?:<br>[^<]*)*</p>)?)'
    r'(?:<p>(?:<a href="(?P=url)">)?<img src="(?P<cover>[^"]+)"[^>]*>(?:</a>)?</p>)?'
)


def read_player_key(path: Path) -> bytes:
    key = path.expanduser().read_bytes()
    if len(key) != 32:
        raise ValueError("播放器密钥需要 32 字节")
    return key


def video_token(key: bytes, bv: str, title: str, cover: str) -> str:
    """给 RSS 已发布视频签名。链接不随历史窗口滚动失效，CDN 地址仍在点播时获取。"""
    if not re.fullmatch(r"https://i\d+\.hdslb\.com/[^\s]*", cover):
        cover = ""
    data = json.dumps([bv, title[:200], cover[:512]], ensure_ascii=False,
                      separators=(",", ":")).encode()
    tag = hmac.digest(key, data, "sha256")
    return base64.urlsafe_b64encode(tag + data).decode().rstrip("=")


def verified_metadata(key: bytes, bv: str, token: str) -> tuple[str, str] | None:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{44,4096}", token):
        return None
    try:
        blob = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
        tag, data = blob[:32], blob[32:]
        if not hmac.compare_digest(tag, hmac.digest(key, data, "sha256")):
            return None
        signed_bv, title, cover = json.loads(data)
    except (ValueError, TypeError):
        return None
    return (title, cover) if signed_bv == bv else None
