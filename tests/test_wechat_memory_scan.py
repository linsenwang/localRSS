"""用合成内存块测试订阅号采集，无需微信或 LLDB。"""

import io
import json
import struct
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from tools import wechat_memory_scan as scan


def message(mid=12, **kwargs):
    row = {
        "AppMsgId": mid,
        "DateTime": int(time.time()) - 60,
        "sourceUsername": "gh_one",
        "Title": "测试文章",
        "ContentUrl": (f"http://mp.weixin.qq.com/s?__biz=AAA==&mid={mid}&idx=1&sn=abc"
                       "&chksm=123&key=private&scene=90#rd"),
    }
    row.update(kwargs)
    return json.dumps(row, ensure_ascii=False).encode()


def escaped(raw):
    return json.dumps(raw.decode())[1:-1].encode()


def appmsg_batch(mid=12):
    row = json.loads(message(mid))
    return {
        "BaseInfo": {"AppMsgId": mid, "CreateTime": row["DateTime"] - 90},
        "DetailInfo": [
            {"Title": title, "ItemIndex": index, "send_time": row["DateTime"],
             "ContentUrl": row["ContentUrl"].replace("idx=1", f"idx={index}")}
            for index, title in enumerate(("头条", "次条", "第三篇"), 1)
        ],
    }


def xml_message(titles=("头条", "次条", "第三篇")):
    row = json.loads(message())
    head = row["ContentUrl"]
    items = []
    for idx, title in enumerate(titles, 1):
        url = head.replace("idx=1", f"idx={idx}")
        items.append(f"<item><title><![CDATA[{title}]]></title>"
                     f"<url><![CDATA[{url}]]></url>"
                     f"<pub_time>{row['DateTime']}</pub_time></item>")
    return (f'<msg>\n<appmsg appid=""><url><![CDATA[{head}]]></url>'
            f'<mmreader><category type="20" count="{len(items)}"><name>测试号</name>{"".join(items)}</category>'
            '<publisher><username>gh_one</username></publisher></mmreader></appmsg>'
            '<fromusername><![CDATA[gh_one]]></fromusername></msg>').encode()


def pack_frames(size, *parts):
    """按 helper 协议打包内存：区域头，随后是数据帧或空洞（整数）。"""
    out = struct.pack("<II", 0, size)
    for part in parts:
        if isinstance(part, int):
            out += struct.pack("<II", 2, part)
        elif part:
            out += struct.pack("<II", 1, len(part)) + part
    return out


def split_at(buf, cuts):
    cuts = sorted({c for c in cuts if 0 < c < len(buf)})
    bounds = [0, *cuts, len(buf)]
    return [buf[a:b] for a, b in zip(bounds, bounds[1:])]


def process_for(buf):
    lldb = Mock()
    info = lldb.SBMemoryRegionInfo.return_value
    info.GetRegionBase.return_value = 0
    info.GetRegionEnd.return_value = len(buf)
    process = Mock()
    process.GetMemoryRegions.return_value.GetSize.return_value = 1
    process.ReadMemory.side_effect = lambda addr, size, error: buf[addr:addr + size]
    debugger = lldb.SBDebugger.Create.return_value
    debugger.CreateTarget.return_value.AttachToProcessWithID.return_value = process
    return process, lldb


class ScanTests(unittest.TestCase):
    def test_batch_json_without_xml_or_feed_head(self):
        batch = appmsg_batch()
        del batch["DetailInfo"][2]["send_time"]
        raw = json.dumps(batch, ensure_ascii=False).encode()
        for data in (raw, escaped(raw)):
            with self.subTest(escaped=data != raw), patch.object(scan, "MAX_OBJECT", len(data)):
                # 分块时 BaseInfo 在 stop 之前，AppMsgId 在 stop 之后。
                cut = len(data) + 5
                buf = data + b"\0" + data
                stream = io.BytesIO(pack_frames(len(buf), buf[:cut], buf[cut:]))
                items = scan._articles(list(scan._read_fragments_stream(stream)), 7)
                self.assertEqual([i["title"] for i in items], ["头条", "次条", "第三篇"])
                self.assertEqual(items[1]["datetime"], batch["DetailInfo"][1]["send_time"])
                self.assertEqual(items[2]["datetime"], batch["BaseInfo"]["CreateTime"])
                self.assertTrue(all(i["json"] and "private" not in i["url"] for i in items))

    def test_batch_coexists_with_feed_and_adjacent_batches(self):
        raw = json.dumps([{"AppMsg": appmsg_batch(12)}, {"AppMsg": appmsg_batch(13)}]).encode()
        buf = raw + b"\0" + message() + b"\0" + xml_message()
        items = scan._articles(scan._capture(*process_for(buf), 16), 7)
        self.assertEqual(len(items), 6)
        self.assertEqual({i["title"] for i in items if i["mid"] == 12},
                         {"测试文章", "次条", "第三篇"})

    def test_batch_rejects_unrelated_heads_private_and_invalid_entries(self):
        batch = appmsg_batch()
        second, third = batch["DetailInfo"][1:]
        second["ContentUrl"] = second["ContentUrl"].replace("mid=12", "mid=13")
        third["ContentUrl"] = third["ContentUrl"].replace("AAA==", "BBB==")
        self.assertEqual(scan._articles([json.dumps(batch).encode()], 7), [])
        for override in ({"ItemIndex": 1}, {"is_private": 1},
                         {"ContentUrl": json.loads(message())["ContentUrl"]}):
            batch = appmsg_batch()
            batch["DetailInfo"][1].update(override)
            items = scan._articles([json.dumps(batch).encode()], 7)
            self.assertEqual([i["title"] for i in items], ["头条", "第三篇"])

    def test_truncated_batch_cannot_borrow_fields_from_neighbor(self):
        raw = json.dumps(appmsg_batch()).encode()
        buf = raw[:-2] + b"\0" + message(13)
        item, = scan._articles(scan._capture(*process_for(buf), 16), 7)
        self.assertEqual(item["mid"], 13)

    def test_single_xml_without_json_requires_matching_article(self):
        xml = xml_message(("单篇",))
        item, = scan._articles(scan._capture(*process_for(xml), 16), 7)
        self.assertEqual(item["title"], "单篇")
        self.assertEqual(item["source"], "gh_one")
        self.assertFalse(scan._articles([xml.replace(b"idx=1", b"idx=2", 1)], 7))
        self.assertFalse(scan._articles([xml.replace(b"sn=abc", b"sn=def", 1)], 7))

    def test_xml_completes_json_head_across_chunks_without_duplicates(self):
        xml = xml_message()
        buf = xml + b"\0" + message() + b"\0" + xml
        with patch.object(scan, "MAX_OBJECT", len(xml)):
            stream = io.BytesIO(pack_frames(len(buf), *split_at(buf, [2, len(xml) + 1])))
            fragments = list(scan._read_fragments_stream(stream))
        self.assertEqual(fragments.count(xml), 2)
        items = scan._articles(fragments, 7)
        self.assertEqual({r["title"] for r in items}, {"测试文章", "次条", "第三篇"})
        self.assertTrue(all(r["source"] == "gh_one" and "private" not in r["url"]
                            for r in items))

    def test_xml_requires_matching_publisher_and_batch(self):
        xml = xml_message()
        self.assertFalse(scan._articles([xml.replace(b"gh_one", b"gh_other", 1)], 7))
        mixed = xml.replace(b"mid=12&idx=2", b"mid=13&idx=2").replace(
            b"AAA==&mid=12&idx=3", b"BBB==&mid=12&idx=3")
        item, = scan._articles([xml[:-1], mixed], 7)
        self.assertEqual(item["title"], "头条")

    def test_split_header_and_escaped_title(self):
        title = '标题 "带引号}  和\\路径" 📚'
        raw = escaped(message(Title=title))
        for cut in (1, 7, raw.index(b"Title") + 9, len(raw) - 1):
            with self.subTest(cut=cut), patch.object(scan, "CHUNK_SIZE", 1024), \
                    patch.object(scan, "MAX_OBJECT", 512):
                buf = b"x" * (1024 - cut) + raw + b"\0noise"
                fragments = scan._capture(*process_for(buf), 16)
                self.assertEqual(fragments, [raw])
                item, = scan._articles(fragments, 7)
                self.assertEqual(item["title"], title.replace("  ", " "))
                self.assertTrue(item["json"])
                self.assertEqual(item["url"],
                                 "https://mp.weixin.qq.com/s?__biz=AAA==&mid=12&idx=1&sn=abc&chksm=123")

    def test_nested_header_does_not_truncate_detail_info(self):
        raw = message(detailInfo={"AppMsgId": 12, "Title": "详情标题"})
        for buf in (raw, escaped(raw)):
            item, = scan._articles(scan._capture(*process_for(buf), 16), 7)
            self.assertEqual(item["title"], "详情标题")
            self.assertTrue(item["json"])

    def test_bad_records_do_not_drop_neighbors(self):
        now = int(time.time())
        buf = b"\0".join((
            message(Title=["wrong"]), message(DateTime="unknown"),
            message(DateTime=now - 8 * 86400), message(DateTime=now + 7200),
            message(AppMsgId=1), message(sourceUsername="other"),
            message(showName="BAD").replace(b"BAD", b"\\ud800"),
            message()[:-1], message(13, detailInfo={"Title": "有效"}),
        ))
        result = scan._articles(scan._capture(*process_for(buf), 16), 7)
        self.assertEqual([r["title"] for r in result], ["有效"])

    def test_complete_json_beats_fragment_and_retains_multiple_articles(self):
        fragment = message(Title="旧标题")[:-1] + b",}"
        no_source = message(17, sourceUsername="")[:-1] + b",}"
        second = message(Title="次条").replace(b"idx=1", b"idx=2")
        buf = b",".join((fragment, no_source, message(), escaped(second)))
        items = scan._articles(scan._capture(*process_for(buf), 16), 7)
        self.assertEqual({r["title"] for r in items}, {"测试文章", "次条"})
        self.assertTrue(all(r["json"] for r in items))
        self.assertFalse(scan._articles([fragment], 7)[0]["json"])

    def test_read_gap_does_not_join_partial_records(self):
        raw = message()
        process, lldb = process_for(raw + b"x" * 512)
        process.ReadMemory.side_effect = [raw[:30], b"", raw[30:]]
        with patch.object(scan, "CHUNK_SIZE", 512):
            self.assertEqual(scan._articles(scan._capture(process, lldb, 16), 7), [])

    def test_stream_matches_split_chunks(self):
        raw = message()
        for cuts in ((), (1, 7, 31), (raw.index(b"Title") + 9,), (len(raw) - 1,)):
            with self.subTest(cuts=cuts), patch.object(scan, "MAX_OBJECT", 512):
                stream = io.BytesIO(pack_frames(len(raw), *split_at(raw, cuts)))
                fragments = list(scan._read_fragments_stream(stream))
                self.assertEqual(scan._articles(fragments, 7)[0]["title"], "测试文章")

    def test_stream_gap_does_not_join_partial_records(self):
        raw = message()
        stream = io.BytesIO(pack_frames(len(raw) + 1, raw[:30], 1, raw[30:]))
        self.assertEqual(scan._articles(list(scan._read_fragments_stream(stream)), 7), [])

    def test_main_prefers_helper_over_debugger(self):
        out = tempfile.TemporaryDirectory()
        self.addCleanup(out.cleanup)
        path = Path(out.name) / "cache.json"
        with patch.object(scan, "_capture_helper", return_value=([message()], 0.05)), \
                patch.object(scan, "_ensure_lldb", side_effect=AssertionError("不应附加调试器")), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            with patch.object(scan.sys, "argv", ["scan", "--pid", "1", "--out", str(path)]):
                self.assertEqual(scan.main(), 0)
        self.assertEqual(len(json.loads(path.read_bytes())["items"]), 1)

    def test_detach_before_parsing_and_preserve_cache_on_read_failure(self):
        process, lldb = process_for(message())
        parse = scan._articles

        def after_detach(*args):
            process.Detach.assert_called_once()
            return parse(*args)

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(scan, "_capture_helper", return_value=None), \
                patch.object(scan, "_ensure_lldb", return_value=lldb), \
                patch.object(scan, "_articles", side_effect=after_detach), \
                redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            path = Path(directory) / "cache.json"
            with patch.object(scan.sys, "argv", ["scan", "--pid", "1", "--out", str(path)]):
                self.assertEqual(scan.main(), 0)
                cache = path.read_bytes()
                self.assertEqual(len(json.loads(cache)["items"]), 1)
                process.ReadMemory.side_effect = [b""]
                self.assertEqual(scan.main(), 1)
                self.assertEqual(process.Detach.call_count, 2)
                self.assertEqual(path.read_bytes(), cache)
