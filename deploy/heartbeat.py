"""rmsh 抓取完成后写出不含账号、正文或回调地址的心跳。"""
import json
import sys
import time
from email.utils import formatdate
from pathlib import Path
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from localrss.atomic import atomic_write_bytes


def heartbeat(rows, exit_code, now):
    root = ET.Element("rss", version="2.0")
    channel = ET.SubElement(root, "channel")
    ET.SubElement(channel, "title").text = "local_rss 运行状态"
    ET.SubElement(channel, "description").text = "仅供监控，时间为最近一次检查时间"
    ET.SubElement(channel, "link").text = "http://100.97.117.78:8666/"
    ET.SubElement(channel, "lastBuildDate").text = formatdate(now, usegmt=True)
    ET.SubElement(channel, "exitCode").text = str(exit_code)
    for row in rows:
        name = row["id"]
        last = json.loads(Path("state/.schedule", name + ".json").read_text())["last"]
        entry = ET.SubElement(channel, "item")
        ET.SubElement(entry, "title").text = name
        ET.SubElement(entry, "pubDate").text = formatdate(last, usegmt=True)
        ET.SubElement(entry, "guid", isPermaLink="false").text = "check-" + name
        issues = []
        if row["errors"] or not row["output"]:
            issues.append("输出或状态异常")
        if row["delivery"] != "已确认":
            issues.append("WebSub " + row["delivery"])
        if row["pending_archive"]:
            issues.append("归档待写")
        ET.SubElement(entry, "description").text = "，".join(issues) or "正常"
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    xml = heartbeat(json.load(sys.stdin), int(sys.argv[1]), time.time())
    atomic_write_bytes(Path("output/localrss-health.xml"), xml, mode=0o600)
