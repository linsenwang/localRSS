"""用 XML 解析器和临时文件验证 RSS 序列化与增量发布。"""

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from unittest.mock import patch
from xml.etree import ElementTree as ET

from localrss import feed
from localrss.models import Item


class FeedTests(unittest.TestCase):
    def test_binary_publication_matches_text_including_every_line_break(self):
        class FixedTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 4, 23, 12, 0, 0, tzinfo=timezone.utc)

        entries = [Item("a", title="新 📝", content="中文" * 12000 + "]]>文本\r\n"),
                   Item("a<&", title=" \x01", content="<p>内嵌标签</p>"),
                   Item("b", published=datetime(2026, 1, 1, tzinfo=timezone.utc))]
        with patch.object(feed, "datetime", FixedTime):
            for items in ([], entries[:1], entries):
                options = dict(title="测试", link="https://reader.invalid", items=items, description=" ",
                               self_url="例子", hub_url="https://hub.invalid/", image_url="<图>")
                binary = feed.build_rss(**options, as_bytes=True)
                self.assertIsInstance(binary, bytes)
                self.assertEqual(binary, feed.build_rss(**options).encode())
                self.assertEqual(len(ET.fromstring(binary).findall("channel/item")), len(items))

    def test_atom_urls_round_trip_as_single_attributes(self):
        topic = 'https://example.org/feed?title="A&B"&tag=<图>'
        hub = 'https://example.org/hub?x=\'a\'&y="b"\t\n'
        xml = feed.build_rss("标题", topic, self_url=topic, hub_url=hub + "\x00")
        channel = ET.fromstring(xml).find("channel")
        self.assertEqual(channel.findtext("link"), topic)
        self.assertEqual(
            [link.attrib for link in channel.findall("{http://www.w3.org/2005/Atom}link")],
            [{"href": topic, "rel": "self", "type": "application/rss+xml"},
             {"href": hub, "rel": "hub"}],
        )

    def test_item_text_and_html_keep_xml_boundaries(self):
        html = '<p>A &amp; B]]>]]> 👋</p>\n<item>伪标签</item>'
        items = [
            Item("a<&", title="<标题> &\x0b", author="甲\ud801乙", content=html + "\ufffe"),
            Item("b", title=" \x0b\u0001\t", content="\x00"),
        ]
        xml = feed.build_rss("标题", "", items=items)
        first, second = ET.fromstring(xml.encode("utf-8")).findall("channel/item")
        self.assertEqual(first.findtext("guid"), "a<&")
        self.assertEqual(first.findtext("title"), "<标题> &")
        self.assertEqual(first.findtext("{http://purl.org/dc/elements/1.1/}creator"), "甲乙")
        self.assertEqual(first.findtext("description"), html)
        self.assertEqual(second.findtext("title"), "(无标题)")
        self.assertIsNone(second.find("description"))
        self.assertIsNone(second.find("pubDate"))

    def test_guid_validation_matches_xml_reader_normalization(self):
        for items in (
            [Item(" \x00\t")],
            [Item("a\x0cb"), Item("ab")],
            [Item("a\r\nb"), Item("a\nb")],
            [Item("abc"), Item("other", extra={"rss_guid": " abc "})],
        ):
            with self.subTest(items=items), self.assertRaisesRegex(ValueError, "guid"):
                feed.build_rss("n", "", items=items)

    def test_publication_dates_survive_invalid_cached_values(self):
        published = datetime(2025, 1, 10, 9, 30, tzinfo=timezone(timedelta(hours=8)))
        edited = published + timedelta(days=1)
        updated = int(edited.timestamp())
        items = [
            Item("a", published=published, extra={"rss_pubdate": "broken", "updated": updated}),
            Item("b", published=published, extra={"rss_pubdate": 42, "updated": "invalid"}),
            Item("c", published=edited, extra={"rss_pubdate": published.isoformat()}),
            Item("d", published=edited, extra={"updated": updated - 1}),
        ]
        xml = feed.build_rss("标题", "", items=items)
        dates = ET.fromstring(xml).findall("channel/item/pubDate")
        self.assertEqual([parsedate_to_datetime(node.text) for node in dates],
                         [edited, published, published, edited])

    def test_dates_outside_platform_range_do_not_break_feed(self):
        items = [Item("min", extra={"rss_pubdate": datetime.min.isoformat()}),
                 Item("max", published=datetime.max),
                 Item("normal", published=datetime(2025, 1, 1))]
        xml = feed.build_rss("标题", "", items=items)
        entries = ET.fromstring(xml).findall("channel/item")
        self.assertEqual([entry.findtext("guid") for entry in entries], ["min", "max", "normal"])
        self.assertEqual(parsedate_to_datetime(entries[-1].findtext("pubDate")).year, 2025)

    def test_compare_large_feed_ignores_only_header_noise(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "out" / "feed.xml"
            avatar = "https://pic1.zhimg.com/avatar"
            content = "测" * 150000 + "<lastBuildDate>A</lastBuildDate>" + avatar
            xml = feed.build_rss("标题", "", image_url=avatar, items=[Item("a", content=content)])
            self.assertTrue(feed.write_if_changed(path, xml))
            os.utime(path, (1, 1))
            later = xml.replace("pic1.", "pic12.", 1).replace("<lastBuildDate>", "<lastBuildDate>+", 1)
            self.assertFalse(feed.write_if_changed(path, later))
            self.assertEqual(path.stat().st_mtime, 1)
            for old, new in (("pic1.", "picx."), ("A</lastBuildDate>", "B</lastBuildDate>")):
                later = later.replace(old, new)
                self.assertTrue(feed.write_if_changed(path, later))
                self.assertEqual(path.read_bytes(), later.encode())
            # 已有文件比新文件长或短，前缀相同也不能漏掉更新。
            for wrong in (later + "\n", later[:-1]):
                path.write_text(wrong, encoding="utf-8")
                self.assertTrue(feed.write_if_changed(path, later))

    def test_publish_and_remove_last_item(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "feed.xml"
            empty = feed.build_rss("标题", "")
            full = feed.build_rss("标题", "", items=[Item("a")])
            for xml in (empty, full, empty):
                self.assertTrue(feed.write_if_changed(path, xml))
                self.assertFalse(feed.write_if_changed(path, xml))
                self.assertEqual(path.read_text(encoding="utf-8"), xml)
