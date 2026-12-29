"""独立于 rmsh 的告警源，在 FreshRSS 所在主机运行。"""
import http.client
import json
import os
import subprocess
import time
import urllib.request
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from xml.etree import ElementTree as ET

SERVER = "http://100.97.117.78:8666/"
HUB = "http://100.97.117.78:8667/"
URL = "http://100.90.85.93:8668/localrss-alerts.xml"
STATE = Path("watch.json")
FEED = Path("output/localrss-alerts.xml")
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def check(now):
    issues = []
    try:
        with HTTP.open(SERVER + "localrss-health.xml", timeout=8) as res:
            channel = ET.fromstring(res.read(65536)).find("channel")
        stamp = parsedate_to_datetime(channel.findtext("lastBuildDate")).timestamp()
        if not -120 <= now - stamp <= 32 * 60:
            issues.append("定时任务心跳已中断或时间异常")
        if channel.findtext("exitCode") != "0":
            issues.append("最近一次定时抓取失败，请检查抓取日志和登录状态")
        rows = channel.findall("item")
        if len(rows) != 10:
            issues.append("监控源数量异常")
        for row in rows:
            name = row.findtext("title")
            age = now - parsedate_to_datetime(row.findtext("pubDate")).timestamp()
            if age > 80 * 60:
                issues.append(f"{name} 已超过 80 分钟未成功抓取")
            result = row.findtext("description")
            if result != "正常":
                issues.append(f"{name} {result}")
    except (OSError, http.client.HTTPException, ET.ParseError, AttributeError, ValueError, TypeError, OverflowError):
        issues.append("无法读取 rmsh 的 RSS 心跳，请检查服务器、Tailscale 和 8666 端口")
    try:
        with HTTP.open(HUB, timeout=8) as res:
            if res.status != 200:
                issues.append("WebSub Hub 响应异常")
    except (OSError, http.client.HTTPException):
        issues.append("WebSub Hub 不可达，请检查 8667 端口")
    return sorted(set(issues))


def update(state, issues, now):
    # 连续两轮相同异常才报，持续故障不重复刷屏，恢复单发一条。
    previous = state.get("active", [])
    active = sorted(set(issues) & (set(state.get("seen", [])) | set(previous)))
    state["seen"] = issues
    if "events" not in state:
        state["events"] = []
        if not issues:
            emit(state, now, "监控已启用", "每 5 分钟从 alsh 检查 rmsh 的抓取、订阅服务和 WebSub 推送。")
    if active == previous or (not active and issues):
        return
    state["active"] = active
    if active:
        emit(state, now, "异常 · " + active[0], "。".join(active) +
             "。登录 rmsh 后查看 ~/local_rss/logs/ 下的抓取日志及 docker compose ps。")
    else:
        emit(state, now, "已恢复", "检查已通过。此前故障为" + "、".join(previous) + "。")


def emit(state, now, title, detail):
    state["events"].insert(0, [now, title, detail])
    del state["events"][50:]
    state["pending"] = True


def render(events):
    channel = ET.Element("channel")
    root = ET.Element("rss", version="2.0")
    root.append(channel)
    ET.SubElement(channel, "title").text = "RSS 运行提醒"
    ET.SubElement(channel, "link").text = URL
    ET.SubElement(channel, "description").text = "由 alsh 独立检测 rmsh 抓取和推送情况"
    for stamp, title, detail in events:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = "【rmsh】" + title
        ET.SubElement(item, "description").text = detail
        ET.SubElement(item, "pubDate").text = formatdate(stamp, usegmt=True)
        ET.SubElement(item, "link").text = URL + "#event-" + str(stamp)
        ET.SubElement(item, "guid", isPermaLink="false").text = "localrss-watch-" + str(stamp)
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def write(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_bytes(data)
    temp.replace(path)


def refresh():
    # 直接刷新独立告警订阅，不依赖故障机器的 Hub 或 FreshRSS 默认拉取间隔。
    code = """require 'cli/_cli.php';
cliInitUser('yangqian');
$url = '%s';
$dao=FreshRSS_Factory::createFeedDao();
$f=$dao->searchByUrl($url);
if (!$f) {
    $f=FreshRSS_feed_Controller::addFeed($url, 'RSS 运行提醒');
} else {
    $f->clearCache();
    [$count]=FreshRSS_feed_Controller::actualizeFeedsAndCommit($f->id());
    if (!$count) exit(1);
}
invalidateHttpCache('yangqian');
if ($dao->searchById($f->id())->inError()) exit(1);
echo 'FreshRSS ', $f->id(), PHP_EOL;
""" % URL
    subprocess.run(["docker", "exec", "-u", "www-data", "freshrss", "php", "-r", code],
                   check=True, timeout=60)


def main():
    os.umask(0o077)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    now = int(time.time())
    issues = check(now)
    print(time.strftime("%F %T"), issues or "正常", flush=True)
    update(state, issues, now)
    if state.get("pending") or not FEED.exists():
        write(FEED, render(state["events"]))
    write(STATE, json.dumps(state, ensure_ascii=False).encode())
    if state.get("pending"):
        refresh()
        state["pending"] = False
        write(STATE, json.dumps(state, ensure_ascii=False).encode())


if __name__ == "__main__":
    main()
