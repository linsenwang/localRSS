"""在 Mac 上保留旧订阅地址。只同步明确选中的 XML、状态和调度，不传浏览器配置。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

from . import feed, websub
from .archive import Archive
from .atomic import atomic_write_bytes
from .bridge import StopRequested
from .store import Store, publication_lock

SSH = ["ssh", "-oBatchMode=yes", "-oConnectTimeout=8", "-oServerAliveInterval=15",
       "-oServerAliveCountMax=2"]


def _guids(xml):
    channel = ET.fromstring(xml).find("channel")
    if channel is None:
        raise ValueError("镜像缺少 channel")
    ids = [item.findtext("guid") for item in channel.findall("item")]
    if any(not guid or not guid.strip() for guid in ids) or len(ids) != len(set(ids)):
        raise ValueError("镜像包含空白或重复的 guid")
    return set(ids)


def _install(cfg, source, root: Path, topic: str):
    path = cfg.output_dir / source.filename
    state = cfg.state_dir / f"{source.id}.json"
    raw = (root / "output" / source.filename).read_bytes()
    # 只改 channel 中的发现链接，旧订阅仍由 Mac 的 Hub 服务。
    header, delimiter, rest = raw.partition(b"<item>")
    for rel, address in (("self", topic), ("hub", source.hub_url or cfg.hub_url)):
        pattern = rb'<atom:link href="[^"]*" rel="' + rel.encode() + rb'"[^>]*/>'
        tag = (b'<atom:link href=' + quoteattr(address).encode() + b' rel="' + rel.encode()
               + (b'" type="application/rss+xml"/>' if rel == "self" else b'"/>'))
        header = re.sub(pattern, lambda _: tag if address else b"", header, count=1)
    xml = header + delimiter + rest
    ids = _guids(xml)
    snapshot = root / "state" / state.name
    items = Store(snapshot).load()
    if not ids.issubset({i.rss_guid for i in items}):
        raise ValueError("远端 XML 与状态处于不同批次，保留旧订阅，稍后重试")
    with publication_lock(state):
        try:
            previous = _guids(path.read_bytes())
        except FileNotFoundError:
            previous = set()
        for rel in (Path("state") / state.name, Path("state/.schedule") / state.name):
            target = cfg.state_dir / rel.relative_to("state")
            payload = (root / rel).read_bytes()
            if not target.exists() or payload != target.read_bytes():
                atomic_write_bytes(target, payload, mode=0o600)
        digest = hashlib.sha256(xml).hexdigest()

        def remember():
            if source.hub_url or cfg.hub_url:
                websub.Delivery(cfg.state_dir, source.id, topic).remember(digest)

        changed = feed.write_if_changed(path, xml, before_replace=remember)
    count = len(ids - previous)
    return dict(path=str(path), changed=changed, digest=digest if changed else None,
                added=count, new_visible=count, total=len(ids), grouped=0, dropped=0,
                held=0, released=0, derived=0, suppressed=0, archived=0)


def backup_local_articles(cfg, host):
    """仅向已配置的镜像主机发送显式指定的公众号历史文章。"""
    files = []
    for source in cfg.enabled_feeds():
        if (source.type != "wechat_mp" or source.mirror_ssh
                or source.options.get("archive_backup_ssh") != host):
            continue
        for path in Archive(cfg.archive_dir, source.id).files():
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"归档不是普通文件：{path.name}")
            files.append(path.name)
    if files:
        subprocess.run(["rsync", "-rtz", "--checksum", "--delay-updates", "--files-from=-",
                        "-e", shlex.join(SSH), str(cfg.archive_dir) + "/",
                        host + ":.local/share/local-rss-backup/mac/"],
                       input="\n".join(files) + "\n", text=True, timeout=180, check=True)
        print(f"[归档] 已备份 {len(files)} 个本地文章归档文件到 {host}")


def backup_archive(cfg, host, group, root):
    """每六小时增量同步一次。仅复制本组的归档文件，保留本机其他源及历史快照。"""
    stamp = root / "archive.synced"
    if stamp.exists() and 0 <= time.time() - stamp.stat().st_mtime < 6 * 3600:
        return
    rules = []
    for f in group:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", f.id):
            raise ValueError(f"无法同步归档名 {f.id}")
        rules.extend([f"--include=/{f.id}.jsonl", f"--include=/{f.id}.*.jsonl.gz"])
        if f.type == "bilibili" and f.options.get("backup_history"):
            rules.extend(["--include=/bilibili-history/", "--include=/bilibili-history/history.json",
                          "--include=/bilibili-history/history.csv", "--include=/bilibili-history/status.json"])
    subprocess.run(["rsync", "-rtz", "--delay-updates", "-e", shlex.join(SSH), *rules, "--exclude=*",
                    host + ":local_rss/archive/", str(cfg.archive_dir) + "/"], timeout=180, check=True)
    backup_local_articles(cfg, host)
    stamp.touch()
    print(f"[归档] 已从 {host} 增量备份到 {cfg.archive_dir}")


def request(host, group, *, force=False, ping=False):
    args = ["./deploy/linux-refresh.sh"]
    if force:
        args.append("--force")
    if ping:
        args.append("--ping")
    args.extend(["--", *(f.id for f in group)])
    command = "cd ~/local_rss && LOCAL_RSS_MIRROR_RESULT=1 " + shlex.join(args)
    proc = subprocess.run([*SSH, host, command], stdout=subprocess.PIPE, text=True, timeout=600)
    output = proc.stdout if isinstance(proc.stdout, str) else ""
    if proc.returncode == 1 and not ping:
        logs, _, last = output.rstrip().rpartition("\n")
        if last.startswith("LOCAL_RSS_COMPLETED="):
            completed = json.loads(last.split("=", 1)[1])
            if (isinstance(completed, list) and all(isinstance(x, str) for x in completed)
                    and set(completed) < {f.id for f in group}):
                print(logs)
                return set(completed)
    print(output, end="")
    proc.check_returncode()
    return {f.id for f in group}


def sync(group, cfg, stop, force, topic_for):
    host = group[0].mirror_ssh
    root = cfg.state_dir / ".mirror" / host
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    started = time.monotonic()
    manual = os.environ.get("LOCAL_RSS_SCHEDULED") != "1" or force
    completed = request(host, group, force=force) if manual else {f.id for f in group}
    if stop.is_set():
        raise StopRequested()
    files = [name for f in group if f.id in completed for name in (
        "output/" + f.filename, f"state/{f.id}.json", f"state/.schedule/{f.id}.json")]
    if files:
        subprocess.run(["rsync", "-rtz", "--checksum", "--files-from=-", "-e", shlex.join(SSH),
                        host + ":local_rss/", str(root) + "/"],
                       input="\n".join(files) + "\n", text=True, check=True, timeout=90)
    results = []
    for f in group:
        if stop.is_set():
            raise StopRequested()
        if f.id not in completed:
            results.append((f, None, RuntimeError(f"{host} 抓取失败，保留上次订阅")))
            continue
        try:
            row = _install(cfg, f, root, topic_for(cfg, f))
            row["elapsed"] = time.monotonic() - started
            results.append((f, row, None))
        except Exception as exc:
            results.append((f, None, exc))
    if not manual and not stop.is_set():
        try:
            backup_archive(cfg, host, group, root)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            print(f"[归档] 远端备份失败，下轮重试：{exc}", file=sys.stderr)
    return results
