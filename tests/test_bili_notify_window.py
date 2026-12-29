"""B 站消息多轮分页，使用临时状态和合成的接口响应。"""

from contextlib import redirect_stderr
from datetime import datetime
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from localrss.bridge import Bridge, StopRequested
from localrss.models import Item, sort_key
from localrss.providers.bilibili_notify import BilibiliNotifyProvider
from localrss.store import Store


START = 1_790_000_000


def row(n, entry="reply", **values):
    return {"id": str(n), "kind": entry, "ts": START + n, **values}


def cursor(n):
    return {"id": str(n), "time": START + n}


def page(n, entry="reply", **changes):
    return {"ok": True, "items": [row(n, entry), row(n - 1, entry)],
            "cursor": cursor(n - 1), **changes}


def notice(n, entry="reply"):
    return BilibiliNotifyProvider()._to_item(row(n, entry))


class NotificationWindowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name) / "notifications.json")
        self.store.save([notice(2)])
        self.options = {"entry_name": "reply", "list_retries": 0, "max_pages": 2}
        self.bridge = Mock(spec=Bridge)

    def refresh(self, *pages, force=False):
        provider = BilibiliNotifyProvider(self.options)
        before = self.store.load()
        provider.previous_items = [] if force else before
        self.bridge.evaluate.reset_mock()
        self.bridge.evaluate.side_effect = pages
        with redirect_stderr(StringIO()) as log:
            items = provider.fetch(self.bridge, {item.id for item in provider.previous_items})
        self.log = log.getvalue()
        self.calls = [call.args[0] for call in self.bridge.evaluate.call_args_list]
        if self.options["entry_name"] != "all":
            self.assertLessEqual(len(self.calls), self.options["max_pages"])
            if self.calls:
                self.assertNotIn("&id=", self.calls[0])
        self.assertEqual(len(items), len({item.id for item in items}))
        self.assertEqual(before, self.store.load())
        provider.previous_items = before
        merged, added = self.store.merge_items(before, items, trim_history=provider.trim_history)
        provider.postprocess(merged, self.bridge)
        self.store.save(merged)
        return added

    def markers(self):
        markers = {}
        for item in self.store.load():
            for entry, gap in item.extra.get("pending_entries", {}).items():
                self.assertNotIn(entry, markers)
                markers[entry] = gap
            if item.extra.get("scan_gap"):
                self.assertNotIn(item.extra["entry"], markers)
                markers[item.extra["entry"]] = item.extra["scan_gap"]
        return markers

    def assert_ids(self, *values):
        ids = [item.id for item in self.store.load()]
        self.assertEqual(ids, [notice(n).id for n in values])

    def test_two_pages_per_round_recover_burst_and_stop_at_old_boundary(self):
        self.assertEqual(self.refresh(page(8), page(6)), 4)
        self.assertEqual(self.markers()["reply"]["cursor"], cursor(5))
        self.assertEqual(self.refresh(page(8), page(4)), 2)
        self.assertIn("id=5&reply_time=" + str(START + 5), self.calls[1])
        self.assertEqual(self.refresh(page(8), page(2)), 0)
        self.assertIn("id=3&reply_time=" + str(START + 3), self.calls[1])
        self.assertEqual(self.markers(), {})
        self.assert_ids(*range(8, 1, -1))
        self.assertEqual(self.refresh(page(8)), 0)

    def test_bigger_burst_during_pending_scan_keeps_original_boundary(self):
        self.refresh(page(8), page(6))
        self.assertEqual(self.refresh(page(14), page(12)), 4)
        self.assertIn("id=13&", self.calls[1])
        for n in (10, 8, 6, 4, 2):
            self.refresh(page(14), page(n))
            self.assertIn(f"id={n + 1}&", self.calls[1])
        self.assert_ids(*range(14, 1, -1))
        self.assertFalse(self.markers())

    def test_new_head_and_overlap_do_not_starve_earlier_pages(self):
        self.refresh(page(8), page(6))
        self.assertEqual(self.refresh(page(9), page(4)), 3)
        self.assertIn("id=5&", self.calls[1])
        self.assertEqual(self.refresh(page(10), page(2)), 1)
        self.assert_ids(*range(10, 1, -1))
        self.assertFalse(self.markers())

    def test_removed_head_and_boundary_do_not_reactivate_finished_gap(self):
        self.refresh(page(8), page(6))
        self.refresh(page(7), page(4))
        self.assertIn("id=5&", self.calls[1])
        self.refresh(page(7), page(1, is_end=True))
        self.assertIn("id=3&", self.calls[1])
        self.assertFalse(self.markers())
        self.assertEqual(self.refresh(page(7)), 0)
        self.assert_ids(*range(8, 1, -1))

    def test_rolled_out_old_boundary_is_not_republished_with_earlier_rows(self):
        self.store.history = 4
        self.refresh(page(8), page(6))
        self.assert_ids(8, 7, 6, 5)
        self.assertEqual(self.refresh(page(8), page(4)), 2)
        self.assertEqual(self.refresh(page(8), page(2)), 0)
        self.assertFalse(self.markers())

    def test_missing_timestamps_can_use_boundary_identity(self):
        self.store.save([Item(notice(2).id, extra={"kind": "notification", "entry": "reply"})])
        for n in (6, 4, 2):
            self.refresh(page(8), page(n, items=[row(n, ts=0), row(n - 1, ts=0)]))
        self.assertEqual({i.id for i in self.store.load()}, {notice(n).id for n in range(2, 9)})
        self.assertFalse(self.markers())

    def test_unrepresentable_historical_timestamp_falls_back_to_id(self):
        previous = notice(2)
        previous.published = datetime.min
        self.store.save([previous])
        self.refresh(page(8), page(6))
        self.assertEqual(self.markers()["reply"]["until"], 0)
        self.refresh(page(8), page(4))
        self.assertEqual(self.refresh(page(8), page(2)), 0)
        self.assertFalse(self.markers())

    def test_temporarily_reduced_budget_keeps_existing_gap_but_does_not_skip_newer_rows(self):
        self.refresh(page(8), page(6))
        self.options["max_pages"] = 1
        self.refresh(page(12))
        self.options["max_pages"] = 2
        self.refresh(page(12), page(10))
        self.assertIn("id=11&", self.calls[1])
        for n in (8, 6, 4, 2):
            self.refresh(page(12), page(n))
            self.assertIn(f"id={n + 1}&", self.calls[1])
        self.assertFalse(self.markers())
        self.assert_ids(*range(12, 1, -1))

    def test_equal_timestamps_and_different_cursor_ids_are_distinct(self):
        self.refresh(page(8), page(6, cursor={"id": "5", "time": START + 7}))
        self.refresh(page(8), page(4, cursor={"id": "3", "time": START + 7}))
        self.refresh(page(8), page(2, items=[row(15, ts=START + 2), row(2), row(1)]))
        self.assertIn("id=3&", self.calls[1])
        self.assertIn(notice(15).id, {i.id for i in self.store.load()})
        self.assertNotIn(notice(1).id, {i.id for i in self.store.load()})
        self.assertFalse(self.markers())

    def test_tied_timestamp_can_trim_latest_id_even_with_an_existing_category_head(self):
        self.store.history = 1

        def single(n):
            return page(n, items=[row(n, ts=START + min(n, 8))], cursor=cursor(n))

        self.refresh(single(8), single(7))
        self.refresh(single(9), single(8))
        self.assert_ids(8)
        self.assertEqual(self.markers()["reply"]["recent_id"], notice(9).id)
        self.refresh(single(9), single(6))
        self.assertIn("id=7&", self.calls[1])
        self.assertEqual(self.markers()["reply"]["cursor"], cursor(6))

    def test_bootstrap_force_one_page_terminal_and_already_connected_have_no_new_gap(self):
        self.refresh(page(8), page(6), force=True)
        self.assertFalse(self.markers())
        self.store.save([])
        self.refresh(page(8), page(6))
        self.assertFalse(self.markers())
        for last in (page(6, is_end=True), page(6, cursor=None), page(6, items=[row(6), row(2)])):
            self.store.save([notice(2)])
            self.refresh(page(8), last)
            self.assertFalse(self.markers())
        self.store.save([notice(2)])
        self.options["max_pages"] = 1
        self.refresh(page(8))
        self.assertFalse(self.markers())

    def test_interrupted_fetch_does_not_change_cursor_or_latest_items(self):
        self.refresh(page(8), page(6))
        previous = self.store.load()
        for problem in (RuntimeError("offline"), StopRequested()):
            with self.subTest(problem=problem), self.assertRaises(type(problem)):
                self.refresh(page(9), problem)
            self.assertEqual(self.store.load(), previous)
        self.assertEqual(self.refresh(page(9), page(4)), 3)
        self.assertIn("id=5&", self.calls[1])

    def test_distinct_prefetched_categories_preserve_success_and_existing_digests(self):
        self.options["entry_name"] = "all"
        digest = Item("bilibili:imgdigest:local", published=datetime.fromtimestamp(START + 99),
                      extra={"kind": "image_digest", "entry": "reply", "digest_ids": ["bilibili:1"]})
        self.store.save(sorted([digest, notice(2), notice(1, "at"), notice(4, "love")],
                               key=sort_key, reverse=True))
        first = [page(14, "love"), page(8), page(5, "at")]
        self.refresh(first, page(12, "love"), page(6), page(3, "at"))
        self.assertIn("Promise.all", self.calls[0])
        self.assertEqual(set(self.markers()), {"reply", "love", "at"})
        self.refresh(first, page(10, "love"), RuntimeError("offline"), page(1, "at"))
        self.assertIn("id=11&like_time=", self.calls[1])
        self.assertIn("id=5&reply_time=", self.calls[2])
        self.assertIn("id=2&at_time=", self.calls[3])
        self.assertIn("offline", self.log)
        self.assertEqual(set(self.markers()), {"reply", "love"})
        self.assertEqual(self.markers()["love"]["cursor"], cursor(9))
        self.assertEqual(self.markers()["reply"]["cursor"], cursor(5))
        self.assertEqual(self.store.load()[0], digest)

    def test_latest_likes_repeat_but_regular_pages_control_resume(self):
        self.options["entry_name"] = "love"
        self.store.save([notice(2, "love")])
        latest = row(8, "love", counts=4)
        first = page(8, "love", items=[latest, row(8, "love"), row(7, "love")], latest_count=1)
        for n in (6, 4, 2):
            self.refresh(first, page(n, "love", items=[row(8, "love"), row(n, "love"),
                                                       row(n - 1, "love")], latest_count=1))
            self.assertIn(f"id={n + 1}&like_time=", self.calls[1])
            self.assertEqual(self.store.load()[0].extra["counts"], 4)
        self.assertFalse(self.markers())
        self.assertEqual(len(self.store.load()), 7)

    def test_repeated_page_does_not_claim_completion(self):
        self.refresh(page(8), page(6))
        self.options["max_pages"] = 5
        self.refresh(page(8), page(8, cursor=cursor(5)))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.markers()["reply"]["cursor"], cursor(7))

    def test_rejected_or_ignored_saved_cursor_falls_back_to_fresh_cursor(self):
        for stale in ({"ok": False, "code": -400}, {"ok": True, "items": []}, page(8)):
            with self.subTest(response=stale):
                self.store.save([notice(2)])
                self.refresh(page(8), page(6))
                self.refresh(page(8), stale)
                self.assertEqual(self.markers()["reply"]["cursor"], cursor(7))
                self.refresh(page(8), page(6))
                self.assertEqual(self.markers()["reply"]["cursor"], cursor(5))
                self.refresh(page(8), page(4))
                self.assert_ids(*range(8, 1, -1))

    def test_first_scan_cannot_commit_a_disconnected_prefix_on_cursor_failure(self):
        self.options["max_pages"] = 4
        for broken in (page(8), page(6, cursor={"time": "bad"}), {"ok": False, "code": -400},
                       {"ok": True, "items": [], "cursor": cursor(5)}, page(6, latest_count=42)):
            with self.subTest(broken=broken), self.assertRaises(RuntimeError):
                self.refresh(page(8), broken)
            self.assert_ids(2)
        self.assertEqual(self.refresh(page(8), page(6), page(4), page(2, items=[row(2)])), 6)

    def test_moved_like_does_not_count_as_an_old_overlap(self):
        self.options["entry_name"] = "love"
        self.store.save([notice(2, "love")])
        first = page(8, "love", items=[row(2, "love", ts=START + 9, counts=12),
                                      row(8, "love"), row(7, "love")])
        self.refresh(first, page(6, "love"))
        self.assertEqual(self.markers()["love"]["cursor"], cursor(5))
        self.refresh(first, page(4, "love"))
        self.refresh(first, page(1, "love", is_end=True))
        self.assertFalse(self.markers())
        self.assertEqual(self.store.load()[0].extra["counts"], 12)
        self.assertEqual(len(self.store.load()), 7)

    def test_only_an_earlier_notification_of_this_category_starts_a_gap(self):
        self.store.save([notice(1, "love"), notice(2, "at")])
        self.refresh(page(8), page(6))
        self.assertFalse(self.markers())

    def test_burst_in_sibling_category_cannot_evict_an_unfinished_scan(self):
        self.store.history = 4
        self.store.save([notice(2), notice(1, "at")])
        self.options["entry_name"] = "all"
        first = [{"ok": True, "items": []}, page(108), page(8, "at")]
        self.refresh(first, page(106), page(6, "at"))
        self.assert_ids(108, 107, 106, 105)
        self.assertEqual(set(self.markers()), {"reply", "at"})
        self.refresh(first, page(104), page(4, "at"))
        self.assertIn("id=5&at_time=", self.calls[2])
        self.refresh(first, page(2), page(2, "at"))
        self.assertIn("id=3&at_time=", self.calls[2])
        self.assert_ids(108, 107, 106, 105)
        self.assertFalse(self.markers())

    def test_forced_rescan_does_not_hide_older_unfinished_progress(self):
        self.refresh(page(8), page(6))
        self.refresh(page(10), page(8), force=True)
        self.refresh(page(10), page(4))
        self.assertIn("id=5&", self.calls[1])
        self.assert_ids(*range(10, 1, -1))

    def test_invalid_saved_cursor_recovers_from_recent_page_without_resetting_boundary(self):
        self.refresh(page(8), page(6))
        old = self.store.load()
        old[0].extra["scan_gap"]["cursor"] = {"id": [], "time": "bad"}
        self.store.save(old)
        self.refresh(page(8), page(6))
        self.assertIn("id=7&", self.calls[1])
        self.refresh(page(8), page(4))
        self.assertIn("id=5&", self.calls[1])
        self.assert_ids(*range(8, 1, -1))
