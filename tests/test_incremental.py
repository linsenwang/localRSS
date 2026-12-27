"""增量检查、同页并发及局部失败回退。"""

import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli
from localrss.bridge import Bridge, BridgeError, StopRequested
from localrss.config import load_config
from localrss.models import Item
from localrss.providers import zhihu
from localrss.providers.bilibili_notify import BilibiliNotifyProvider


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.provider = zhihu.ZhihuProvider({
            "mode": "notifications", "limit": 4, "probe_limit": 2,
            "max_pages": 2, "list_retries": 0,
        })
        self.rows = [{"id": str(i), "created": 100 - i} for i in range(4)]
        self.provider.previous_items = [zhihu._notification_item(r, "all") for r in self.rows]
        self.known = {item.id for item in self.provider.previous_items}
        self.head = self.provider.previous_items[0].extra
        self.head.update(full_scan_at=time.time(), scan_limit=4)
        self.bridge = Mock(spec=Bridge)
        cache = patch.dict(zhihu._AVATAR_CACHE, {"me": "me.jpg", "member:a": "a.jpg"})
        cache.start()
        self.addCleanup(cache.stop)

    def test_badge_only_for_enabled_nonempty_all_notifications(self):
        items = self.provider.previous_items
        self.provider.after_save(items, self.bridge)
        self.provider.options["clear_badge"] = True
        self.provider.after_save([], self.bridge)
        self.provider.options["entry_name"] = "like"
        self.provider.after_save(items, self.bridge)
        self.provider.options.update(mode="activities", entry_name="all")
        self.provider.after_save(items, self.bridge)
        self.bridge.evaluate.assert_not_called()

    def test_badge_checked_after_successful_write_even_when_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.yaml"
            config.write_text("feeds:\n  - {id: bell, type: zhihu, options: {mode: notifications}}\n")
            cfg = load_config(config)
            self.provider.options["clear_badge"] = True
            self.provider.setup = Mock()

            def refresh():
                self.provider._first_page = {"ok": True, "items": self.rows}
                return cli._run_feed(cfg.feeds[0], cfg, self.bridge, provider=self.provider)

            with patch.object(cli.feed_mod, "write_if_changed", side_effect=OSError), self.assertRaises(OSError):
                refresh()
            self.bridge.evaluate.assert_not_called()
            self.bridge.evaluate.side_effect = [BridgeError("offline"), {"ok": True}]
            with redirect_stderr(StringIO()) as log:
                self.assertTrue(refresh()["changed"])
                self.assertFalse(refresh()["changed"])
            self.assertIn("offline", log.getvalue())
            self.assertEqual(self.bridge.evaluate.call_count, 2)
            for call in self.bridge.evaluate.call_args_list:
                self.assertIn("/actions/readall", call.args[0])
                self.assertIn("zhihu-notif:0", call.args[0])

    def test_prefetched_short_page_unchanged(self):
        first = zhihu.ZhihuProvider({"token": "a"})
        self.bridge.evaluate.return_value = [
            {"ok": True, "items": self.rows[:2]}, {"ok": True, "items": []},
        ]
        first.prefetch(self.bridge, [self.provider])
        items = self.provider.fetch(self.bridge, self.known)
        self.assertIn("limit=2&offset=0", self.bridge.evaluate.call_args.args[0])
        self.bridge.evaluate.assert_called_once()
        self.assertEqual(len(items), 2)
        self.assertNotIn("full_scan_at", items[0].extra)

    def test_new_or_merged_or_incomplete_restarts_at_full_limit(self):
        new = {"id": "new", "created": 101}
        merged = dict(self.rows[0], merge_count=3)
        for recent in ([new, self.rows[0]], [merged, self.rows[1]], [], self.rows[:1]):
            with self.subTest(recent=recent):
                self.bridge.reset_mock()
                self.bridge.evaluate.side_effect = [
                    {"ok": True, "items": recent, "next": "https://example.org/wrong"},
                    {"ok": True, "items": [new] + self.rows[:3], "next": "http://www.zhihu.com/p2"},
                    {"ok": True, "items": self.rows[3:]},
                ]
                items = self.provider.fetch(self.bridge, self.known)
                calls = [c.args[0] for c in self.bridge.evaluate.call_args_list]
                self.assertIn("limit=2&offset=0", calls[0])
                self.assertIn("limit=4&offset=0", calls[1])
                self.assertIn("https://www.zhihu.com/p2", calls[2])
                self.assertEqual(len(items), 5)
                self.assertTrue(items[0].extra["full_scan_at"])

    def test_new_prefix_reuses_probe_without_resetting_full_scan(self):
        self.provider.options.update(limit=6, probe_limit=5)
        self.rows.extend([{"id": "4", "created": 96}, {"id": "5", "created": 95}])
        self.provider.previous_items = [zhihu._notification_item(r, "all") for r in self.rows]
        known = {i.id for i in self.provider.previous_items}
        last_scan = int(time.time()) - 3600
        self.provider.previous_items[0].extra.update(full_scan_at=last_scan, scan_limit=6)
        new = [{"id": "b", "created": 102}, {"id": "a", "created": 101}]
        self.bridge.evaluate.return_value = {"ok": True, "items": new + self.rows[:3]}
        items = self.provider.fetch(self.bridge, known)
        self.bridge.evaluate.assert_called_once()
        self.assertEqual([i.id for i in items[:2]], ["zhihu-notif:b", "zhihu-notif:a"])
        self.assertEqual(items[0].extra["full_scan_at"], last_scan)
        self.assertEqual(items[0].extra["scan_limit"], 6)

    def test_new_prefix_with_uncertain_overlap_restarts_at_full_limit(self):
        self.provider.options.update(limit=5, probe_limit=4)
        self.provider.previous_items.append(zhihu._notification_item({"id": "4", "created": 96}, "all"))
        self.head["scan_limit"] = 5
        new = {"id": "new", "created": 101}
        a, b, c, d = self.rows
        for recent in ([new, a, dict(b, merge_count=2), c], [new, a, c, d],
                       [dict(new, created=99), a, b, c], [new, new, a, b],
                       [dict(new, id=""), a, b, c]):
            with self.subTest(recent=recent):
                self.bridge.reset_mock()
                self.bridge.evaluate.side_effect = [
                    {"ok": True, "items": recent}, {"ok": True, "items": self.rows},
                ]
                self.provider.fetch(self.bridge, self.known)
                self.assertEqual(self.bridge.evaluate.call_count, 2)
                self.assertIn("limit=5&offset=0", self.bridge.evaluate.call_args.args[0])

    def test_expired_or_missing_cache_never_probes(self):
        self.head["full_scan_at"] = time.time() - 7201
        self.assertEqual(self.provider._probe_limit(), 0)
        self.head.update(full_scan_at=time.time(), scan_limit=6)
        self.assertEqual(self.provider._probe_limit(), 0)
        self.provider.previous_items = []
        self.assertEqual(self.provider._probe_limit(), 0)

    def test_probe_failure_does_not_consume_an_ordinary_page(self):
        self.bridge.evaluate.side_effect = [RuntimeError("short page failed"),
                                            {"ok": True, "items": self.rows}]
        with redirect_stderr(StringIO()):
            items = self.provider.fetch(self.bridge, self.known)
        self.assertEqual(len(items), 4)
        self.assertIn("limit=4&offset=0", self.bridge.evaluate.call_args.args[0])

    def test_failed_prefetch_skips_second_probe(self):
        first = zhihu.ZhihuProvider({"token": "a"})
        self.bridge.evaluate.side_effect = [
            [{"ok": False}, {"ok": True, "items": []}],
            {"ok": True, "items": self.rows},
        ]
        first.prefetch(self.bridge, [self.provider])
        self.provider.fetch(self.bridge, self.known)
        self.assertEqual(self.bridge.evaluate.call_count, 2)
        self.assertIn("limit=4&offset=0", self.bridge.evaluate.call_args.args[0])

    def test_bilibili_only_retries_failed_category_and_follows_cursor(self):
        provider = BilibiliNotifyProvider({"list_retries": 0})
        self.bridge.evaluate.side_effect = [
            [{"ok": True, "items": [{"id": "1", "kind": "love"}],
              "cursor": {"id": "123", "time": 11}},
             {"ok": False}, {"ok": True, "items": []}],
            {"ok": True, "items": []},
            {"ok": True, "items": [{"id": "2", "kind": "reply"}]},
        ]
        items = provider.fetch(self.bridge, set())
        self.assertEqual([i.id for i in items], ["bilibili-notif:love:1", "bilibili-notif:reply:2"])
        calls = [c.args[0] for c in self.bridge.evaluate.call_args_list]
        self.assertEqual(len(calls), 3)
        self.assertIn("Promise.all", calls[0])
        self.assertIn("like_time=11", calls[1])
        self.assertIn("/msgfeed/reply?", calls[2])


class AnswerTests(unittest.TestCase):
    def setUp(self):
        self.provider = zhihu.ZhihuProvider({"token": "a"})
        self.items = [Item(str(i), link=f"https://www.zhihu.com/question/1/answer/{i}",
                           content="<p>回答</p><p>preview</p>", extra={"type": "answer"})
                      for i in range(1, 5)]
        self.bridge = Mock(spec=Bridge)

    def test_two_pairs_pause_only_between_batches(self):
        self.bridge.evaluate.side_effect = [
            [{"ok": True, "content": f"<p>body {i}</p>"} for i in pair]
            for pair in [(1, 2), (3, 4)]
        ]
        with patch.object(zhihu.time, "sleep") as sleep, redirect_stdout(StringIO()):
            self.provider._enrich_fulltext(self.items, self.bridge)
        self.assertEqual(self.bridge.evaluate.call_count, 2)
        sleep.assert_called_once()
        for item in self.items:
            self.assertIn(f"body {item.id}", item.content)
            self.assertTrue(zhihu._has_fulltext(item))

    def test_only_unsafe_result_is_rendered_again(self):
        self.bridge.evaluate.return_value = [
            {"ok": True, "content": "<p>first</p>"},
            {"ok": True, "finalUrl": self.items[0].link, "content": "<p>wrong</p>"},
        ]
        with (patch.object(self.provider, "_from_page", return_value="<p>second</p>") as render,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.provider._enrich_fulltext(self.items[:2], self.bridge)
        render.assert_called_once_with(self.bridge, "answer", self.items[1].link)
        self.assertIn("first", self.items[0].content)
        self.assertIn("second", self.items[1].content)

    def test_stop_does_not_retry(self):
        self.bridge.evaluate.side_effect = StopRequested()
        with self.assertRaises(StopRequested), redirect_stdout(StringIO()):
            self.provider._enrich_fulltext(self.items[:2], self.bridge)
        self.bridge.evaluate.assert_called_once()
