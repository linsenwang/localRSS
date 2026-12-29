"""用独立的临时目录反复刷新，覆盖聚合与分页同时遇到窗口边界的情形。"""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli
from localrss.config import load_config
from localrss.providers import zhihu
from localrss.store import Store


START = 1_790_000_000
ACTIVITIES = zhihu.API.format(token="example")


def notification(n, *, reply=False):
    return {
        "id": str(n), "created": START + n, "actor": f"用户{n}",
        "verb": "回复了你的评论" if reply else "赞同了你的回答",
        "target_link": "https://www.zhihu.com/answer/42", "target_text": "原文",
        "text": "新回复" if reply else "",
    }


def activities(n, *, page=1, end=False):
    return {
        "items": [{"created": START + i, "title": f"动态{i}"} for i in (n, n - 1)],
        "next": f"{ACTIVITIES}?offset={START + n - 1}&page_num={page + 1}",
        "is_end": end,
    }


class RefreshCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(redirect_stdout(StringIO()))
        path = root / "config.yaml"
        path.write_text(
            "feeds:\n  - id: test\n    type: zhihu\n"
            "    options: {token: example, fulltext: false, max_pages: 2, list_retries: 0}\n"
        )
        self.cfg = load_config(path)
        self.feed = self.cfg.feeds[0]
        self.store = Store(self.cfg.state_dir / "test.json")

    def refresh(self, *pages, hour=1, force=False):
        provider = cli._make_provider(self.feed, self.cfg)
        provider.setup = Mock()
        provider._fetch_page = Mock(side_effect=pages)
        self.bridge = Mock(spec=zhihu.Bridge)
        self.bridge.evaluate.return_value = {"ok": True}
        with patch.object(zhihu.time, "time", return_value=START + hour * 3600):
            result = cli._run_feed(self.feed, self.cfg, self.bridge, force=force, provider=provider)
        self.urls = [call.args[1] for call in provider._fetch_page.call_args_list]
        self.assertLessEqual(len(self.urls), self.feed.options["max_pages"])
        self.entries = ET.parse(result["path"]).findall("channel/item")
        self.titles = [item.findtext("title") for item in self.entries]
        self.state = self.store.load()
        return result


class LikeWindowTests(RefreshCase):
    def setUp(self):
        super().setUp()
        self.feed.history = 3
        self.feed.options.update(mode="notifications", like_digest_hours=6)

    def test_consecutive_notification_bursts_share_one_pending_scan(self):
        self.feed.history = 30
        self.feed.options.update(limit=2, like_digest_hours=0)

        def page(n):
            return {"items": [notification(n), notification(n - 1)],
                    "next": f"{zhihu.NOTIFICATIONS_API}?limit=2&offset={START + n - 1}&entry_name=all"}

        self.refresh({"items": [notification(2)]})
        self.assertEqual(self.refresh(page(8), page(6))["pending_scans"], 1)
        self.assertEqual(self.refresh(page(14), page(12))["pending_scans"], 1)
        for n in (10, 8, 6, 4, 2):
            result = self.refresh(page(14), page(n))
            self.assertEqual(self.urls[1], page(n + 2)["next"])
            self.assertEqual(result["pending_scans"], 1 if n > 2 else 0)
        self.assertEqual([i.id for i in self.state], [f"zhihu-notif:{n}" for n in range(14, 1, -1)])

    def test_digest_and_new_reply_both_survive_the_same_refresh(self):
        self.refresh({"items": [notification(1)]})
        self.refresh({"items": [notification(2), notification(1)]}, hour=2)
        mixed = {"items": [notification(i, reply=i == 3) for i in range(5, 0, -1)]}
        result = self.refresh(mixed, hour=8)
        self.assertEqual((result["new_visible"], result["derived"]), (2, 1))
        self.assertEqual(self.titles, ["收到 3 个赞：原文", "用户3 回复了你的评论：原文",
                                       "用户1 赞同了你的回答：原文"])
        self.assertIn("新回复", self.entries[1].findtext("description"))
        for hour in (9, 16):
            result = self.refresh(mixed, hour=hour)
            self.assertFalse(result["changed"])
            self.assertEqual(result["new_visible"], 0)
            self.assertEqual(len(self.entries), 3)

    def test_large_digest_has_bounded_raw_history_and_does_not_requeue(self):
        self.refresh({"items": [notification(1)]})
        likes = {"items": [notification(i) for i in range(101, 0, -1)]}
        self.refresh(likes, hour=2)
        self.assertEqual(self.refresh(likes, hour=8)["derived"], 1)
        self.assertEqual(self.titles[0], "收到 100 个赞：原文")
        for hour in (9, 10, 16):
            result = self.refresh(likes, hour=hour, force=hour == 10)
            self.assertFalse(result["changed"])
            if hour != 10:
                self.assertEqual((result["added"], result["archived"]), (0, 0))
            self.assertFalse(any("like_pending_since" in i.extra for i in self.state))
            self.assertLessEqual(len(self.state), self.feed.history * 2)
        # 普通通知更新后，已经滚出原始通知窗口的隐藏记录也会淘汰。
        self.refresh({"items": [notification(i, reply=True) for i in (30003, 30002, 30001)]}, hour=17)
        self.assertEqual(len(self.state), self.feed.history)
        self.assertTrue(all("回复" in title for title in self.titles))

    def test_badge_recheck_includes_compacted_rows(self):
        self.refresh({"items": [notification(1)]})
        likes = {"items": [notification(i) for i in range(6, 0, -1)]}
        self.refresh(likes, hour=2)
        self.refresh(likes, hour=8)
        self.feed.options.update(clear_badge=True, limit=6)
        self.assertEqual(self.refresh(likes, hour=9)["added"], 0)
        self.bridge.evaluate.assert_called_once()
        script = self.bridge.evaluate.call_args.args[0]
        self.assertIn("limit=6&offset=0", script)
        for i in range(6, 0, -1):
            self.assertIn(f'"zhihu-notif:{i}"', script)

    def test_filtered_likes_only_fill_the_raw_window(self):
        self.feed.exclude_keywords = ["忽略"]
        self.refresh({"items": [notification(1)]})
        ignored = [dict(notification(i), actor="忽略") for i in range(100, 2, -1)]
        page = {"items": ignored + [notification(2, reply=True), notification(1)]}
        for hour in (2, 8, 16):
            result = self.refresh(page, hour=hour)
            self.assertEqual((result["derived"], result["dropped"]), (0, 3))
            self.assertLessEqual(len(self.state), self.feed.history * 2)
            self.assertFalse(any("like_pending_since" in i.extra for i in self.state))
            self.assertEqual(self.titles, ["用户2 回复了你的评论：原文", "用户1 赞同了你的回答：原文"])

    def test_new_reply_gets_last_slot_before_overdue_digest(self):
        self.feed.history = 1
        self.refresh({"items": [notification(1)]})
        self.refresh({"items": [notification(2)]}, hour=2)
        mixed = {"items": [notification(3, reply=True), notification(2)]}
        self.assertEqual(self.refresh(mixed, hour=8)["derived"], 0)
        self.assertEqual(self.titles, ["用户3 回复了你的评论：原文"])
        self.assertEqual(self.refresh(mixed, hour=9)["derived"], 1)
        self.assertEqual(self.titles, ["收到 1 个赞：原文"])
        self.assertFalse(self.refresh(mixed, hour=16)["changed"])

    def test_newest_reply_uses_the_only_slot_without_losing_recent_likes(self):
        self.feed.history = 1
        self.refresh({"items": [notification(1)]})
        page = {"items": [notification(i, reply=i == 5) for i in range(5, 0, -1)]}
        self.refresh(page, hour=2)
        self.assertEqual(self.titles, ["用户5 回复了你的评论：原文"])
        self.assertEqual(sum("like_pending_since" in i.extra for i in self.state), 3)
        self.assertEqual(self.refresh(page, hour=8)["derived"], 1)
        self.assertEqual(self.titles, ["收到 3 个赞：原文"])
        self.assertFalse(self.refresh(page, hour=16)["changed"])

    def test_legacy_digest_uses_existing_member_flags(self):
        members = [zhihu._notification_item(notification(i), "all") for i in (5, 4)]
        digest = zhihu._like_digest(members, START + 100)
        digest.extra = {"kind": zhihu.LIKE_DIGEST}
        for member in members:
            member.extra["like_digest_id"] = digest.id
        self.store.save([digest, *members])
        rows = {"items": [notification(5), notification(4), notification(3, reply=True)]}
        result = self.refresh(rows, hour=8)
        self.assertEqual(result["new_visible"], 1)
        self.assertEqual(self.titles, [digest.title, "用户3 回复了你的评论：原文"])
        self.assertFalse(self.refresh(rows, hour=16)["changed"])

    def test_legacy_digest_without_raw_rows_cannot_regenerate_its_guid(self):
        like = zhihu._notification_item(notification(5), "all")
        digest = zhihu._like_digest([like], START + 100)
        digest.extra = {"kind": zhihu.LIKE_DIGEST}
        self.store.save([digest])
        for hour in (8, 16):
            result = self.refresh({"items": [notification(5)]}, hour=hour)
            self.assertEqual((result["derived"], result["new_visible"]), (0, 0))
            self.assertEqual(self.titles, [digest.title])


class ActivityWindowTests(RefreshCase):
    def seed(self):
        self.refresh({"items": [{"created": START + 2, "title": "动态2"}], "is_end": True})

    def test_page_budget_resumes_gap_and_stops_at_previous_head(self):
        self.seed()
        first, second = activities(8), activities(6, page=2)
        result = self.refresh(first, second)
        self.assertEqual((result["new_visible"], result["pending_scans"]), (4, 1))
        third = activities(4, page=3)
        self.assertEqual(self.refresh(first, third)["new_visible"], 2)
        self.assertEqual(self.urls[1], second["next"])
        result = self.refresh(first, activities(2, page=4))
        self.assertFalse(result["changed"])
        self.assertEqual(result["pending_scans"], 0)
        self.assertEqual(self.urls[1], third["next"])
        self.assertEqual(self.titles, [f"动态{i}" for i in range(8, 1, -1)])
        self.assertFalse(self.refresh(first)["changed"])
        self.assertEqual(len(self.urls), 1)

    def test_new_head_does_not_starve_backfill(self):
        self.seed()
        second = activities(6, page=2)
        self.refresh(activities(8), second)
        third = activities(4, page=3)
        self.assertEqual(self.refresh(activities(9), third)["new_visible"], 3)
        self.assertEqual(self.urls[1], second["next"])
        self.assertEqual(sum(bool(i.extra.get("scan_gap")) for i in self.state), 1)
        self.assertEqual(self.refresh(activities(10), activities(2, page=4))["new_visible"], 1)
        self.assertEqual(self.urls[1], third["next"])
        self.assertEqual(self.titles, [f"动态{i}" for i in range(10, 1, -1)])
        self.assertFalse(any("scan_gap" in i.extra for i in self.state))
        self.assertFalse(self.refresh(activities(10))["changed"])

    def test_second_burst_keeps_the_original_boundary(self):
        self.seed()
        self.refresh(activities(8), activities(6, page=2))
        first = activities(14)
        previous = activities(12, page=2)
        self.refresh(first, previous)
        for page, n in enumerate((10, 8, 6, 4, 2), 3):
            current = activities(n, page=page)
            self.refresh(first, current)
            self.assertEqual(self.urls[1], previous["next"])
            previous = current
        self.assertEqual(self.titles, [f"动态{i}" for i in range(14, 1, -1)])
        self.assertFalse(self.refresh(first)["changed"])

    def test_edit_of_the_current_head_moves_the_gap_to_the_retained_version(self):
        self.seed()
        first, second = activities(8), activities(6, page=2)
        first["items"][0].update(target_type="answer", target_id="42", question_id="3", updated=1)
        self.refresh(first, second)
        old_id = self.state[0].id
        first["items"][0]["updated"] = 2
        self.assertEqual(self.refresh(first, second)["new_visible"], 0)
        self.assertNotIn(old_id, {i.id for i in self.state})
        self.assertEqual([i.id for i in self.state if i.extra.get("scan_gap")], [self.state[0].id])
        self.assertEqual(self.refresh(first, activities(4, page=3))["new_visible"], 2)
        self.assertEqual(self.urls[1], second["next"])

    def test_equal_timestamp_does_not_end_backfill_above_boundary_id(self):
        self.seed()
        first, second, third = activities(8), activities(6, page=2), activities(4, page=3)
        for page in (first, second, third):
            for row in page["items"]:
                row["created"] = START + 2
        self.refresh(first, second)
        self.assertEqual(self.refresh(first, third)["new_visible"], 2)
        self.refresh(first, activities(2, page=4))
        self.assertEqual(set(self.titles), {f"动态{i}" for i in range(8, 1, -1)})
        self.assertFalse(any("scan_gap" in i.extra for i in self.state))

    def test_stalled_cursor_does_not_repeat_a_page_or_forget_progress(self):
        self.seed()
        first, second = activities(8), activities(6, page=2)
        self.refresh(first, second)
        self.feed.options["max_pages"] = 3
        stalled = dict(second, next=f"{ACTIVITIES}?page_num=3&offset={START + 5}")
        self.assertFalse(self.refresh(first, stalled)["changed"])
        self.assertEqual(len(self.urls), 2)
        self.refresh(first, activities(4, page=3), activities(2, page=4))
        self.assertEqual(self.urls[1], second["next"])
        self.assertEqual(self.titles, [f"动态{i}" for i in range(8, 1, -1)])

    def test_failed_backfill_keeps_cursor_and_does_not_store_arbitrary_urls(self):
        self.seed()
        first, second = activities(8), activities(6, page=2)
        second["next"] = second["next"].replace("https:", "http:") + "&private=discard"
        self.refresh(first, second)
        state = self.store.path.read_text()
        self.assertNotIn("private=discard", state)
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.refresh(first, RuntimeError("offline"))
        self.assertEqual(self.store.path.read_text(), state)
        self.refresh(first, activities(4, page=3, end=True))
        self.assertEqual(self.urls[1], activities(6, page=2)["next"])

    def test_invalid_saved_cursor_is_not_requested(self):
        self.seed()
        first = {"items": [{"created": START + 2, "title": "动态2"}],
                 "next": f"{ACTIVITIES}?offset={START + 2}&page_num=2"}
        for cursor in ("https://example.org/?offset=57", "offset=-15", "offset=1&offset=2",
                       "offset=123&page_num=not_a_number", ["invalid"]):
            with self.subTest(cursor=cursor):
                self.state[0].extra["scan_gap"] = {
                    "cursor": cursor, "until": START + 1, "until_id": "zhihu:previous",
                }
                self.store.save(self.state)
                self.assertFalse(self.refresh(first)["changed"])
                self.assertEqual(len(self.urls), 1)
                self.assertNotIn("scan_gap", self.state[0].extra)

        # 被误填为未来时间的旧边界不能把后续每一页都当成过旧的动态。
        self.state[0].extra["scan_gap"] = {
            "cursor": "offset=57&page_num=2", "until": START + 9999, "until_id": "zhihu:previous",
        }
        self.store.save(self.state)
        self.assertEqual(self.refresh(activities(4, end=True))["new_visible"], 2)
        self.assertFalse(any("scan_gap" in i.extra for i in self.state))

    def test_bootstrap_force_and_unrelated_cursor_do_not_start_backfill(self):
        first, second = activities(8), activities(6, page=2)
        self.refresh(first, second)
        self.assertFalse(self.refresh(first)["changed"])
        self.refresh(activities(14), activities(12, page=2), force=True)
        self.assertFalse(self.refresh(activities(14))["changed"])
        self.refresh(activities(20), dict(activities(18), next="https://example.org/?offset=17"))
        self.assertFalse(self.refresh(activities(20))["changed"])
        self.feed.options["max_pages"] = 1
        self.refresh(activities(30))
        self.assertFalse(any("scan_gap" in i.extra for i in self.state))


if __name__ == "__main__":
    unittest.main()
