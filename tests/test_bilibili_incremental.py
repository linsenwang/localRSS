"""只用模拟 API 响应检查 B 站跨页和跨轮行为。"""

import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss.bridge import Bridge, BridgeError, StopRequested
from localrss.models import Item
from localrss.providers.bilibili import BilibiliProvider, DRAW_DYNAMIC_TYPE
from localrss.providers.bilibili_notify import BilibiliNotifyProvider
from localrss.store import Store


def page(*items, **kwargs):
    return {"ok": True, "items": list(items), **kwargs}


def draw(number, text="正文"):
    return BilibiliProvider()._to_item({
        "id": str(number), "type": DRAW_DYNAMIC_TYPE,
        "ts": number, "opus": {"summary": text},
    })


class DynamicTests(unittest.TestCase):
    def setUp(self):
        self.provider = BilibiliProvider({
            "image_digest_size": 2, "image_digest_max_age_hours": 0,
        })
        self.bridge = Mock(spec=Bridge)
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def test_page_overlap_and_repeated_offset(self):
        first = {"id": "a", "text": "最新"}
        self.bridge.evaluate.side_effect = [
            page(first, {"text": "没有 ID"}, offset="a&b", has_more=True),
            page(dict(first, text="重复旧值"), {"id": "b", "text": "第二条"},
                 offset="a&b", has_more=True),
        ]
        items = self.provider.fetch(self.bridge, set())
        self.assertEqual([i.id for i in items], ["bilibili:a", "bilibili:b"])
        self.assertEqual(items[0].title, "最新")
        self.assertIn("offset=a%26b", self.bridge.evaluate.call_args.args[0])
        self.assertEqual(self.bridge.evaluate.call_count, 2)

    def test_all_known_page_still_refreshes_updated_content(self):
        self.bridge.evaluate.return_value = page(
            {"id": "a", "text": "编辑后的正文"}, offset="x", has_more=True)
        item, = self.provider.fetch(self.bridge, {"bilibili:a"})
        self.assertEqual(item.content, "<p>编辑后的正文</p>")
        self.bridge.evaluate.assert_called_once()

    def test_bad_timestamp_and_quoted_jump_do_not_break_the_page(self):
        self.bridge.evaluate.return_value = page(
            {"id": "1", "article": {"title": "文章", "jump": '/read/x?a=1&b="2"'},
             "ts": 10 ** 30},
            {"id": "2", "text": "正常的动态", "ts": 20})
        first, second = self.provider.fetch(self.bridge, set())
        self.assertIsNone(first.published)
        self.assertIn('href="https://www.bilibili.com/read/x?a=1&amp;b=&quot;2&quot;"', first.content)
        self.assertEqual(second.published, datetime.fromtimestamp(20))

    def test_transient_failure_holds_truncated_member_before_digest(self):
        for failure in ({"ok": False, "error": "网络超时"},
                        {"ok": False, "status": 503, "error": "HTTP 503"},
                        {"ok": False, "status": 429}, BridgeError("offline")):
            with self.subTest(failure=failure):
                items = [draw(1, "第一篇..."), draw(2)]
                self.bridge.evaluate.side_effect = [
                    failure, {"ok": True, "html": "<p>第一篇全文</p>"},
                ]
                self.assertEqual(self.provider.postprocess(items, self.bridge), [])
                self.assertEqual(self.provider.held_ids, {"bilibili:1"})
                self.assertEqual(self.provider.grouped_items, 1)
                self.assertFalse(items[0].extra.get("digest_member"))
                digest, = self.provider.postprocess(items, self.bridge)
                self.assertIn("第一篇全文", digest.content)
                self.assertNotIn("第一篇...", digest.content)
                self.assertFalse(self.provider.held_ids)
                self.assertEqual(self.provider.postprocess(items, self.bridge), [digest])

    def test_no_fulltext_page_or_disabled_budget_publish_summary(self):
        for status in (200, 404, 410):
            with self.subTest(status=status):
                self.bridge.evaluate.return_value = {"ok": False, "status": status}
                digest, = self.provider.postprocess([draw(1, "未完..."), draw(2)], self.bridge)
                self.assertIn("未完...", digest.content)
                self.assertFalse(self.provider.held_ids)
        self.provider.options["max_fulltext_per_run"] = 0
        self.bridge.reset_mock()
        digest, = self.provider.postprocess([draw(1, "摘要..."), draw(2)], self.bridge)
        self.assertIn("摘要...", digest.content)
        self.bridge.evaluate.assert_not_called()

    def test_reposts_reuse_one_request_but_match_each_summary(self):
        self.provider.options.update(max_fulltext_per_run=1, image_digest_size=0)
        items = [Item(str(i), content='<p><a href="/opus/8">原文</a></p><p>开头...</p>')
                 for i in range(2)]
        items.append(Item("different", content='<p><a href="/opus/8">原文</a></p><p>另文...</p>'))
        self.bridge.evaluate.return_value = {"ok": True, "html": "<p>开头和完整内容</p>"}
        visible = self.provider.postprocess(items, self.bridge)
        self.bridge.evaluate.assert_called_once()
        self.assertEqual(len(visible), 2)
        self.assertTrue(all("开头和完整内容" in i.content for i in visible))
        self.assertEqual(self.provider.held_ids, {"different"})

    def test_untitled_repost_uses_original_id_and_keeps_reposters_ellipsis(self):
        forward = self.provider._to_item({
            "id": "9", "type": "DYNAMIC_TYPE_FORWARD", "ts": 9, "text": "赞...",
            "orig": {"id": "8", "type": DRAW_DYNAMIC_TYPE, "name": "原作者",
                     "opus": {"summary": "开头..."}},
        })
        self.bridge.evaluate.return_value = {"ok": True, "html": "<p>开头和完整内容</p>"}
        digest, = self.provider.postprocess([draw(8, "开头..."), forward], self.bridge)
        self.bridge.evaluate.assert_called_once()
        self.assertIn("/opus/8", self.bridge.evaluate.call_args.args[0])
        self.assertIn("<p>赞...</p><blockquote>", digest.content)
        self.assertEqual(digest.content.count("开头和完整内容"), 2)

    def test_stop_always_propagates(self):
        self.bridge.evaluate.side_effect = StopRequested()
        with self.assertRaises(StopRequested):
            self.provider.postprocess([draw(1, "全文..."), draw(2)], self.bridge)

    def test_short_html_does_not_replace_longer_summary(self):
        item = draw(1, "文" * 150 + "...")
        self.bridge.evaluate.return_value = {"ok": True, "html": "<p>" + "文" * 80 + "</p>"}
        self.assertEqual(self.provider.postprocess([item], self.bridge), [])
        self.assertEqual(self.provider.held_ids, {item.id})
        self.assertIn("文" * 150, item.content)

    def test_pending_survives_history_and_digest_survives_timestamp_tie(self):
        self.provider.options.update(image_digest_size=3, fulltext=False)
        with tempfile.TemporaryDirectory() as folder:
            store = Store(Path(folder) / "state.json", history=1)

            def refresh(*new):
                before = store.load()
                self.provider.previous_items = before
                merged, _ = store.merge_items(
                    before, list(new), trim_history=self.provider.trim_history)
                visible = self.provider.postprocess(merged, self.bridge)
                store.save(merged)
                return visible

            self.assertEqual(refresh(draw(1)), [])
            self.assertEqual(refresh(draw(2)), [])
            digest, = refresh(draw(3))
            self.assertEqual(digest.extra["digest_ids"],
                             ["bilibili:1", "bilibili:2", "bilibili:3"])
            self.assertEqual(refresh(draw(3)), [digest])
            self.assertEqual(len(store.load()), 2)
            newest = Item("next", published=datetime.now())
            self.assertEqual(refresh(newest), [newest])
            self.assertIn("bilibili:3", self.provider.absorbed_ids(store.load()))

    def test_filtered_or_disabled_pending_does_not_live_forever(self):
        for mode in ("filtered", "disabled"):
            with self.subTest(mode=mode):
                provider = BilibiliProvider({"image_digest_size": 3, "image_digest_max_age_hours": 0})
                item = draw(1, "关键词")
                provider.postprocess([item], None)
                if mode == "filtered":
                    provider.common["exclude_keywords"] = ["关键词"]
                else:
                    provider.options["image_digest_size"] = 0
                provider.postprocess([item], None)
                self.assertNotIn("digest_pending_since", item.extra)
                self.assertEqual(provider.trim_history([draw(2), item], 1), [draw(2)])

    def test_pending_released_as_single_entry_once(self):
        self.provider.options["image_digest_max_age_hours"] = 1
        item = draw(1)
        item.published = datetime.now()
        self.assertEqual(self.provider.postprocess([item], None), [])
        item.published -= timedelta(hours=2)
        released, = self.provider.postprocess([item], None)
        self.assertTrue(released.extra.pop("held", False))
        self.assertTrue(released.extra["digest_alone"])
        again, = self.provider.postprocess([item], None)
        self.assertNotIn("held", again.extra)

    def test_pending_without_date_has_age_fallback(self):
        self.provider.options["image_digest_max_age_hours"] = 1
        item = draw(1)
        item.published = None
        with patch("localrss.providers.bilibili.time.time", return_value=100):
            self.assertEqual(self.provider.postprocess([item], None), [])
        with patch("localrss.providers.bilibili.time.time", return_value=3700):
            self.assertEqual(self.provider.postprocess([item], None), [item])

    def test_same_time_queue_does_not_exclude_new_member(self):
        for published in (None, datetime.now()):
            with self.subTest(published=published):
                old, new = draw(1), draw(2)
                old.published = new.published = published
                self.assertEqual(self.provider.postprocess([old], None), [])
                window = self.provider.trim_history([old, new], limit=1)
                digest, = self.provider.postprocess(window, None)
                self.assertEqual(digest.extra["digest_ids"], [old.id, new.id])


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.provider = BilibiliNotifyProvider({"list_retries": 0})
        self.bridge = Mock(spec=Bridge)
        self.log = self.enterContext(redirect_stderr(StringIO()))

    def test_failed_category_drops_its_partial_head_only(self):
        self.bridge.evaluate.side_effect = [[
            page({"kind": "love", "id": "1"}, cursor={"id": "9", "time": 100}),
            page({"kind": "reply", "id": "1"}), page({"kind": "at", "id": "1"}),
        ], {"ok": False, "error": "offline"}]
        items = self.provider.fetch(self.bridge, set())
        self.assertEqual([i.id for i in items], ["bilibili-notif:reply:1", "bilibili-notif:at:1"])
        self.assertIn("offline", self.log.getvalue())

    def test_failure_without_data_or_stop_is_not_silently_ignored(self):
        self.bridge.evaluate.side_effect = [[page(), page(), {"ok": False}],
                                            {"ok": False, "error": "unavailable"}]
        with self.assertRaisesRegex(RuntimeError, "unavailable"):
            self.provider.fetch(self.bridge, set())
        self.bridge.evaluate.side_effect = [[page({"id": "1", "kind": "love"}), page(),
                                             {"ok": False}], StopRequested()]
        with self.assertRaises(StopRequested):
            self.provider.fetch(self.bridge, set())

    def test_new_latest_likes_repeated_on_followup_do_not_force_all_pages(self):
        self.provider.options["entry_name"] = "love"
        latest = {"kind": "love", "id": "3"}
        self.bridge.evaluate.side_effect = [
            page(latest, {"kind": "love", "id": "2"}, cursor={"id": "2", "time": 2}),
            page(latest, {"kind": "love", "id": "1"}, cursor={"id": "1", "time": 1}),
        ]
        items = self.provider.fetch(self.bridge, {"bilibili-notif:love:1"})
        self.assertEqual([i.id for i in items],
                         ["bilibili-notif:love:3", "bilibili-notif:love:2", "bilibili-notif:love:1"])
        self.assertEqual(self.bridge.evaluate.call_count, 2)

    def test_stalled_cursor_does_not_repeat_requests(self):
        self.provider.options["entry_name"] = "at"
        cursor = {"id": "1", "time": 2}
        self.bridge.evaluate.side_effect = [
            page({"id": "3", "kind": "at"}, cursor=cursor),
            page({"id": "2", "kind": "at"}, cursor=cursor),
        ]
        self.assertEqual(len(self.provider.fetch(self.bridge, set())), 2)
        self.assertEqual(self.bridge.evaluate.call_count, 2)
