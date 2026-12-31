"""用临时状态和 RSS 回放知乎通知，刷新之间不共享 provider 实例。"""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli
from localrss.config import load_config
from localrss.providers import zhihu
from localrss.store import Store

START = 1_790_000_000
HOUR = 3600
ANSWER = "https://www.zhihu.com/answer/42"
ARTICLE = "https://zhuanlan.zhihu.com/p/43"


def notice(n, verb="喜欢了你的评论", link=ANSWER, count=1, actor=""):
    return zhihu._notification_item({
        "id": str(n), "created": START + n, "verb": verb,
        "actor": actor or f"用户{n}", "merge_count": count,
        "target_link": link, "target_text": "原文" if link else "该内容被删除",
    }, "all")


class NotificationDigestTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = root / "config.yaml"
        config.write_text(
            "feeds:\n  - id: bell\n    type: zhihu\n"
            "    options: {mode: notifications, like_digest_hours: 6}\n"
        )
        self.cfg = load_config(config)
        self.feed = self.cfg.feeds[0]
        self.state = Store(root / "state/bell.json")

    def refresh(self, hour, *items, force=False, dropped=0):
        provider = cli._make_provider(self.feed, self.cfg)
        provider.setup = Mock()
        provider.fetch = Mock(return_value=list(items))
        with patch.object(zhihu.time, "time", return_value=START + hour * HOUR):
            result = cli._run_feed(self.feed, self.cfg, None, force=force, provider=provider)
        self.entries = ET.parse(result["path"]).findall("channel/item")
        self.ids = [i.findtext("guid") for i in self.entries]
        self.assertEqual(result["dropped"], dropped)
        return result

    def test_follows_wait_from_first_notice_and_keep_profile_links(self):
        old = notice(1, "关注了你", "/people/old")
        self.state.save([old])
        self.refresh(1)
        first = notice(2, "关注了你", "/people/first", actor="甲<&")
        second = notice(3, "关注了你", "/people/second", count=2)
        self.assertFalse(self.refresh(2, first)["changed"])
        self.assertFalse(self.refresh(7, second)["changed"])
        self.assertEqual(self.ids, [old.id])
        self.assertEqual(self.refresh(8)["new_visible"], 1)
        summary = self.entries[0]
        self.assertEqual(summary.findtext("title"), "新增 3 位关注者")
        self.assertEqual(summary.findtext("link"), zhihu.NOTIFICATIONS_PAGE)
        for text in (first.link, second.link, "甲&lt;&amp;", "用户3"):
            self.assertIn(text, summary.findtext("description"))
        self.assertNotIn(old.link, summary.findtext("description"))
        self.assertFalse(self.refresh(15, first, second, force=True)["changed"])

    def test_follows_share_like_deadline_but_not_like_count(self):
        self.refresh(1, notice(1))
        self.refresh(2, notice(2, count=3))
        self.refresh(7, notice(3, "关注了你", ""), notice(4, "关注了你的问题"),
                     notice(5, "回复了你的评论"))
        self.assertEqual(self.ids, ["zhihu-notif:5", "zhihu-notif:4", "zhihu-notif:1"])
        self.assertEqual(self.refresh(8)["new_visible"], 1)
        summary = self.entries[0]
        self.assertEqual(summary.findtext("title"), "收到 3 个赞，新增 1 位关注者")
        self.assertEqual(summary.findtext("link"), zhihu.NOTIFICATIONS_PAGE)
        for text in (ANSWER, "用户2", "用户3"):
            self.assertIn(text, summary.findtext("description"))

    def test_filtered_follows_and_disabled_digest(self):
        self.feed.exclude_keywords = ["忽略"]
        self.refresh(1, notice(1, "关注了你", "/people/skip", actor="忽略"),
                     notice(2, "关注了你", "/people/keep"), dropped=1)
        self.refresh(7, dropped=1)
        self.assertEqual(self.entries[0].findtext("title"), "新增 1 位关注者")
        self.assertNotIn("忽略", self.entries[0].findtext("description"))
        self.feed.options["like_digest_hours"] = 0
        result = self.refresh(8, notice(3, "关注了你", "/people/new"), dropped=1)
        self.assertEqual(result["new_visible"], 1)
        self.assertIn("zhihu-notif:3", self.ids)

    def test_repeat_waits_and_comments_bypass_even_during_force(self):
        self.assertEqual(self.refresh(1, notice(1))["new_visible"], 1)
        result = self.refresh(2, notice(2, link="https://www.zhihu.com/question/1/answer/42?x=1"))
        self.assertFalse(result["changed"])
        self.assertEqual(result["new_visible"], 0)
        result = self.refresh(3, notice(3, "回复了回答下你的评论"), notice(4, "评论了你的回答"),
                              notice(5, "赞同了你的回答"), force=True)
        self.assertEqual(result["new_visible"], 2)
        self.assertEqual(self.ids, ["zhihu-notif:4", "zhihu-notif:3", "zhihu-notif:1"])
        self.assertFalse(self.refresh(7, notice(5, "赞同了你的回答", count=3))["changed"])
        due = self.refresh(8)
        self.assertEqual((due["new_visible"], due["derived"], due["added"]), (1, 1, 0))
        self.assertEqual(self.entries[0].findtext("title"), "收到 4 个赞：原文")
        self.assertEqual(self.entries[0].findtext("link"), ANSWER)
        old_ids = self.ids
        self.assertFalse(self.refresh(9, notice(5, "赞同了你的回答", count=4))["changed"])
        self.assertEqual(self.ids, old_ids)
        self.assertFalse(self.refresh(10, notice(6))["changed"])
        self.assertEqual(self.refresh(16)["new_visible"], 1)
        self.assertEqual(self.ids[1:], old_ids)

    def test_existing_history_stays_and_multiple_targets_share_one_weekly_digest(self):
        self.feed.options["like_digest_hours"] = 7 * 24
        self.state.save([notice(3, link=ARTICLE), notice(2), notice(1)])
        self.assertEqual(self.refresh(1)["new_visible"], 0)
        self.assertEqual(len(self.ids), 3)
        history = self.ids
        start = 2
        due = start + 7 * 24
        self.assertFalse(self.refresh(start, notice(4, actor="甲<&"))["changed"])
        self.assertFalse(self.refresh(start + 6)["changed"])
        self.assertFalse(self.refresh(due - 1, notice(5, "赞同了你的文章", ARTICLE))["changed"])
        self.assertEqual(self.ids, history)
        self.assertEqual(self.refresh(due)["new_visible"], 1)
        self.assertEqual(self.ids[1:], history)
        summary = self.entries[0]
        self.assertEqual(summary.findtext("title"), "收到 2 个赞：2 条内容")
        for text in (ANSWER, ARTICLE, "甲&lt;&amp;", "用户5"):
            self.assertIn(text, summary.findtext("description"))
        self.assertFalse(self.refresh(due + 1)["changed"])

    def test_first_batch_deleted_targets_and_disabled_option(self):
        self.refresh(1, notice(4, link=""), notice(3, link=""), notice(2), notice(1))
        self.assertEqual(self.ids, ["zhihu-notif:4", "zhihu-notif:3", "zhihu-notif:1"])
        self.feed.options["like_digest_hours"] = 0
        self.assertEqual(self.refresh(2, notice(5))["new_visible"], 2)
        self.assertFalse(self.refresh(3)["changed"])
        self.assertNotIn("zhihu-notif:2", self.ids)
        self.assertIn("zhihu-notif:5", self.ids)

    def test_full_history_stays_quiet_and_pending_survives_new_comments(self):
        self.feed.history = 3
        self.state.save([notice(3), notice(2), notice(1)])
        self.refresh(1)
        self.assertFalse(self.refresh(2, notice(4))["changed"])
        self.assertEqual(self.refresh(3, *(notice(i, "评论了你的回答") for i in (5, 6, 7)))["new_visible"], 3)
        self.assertEqual(self.refresh(8)["new_visible"], 1)
        self.assertIn("用户4", self.entries[0].findtext("description"))
        self.assertFalse(self.refresh(9)["changed"])

    def test_filtered_likes_do_not_show_up_in_the_digest(self):
        self.feed.exclude_keywords = ["忽略"]
        self.refresh(1, notice(1))
        self.refresh(2, notice(2, actor="忽略"), notice(3), dropped=1)
        self.refresh(8, dropped=1)
        self.assertNotIn("忽略", self.entries[0].findtext("description"))
        self.assertIn("用户3", self.entries[0].findtext("description"))

    def test_digest_does_not_displace_notification_probe(self):
        provider = zhihu.ZhihuProvider({"mode": "notifications", "limit": 2, "probe_limit": 1})
        head = notice(2)
        head.extra.update(full_scan_at=START, scan_limit=2)
        provider.previous_items = [zhihu._like_digest([head], START + 1), head, notice(1)]
        provider._fetch_page = Mock(return_value={"items": [
            dict(id="2", created=START + 2, verb="喜欢了你的评论", actor="用户2",
                 merge_count=1, target_link=ANSWER, target_text="原文"),
        ]})
        with patch.object(zhihu.time, "time", return_value=START + 2):
            self.assertEqual(provider._probe_limit(), 1)
            result = provider._probe_notifications(None, {head.id}, "all")
        self.assertEqual([i.id for i in result], [head.id])
