#!/usr/bin/env python3
"""在临时目录中测量 RSS 生成、无变化检查、归档和 WebSub 回执，不读取实际订阅。"""

from __future__ import annotations

import argparse
import gc
import json
import platform
import statistics
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from localrss import feed, websub
from localrss.archive import Archive
from localrss.models import Item


def measure(name, operation, rounds: int) -> dict:
    """时间在不跟踪分配时测量，内存另跑一次，不计准备测试数据的成本。"""
    operation()
    elapsed = []
    for _ in range(rounds):
        started = time.perf_counter()
        operation()
        elapsed.append(1000 * (time.perf_counter() - started))
    gc.collect()
    tracemalloc.start()
    try:
        operation()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"case": name, "median_ms": round(statistics.median(elapsed), 3),
            "peak_mib": round(peak / 2 ** 20, 3)}


def benchmark(root: Path, rounds: int) -> dict:
    published = datetime(2026, 1, 1, tzinfo=timezone.utc)
    body = "<p>文章、标点 &amp; 说明文字。订阅内容有中文和 ASCII 字符。</p>" * 150
    items = [Item(str(n), title=f"本机样本 {n}", published=published,
                  content=body + ("📝" if n == 0 else str(n))) for n in range(200)]

    def build():
        return feed.build_rss("测试", "https://example.invalid", items=items, as_bytes=True)

    def encode_text():
        return feed.build_rss("测试", "https://example.invalid", items=items).encode("utf-8")

    xml = build()
    path = root / "feed.xml"
    path.write_bytes(xml)
    if len(ElementTree.fromstring(xml).findall("channel/item")) != len(items):
        raise RuntimeError("样本条数不一致")
    if feed.write_if_changed(path, encode_text()):
        raise RuntimeError("两种生成方式的内容不一致")

    archive = Archive(root, "articles", rotate_bytes=0)
    archive.append(items)
    if [r["item"]["id"] for r in archive.tail_records(10)] != [i.id for i in items[-10:]]:
        raise RuntimeError("归档末尾条目不一致")

    hub_state = root / "hub.json"
    subscriptions = {f"feed-{n}": [{"lease_end": time.time() + 86400, "digest": "a" * 64}]
                     for n in range(300)}
    hub_state.write_text(json.dumps({"subscriptions": subscriptions}), encoding="utf-8")

    def receipts():
        for topic in subscriptions:
            if websub.live_digests(hub_state, strict=True).get(topic) != "a" * 64:
                raise RuntimeError("回执不一致")

    tasks = [
        ("生成 RSS 后统一编码", encode_text),
        ("逐条编码生成 RSS", build),
        ("比较无变化的 XML", lambda: feed.write_if_changed(path, xml)),
        ("取归档末尾 10 篇", lambda: archive.tail_records(10)),
        ("逐一核对 300 个源的回执", receipts),
    ]
    return {"python": platform.python_version(), "rounds": rounds, "items": len(items),
            "xml_bytes": len(xml), "results": [measure(name, fn, rounds) for name, fn in tasks]}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=7, help="每项计时次数，默认 7")
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    args = parser.parse_args(argv)
    if args.rounds < 1:
        parser.error("--rounds 必须大于 0")
    with tempfile.TemporaryDirectory(prefix="rss-bench-") as directory:
        report = benchmark(Path(directory), args.rounds)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    print(f"Python {report['python']}  ·  {report['items']} 篇合成文章  ·  "
          f"XML {report['xml_bytes'] / 2 ** 20:.2f} MiB  ·  每项计时 {args.rounds} 次")
    print("中位耗时 (ms)   Python 峰值 (MiB)   操作")
    for row in report["results"]:
        print(f"{row['median_ms']:>12.3f}    {row['peak_mib']:>14.3f}    {row['case']}")


if __name__ == "__main__":
    main()
