"""离线回放知乎分页、通知已读检查和历史窗口边界。"""

import json
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli
from localrss.config import load_config
from localrss.models import Item
from localrss.providers import zhihu
from localrss.store import Store


def notification(n, **kwargs):
    return {"id": str(n), "created": 1_790_000_000 + n, "merge_count": 1, **kwargs}


class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.provider = zhihu.ZhihuProvider({
            "mode": "notifications", "limit": 3, "max_pages": 5, "list_retries": 0,
            "probe_limit": 2, "clear_badge": True,
        })
        self.provider._fetch_page = Mock()
        self.bridge = Mock(spec=zhihu.Bridge)
        self.bridge.evaluate.return_value = {"ok": True}

    def refresh(self, *pages):
        self.provider._fetch_page.side_effect = list(pages)
        items = self.provider.fetch(self.bridge, set())
        self.provider.after_save(items, self.bridge)
        return items

    def test_page_overlap_keeps_the_latest_merge_count(self):
        items = self.refresh(
            {"items": [notification(3), notification(2, merge_count=5)],
             "next": "http://www.zhihu.com/p2"},
            {"items": [notification(2), notification(1)], "is_end": True},
        )
        self.assertEqual([i.id for i in items], [f"zhihu-notif:{i}" for i in (3, 2, 1)])
        self.assertEqual(items[1].extra["merge_count"], 5)
        self.bridge.evaluate.assert_called_once()

    def test_incomplete_paging_does_not_clear_or_enable_short_probe(self):
        self.provider.options["max_pages"] = 1
        first = {"items": [notification(i) for i in (3, 2, 1)], "next": "https://www.zhihu.com/p2"}
        items = self.refresh(first)
        self.bridge.evaluate.assert_not_called()
        self.provider.previous_items = items
        self.assertEqual(self.provider._probe_limit(), 0)

        # 下次完整抓取能正常恢复。
        self.refresh(dict(first, is_end=True))
        self.bridge.evaluate.assert_called_once()

    def test_pagination_cycle_stops_before_reloading_page_and_does_not_clear(self):
        self.refresh(
            {"items": [notification(3)], "next": "http://www.zhihu.com/p2"},
            {"items": [notification(2)], "next": self.provider._first_url()},
        )
        self.assertEqual(self.provider._fetch_page.call_count, 2)
        self.bridge.evaluate.assert_not_called()

    def test_incremental_gap_resumes_after_the_known_head_under_the_same_page_budget(self):
        # 旧状态只认识 2；一轮最多 2 页，每页 2 条。第一次刷新只能取得 5～8，
        # 第二轮若在首页「全都已知」时就停，3、4 会永久漏掉。
        options = dict(self.provider.options, limit=2, max_pages=2, probe_limit=1)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(Path(tmp.name) / "bell.json")
        store.save([zhihu._notification_item(notification(2), "all")])

        def page(n):
            return {"items": [notification(n), notification(n - 1)],
                    "next": f"{zhihu.NOTIFICATIONS_API}?limit=2&offset={1790000000 + n - 1}&entry_name=all"}

        for n in (6, 4, 2):
            provider = zhihu.ZhihuProvider(options)
            provider.previous_items = store.load()
            self.assertEqual(provider._probe_limit(), 0)
            provider._fetch_page = Mock(side_effect=[page(8), page(n)])
            items = provider.fetch(self.bridge, {i.id for i in provider.previous_items})
            self.assertEqual(provider._fetch_page.call_count, 2)
            self.assertEqual(provider._fetch_page.call_args.args[1], page(n + 2)["next"])
            merged, added = store.merge_items(provider.previous_items, items, trim_history=provider.trim_history)
            # 已达旧边界后不把更早的 1 当成新通知。
            self.assertEqual(added, {6: 4, 4: 2, 2: 0}[n])
            store.save(merged)
            provider.after_save(items, self.bridge)
            if n > 2:
                self.bridge.evaluate.assert_not_called()
        self.bridge.evaluate.assert_called_once()
        provider.previous_items = store.load()
        self.assertEqual([i.id for i in provider.previous_items],
                         [f"zhihu-notif:{i}" for i in range(8, 1, -1)])
        self.assertEqual(provider._probe_limit(), 1)

    def test_bootstrap_and_force_do_not_schedule_backfill_beyond_the_requested_window(self):
        self.provider.options["max_pages"] = 2
        for previous in ([], [zhihu._notification_item(notification(1), "all")]):
            self.provider.previous_items = previous
            items = self.refresh(
                {"items": [notification(3)], "next": f"{zhihu.NOTIFICATIONS_API}?offset=1790000003"},
                {"items": [notification(2)], "next": f"{zhihu.NOTIFICATIONS_API}?offset=1790000002"},
            )
            self.assertFalse(items[0].extra.get("scan_gap"))
        self.bridge.evaluate.assert_not_called()

    def test_backfill_stops_when_cursor_repeats_with_reordered_query(self):
        head = zhihu._notification_item(notification(8), "all")
        head.extra["scan_gap"] = {"offset": 1790000005, "until": 1790000002}
        self.provider.previous_items = [head]
        self.provider._fetch_page.side_effect = [
            {"items": [notification(8)], "next": f"{zhihu.NOTIFICATIONS_API}?offset=1790000008"},
            {"items": [notification(5)], "next": f"{zhihu.NOTIFICATIONS_API}?offset=1790000005&limit=3"},
        ]
        items = self.provider.fetch(self.bridge, {head.id})
        self.provider.after_save(items, self.bridge)
        self.bridge.evaluate.assert_not_called()
        self.assertEqual(self.provider._fetch_page.call_count, 2)
        self.assertEqual(items[0].extra["scan_gap"], head.extra["scan_gap"])

    def test_missing_id_cannot_collapse_multiple_notices_to_one_guid(self):
        for invalid in (None, "", "   "):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.refresh({"items": [notification(1, id=invalid)]})
        self.bridge.evaluate.assert_not_called()

    def test_activity_pages_normalize_http_and_stop_at_repeated_cursor(self):
        self.provider.options.update(mode="activities", token="person")
        self.provider._fetch_page.side_effect = [
            {"items": [{"created": 3}, {"created": 2}], "next": "http://www.zhihu.com/p2"},
            {"items": [{"created": 2}, {"created": 1}], "next": self.provider._first_url()},
        ]
        items = self.provider.fetch(self.bridge, set())
        self.assertEqual(len(items), 3)
        self.assertEqual(self.provider._fetch_page.call_args.args[1], "https://www.zhihu.com/p2")

    def test_prefetched_probe_that_expired_does_not_replace_a_full_scan(self):
        rows = [notification(i) for i in (3, 2, 1)]
        provider = zhihu.ZhihuProvider(self.provider.options)
        provider.previous_items = [zhihu._notification_item(r, "all") for r in rows]
        provider.previous_items[0].extra.update(full_scan_at=1, scan_limit=3)
        provider._first_page = {"items": rows[:2], "_probe": 2}
        self.bridge.evaluate.return_value = {"ok": True, "items": rows}
        with patch.dict(zhihu._AVATAR_CACHE, {"me": "me.jpg"}):
            items = provider.fetch(self.bridge, {i.id for i in provider.previous_items})
        self.assertEqual(len(items), 3)
        self.assertIn("limit=3&offset=0", self.bridge.evaluate.call_args.args[0])

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 在本地回放浏览器脚本")
    def test_badge_rechecks_more_than_just_the_first_notification(self):
        self.refresh({"items": [notification(3), notification(2)]})
        script = self.bridge.evaluate.call_args.args[0]
        # 始终用模拟的 fetch；第一条不变，第二条刚有新的合并或被插入。
        harness = """
        const location = {hostname: 'www.zhihu.com'};
        async function check(second) {
          const read = [];
          const fetch = async (url, options) => {
            if (options.method === 'POST') read.push(url);
            const data = url.startsWith('/api/v4/me')
              ? {default_notifications_count: 1, follow_notifications_count: 0,
                 vote_thank_notifications_count: 0}
              : {data: [{id: '3', merge_count: 1, create_time: 1790000003}, second]};
            return {ok: true, json: async () => data};
          };
          const result = await __SCRIPT__;
          return [result.ok, read.length];
        }
        const before = {id: '2', merge_count: 1, create_time: 1790000002};
        Promise.all([before, {...before, merge_count: 2}, {...before, id: '4'}].map(check))
          .then(result => console.log(JSON.stringify(result)));
        """.replace("__SCRIPT__", script)
        result = subprocess.run(["node", "-"], input=harness, text=True,
                                check=True, capture_output=True, timeout=10)
        self.assertEqual(json.loads(result.stdout), [[True, 1], [False, 0], [False, 0]])


def answer(version, created=1000):
    return Item(
        f"answer-{version}-{created}", link="https://www.zhihu.com/question/1/answer/2",
        published=datetime.fromtimestamp(created),
        content="<p>回答</p><p>相同摘要</p>",
        extra={"type": "answer", "updated": version},
    )


class HistoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.yaml"
        path.write_text("feeds:\n  - {id: test, type: zhihu, options: {token: test}}\n")
        self.cfg = load_config(path)
        self.feed = self.cfg.feeds[0]
        self.store = Store(path.parent / "state/test.json")

    def refresh(self, *items, hour=1, fail=False, body=None):
        provider = cli._make_provider(self.feed, self.cfg)
        provider.setup = Mock()
        provider.fetch = Mock(return_value=list(items))
        provider._fulltext_with_retry = Mock(return_value=body or f"<p>第 {hour} 轮全文</p>")
        if fail:
            provider._fulltext_with_retry.side_effect = RuntimeError("offline")
        with (patch.object(zhihu.time, "time", return_value=1_790_000_000 + hour * 3600),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.result = cli._run_feed(self.feed, self.cfg, None, provider=provider)
        self.state = self.store.load()
        self.xml = Path(self.result["path"]).read_text()
        self.calls = provider._fulltext_with_retry.call_count

    def test_failed_first_version_does_not_claim_an_unpublished_fingerprint(self):
        self.refresh(answer(1100), fail=True)
        self.assertEqual(self.result["held"], 1)
        self.assertEqual(self.store.seen_content(), {})
        self.refresh(answer(1200), hour=2)
        self.assertEqual((self.result["new_visible"], self.calls), (1, 1))
        self.assertIn("第 2 轮全文", self.xml)
        self.refresh(answer(1200), hour=3)
        self.assertEqual((self.result["new_visible"], self.calls), (0, 0))

    def test_failed_first_version_already_registered_by_an_older_install(self):
        old = answer(1100)
        old.extra["held"] = True
        key = zhihu._dedup_key(old)
        self.store.set_seen_content({key: f"{datetime.now().isoformat()}|{old.id}"})
        self.store.save([old])
        self.refresh(answer(1200))
        self.assertEqual((self.result["new_visible"], self.calls), (1, 1))
        self.assertNotIn(old.id, {i.id for i in self.state})

    def test_earlier_twin_does_not_hide_recorded_publisher(self):
        earlier, owner = answer(1100), answer(1100, created=2000)
        key = zhihu._dedup_key(owner)
        kept, published = zhihu._dedupe_by_content(
            [earlier, owner], {key: f"{datetime.now().isoformat()}|{owner.id}"})
        self.assertEqual(kept, [owner])
        self.assertEqual(zhihu._seen_owner(published[key]), owner.id)

    def test_edit_at_full_history_boundary_updates_original_in_place(self):
        for created in (1000, 2000):
            with self.subTest(created=created):
                self.feed.history = 1
                self.store.set_seen_content({})
                self.store.save([])
                old = answer(1100)
                self.refresh(old)
                self.refresh(answer(1200, created=created), hour=2, fail=True)
                self.assertIn("第 1 轮全文", self.xml)
                self.assertEqual(self.result["held"], 1)
                self.refresh(hour=3)
                self.assertIn("第 3 轮全文", self.xml)
                self.assertEqual(self.result["new_visible"], 0)
                self.assertEqual([i.rss_guid for i in self.state], [old.id])

    def test_unpublished_article_edit_is_never_used_as_a_comparison_baseline(self):
        def article(version):
            return Item(str(version), link="https://zhuanlan.zhihu.com/p/1",
                        content="<p>发表文章</p><p>相同摘要</p>",
                        published=datetime.fromtimestamp(1000),
                        extra={"type": "article", "verb": "post", "updated": version})

        for history in (1, 10):
            with self.subTest(history=history):
                self.feed.history = history
                self.store.set_seen_content({})
                self.store.save([])
                self.refresh(article(1100), body="<p>" + "正文" * 50 + "A</p>")
                before = self.xml
                self.refresh(article(1200), fail=True)
                self.assertEqual(self.result["held"], 1)
                self.refresh(article(1300), body="<p>" + "正文" * 50 + "B</p>")
                self.assertEqual(self.result["new_visible"], 0)
                self.assertEqual(self.result["suppressed"], 1)
                self.assertEqual(self.xml, before)
                self.assertNotIn("1200", {i.id for i in self.state})

    def test_like_burst_larger_than_history_is_fully_queued(self):
        self.feed.history = 3
        self.feed.options.update(mode="notifications", like_digest_hours=6)

        def like(n):
            return zhihu._notification_item(notification(
                n, verb="赞同了你的回答", target_link="https://www.zhihu.com/answer/2",
                target_text="原回答", actor=f"用户{n}"), "all")

        self.store.save([like(n) for n in (3, 2, 1)])
        self.refresh()
        before = self.xml
        self.refresh(*(like(n) for n in (7, 6, 5, 4)), hour=2)
        self.assertEqual(self.result["new_visible"], 0)
        self.assertEqual(self.xml, before)
        self.refresh(hour=8)
        self.assertEqual(self.result["new_visible"], 1)
        self.assertIn("收到 4 个赞", self.xml)
        self.refresh(*(like(n) for n in (7, 6, 5, 4)), hour=9)
        self.assertEqual(self.result["new_visible"], 0)
        self.assertFalse(any("like_pending_since" in i.extra for i in self.state))

    def test_digest_is_deferred_if_new_comment_uses_the_last_slot_at_the_same_second(self):
        self.feed.history = 1
        self.feed.options.update(mode="notifications", like_digest_hours=6)
        self.refresh(zhihu._notification_item(notification(
            1, verb="评论了你的回答", target_link="https://www.zhihu.com/answer/2"), "all"))
        self.refresh(zhihu._notification_item(notification(
            2, verb="赞同了你的回答", target_link="/question/1/answer/2"), "all"), hour=2)
        self.assertEqual(self.result["new_visible"], 0)
        self.refresh(zhihu._notification_item(notification(
            8 * 3600, verb="回复了你的评论", text="刚到的回复"), "all"), hour=8)
        self.assertIn("刚到的回复", self.xml)
        self.assertEqual(self.result["derived"], 0)
        self.refresh(hour=9)
        self.assertIn("收到 1 个赞", self.xml)
        self.assertEqual(self.result["derived"], 1)
        self.refresh(zhihu._notification_item(notification(
            10 * 3600, verb="赞同了你的回答", target_link="//www.zhihu.com/answer/2"), "all"), hour=10)
        self.assertEqual(self.result["new_visible"], 0)


class FetchReliabilityTests(unittest.TestCase):
    def test_activity_body_recovers_held_answer_on_next_page_without_importing_history(self):
        provider = zhihu.ZhihuProvider({"token": "demo", "max_pages": 2})
        row = dict(target_type="answer", question_id="1", target_id="2", created=1000,
                   updated=1100, preview="摘要", answer_html='<p>完整正文</p><img data-original="/pic">')
        newer = dict(row, target_id="3", created=1200)
        held = provider._to_item(row)
        held.extra["held"] = True
        head = provider._to_item(newer)
        provider.previous_items = [head, held]
        provider._fetch_page = Mock(side_effect=[
            {"items": [newer], "next": provider._first_url() + "&cursor=abc"},
            {"items": [row, dict(row, target_id="9")], "is_end": True},
        ])
        provider._fulltext_with_retry = Mock(side_effect=RuntimeError("offline"))
        result = provider.fetch(None, {head.id, held.id})
        self.assertEqual([i.id for i in result], [head.id])
        copy = held.detached()
        provider._enrich_fulltext([copy], None)
        provider._fulltext_with_retry.assert_not_called()
        self.assertTrue(zhihu._has_fulltext(copy))
        self.assertIn("完整正文", copy.content)
        self.assertIn('src="/pic"', copy.content)
        self.assertNotIn("完整正文", held.content)
        stale = held.detached()
        stale.extra["updated"] -= 1
        with redirect_stderr(StringIO()):
            provider._enrich_fulltext([stale], None)
        self.assertFalse(zhihu._has_fulltext(stale))
        provider._fulltext_with_retry.assert_called_once()

    @unittest.skipUnless(shutil.which("node"), "用 Node.js 回放知乎动态响应")
    def test_only_explicitly_complete_free_answers_are_reused(self):
        script = zhihu.EXTRACT_JS.replace("__PAGE_CHECK__", "")
        harness = """
        const base = {type:'answer', content:'<p>正文</p>', content_need_truncated:false}
        const data = [{}, {content_need_truncated:true}, {content_need_truncated:null},
          {paid_info:{type:'paid'}}, {is_collapsed:true}, {type:'article'}]
          .map(o=>({target:{...base,...o}}))
        const fetch = async () => ({ok:true, json:async()=>({data})})
        ;(__SCRIPT__).then(result=>console.log(JSON.stringify(result.items.map(i=>i.answer_html))))
        """.replace("__SCRIPT__", script)
        out = subprocess.run(["node", "-"], input=harness, text=True,
                             check=True, capture_output=True, timeout=10)
        self.assertEqual(json.loads(out.stdout), ["<p>正文</p>", "", "", "", "", ""])

    def test_blocked_detail_is_not_repeated_or_published(self):
        provider = zhihu.ZhihuProvider({"token": "demo", "batch_answers": False})
        item = answer(1100)
        provider._from_fetched_page = Mock(return_value=None)
        provider._goto = Mock(return_value=item.link)
        provider.pause = Mock()
        bridge = Mock(spec=zhihu.Bridge)
        bridge.evaluate.return_value = {"status": 403, "finalUrl": item.link}
        with redirect_stderr(StringIO()):
            provider._enrich_fulltext([item], bridge)
        provider._goto.assert_called_once()
        provider.pause.assert_not_called()
        self.assertFalse(zhihu._has_fulltext(item))

    def test_throttling_and_server_errors_are_not_login_failures(self):
        bridge = Mock(spec=zhihu.Bridge)
        for status, expected in ((200, True), (401, False), (403, False),
                                 (429, None), (500, None), (503, None)):
            with self.subTest(status=status):
                bridge.evaluate.return_value = {"status": status, "logged_in": status == 200}
                self.assertIs(zhihu._logged_in(bridge), expected)

        provider = zhihu.ZhihuProvider({"mode": "notifications", "list_retries": 0})
        bridge.evaluate.side_effect = [
            {"ok": False, "error": "server busy"}, {"status": 503, "logged_in": False},
        ]
        with patch.object(zhihu.time, "sleep") as sleep, self.assertRaisesRegex(RuntimeError, "server busy"):
            provider.fetch(bridge, set())
        sleep.assert_not_called()

    def test_quota_counts_pages_not_unknown_types_or_duplicate_actions(self):
        provider = zhihu.ZhihuProvider({"token": "person", "max_fulltext_per_run": 1})
        provider._fulltext_with_retry = Mock(return_value="<p>正文</p>")
        unsupported = Item("unknown", extra={"type": "video"})
        first, second, third = answer(1100), answer(1200), answer(1300)
        third.link = "https://www.zhihu.com/answer/3"
        with redirect_stdout(StringIO()):
            provider._enrich_fulltext([unsupported, first, third, second], None)
        self.assertTrue(zhihu._publishable(unsupported))
        provider._fulltext_with_retry.assert_called_once()
        self.assertTrue(zhihu._has_fulltext(first))
        self.assertTrue(zhihu._has_fulltext(second))
        self.assertFalse(zhihu._has_fulltext(third))

    def test_empty_or_redirected_body_is_not_locked_as_full_text(self):
        provider = zhihu.ZhihuProvider({"token": "person"})
        url = answer(1100).link
        redirect = "https://www.zhihu.com/question/1/answer/3"
        with redirect_stderr(StringIO()):
            self.assertIsNone(provider._fetched_body(
                "answer", url, {"ok": True, "content": "<script>placeholder</script>"}))
            self.assertIsNone(provider._fetched_body(
                "question", url, {"ok": False, "reason": "未找到页面正文", "finalUrl": redirect}))
        self.assertEqual(provider._fetched_body(
            "question", url, {"ok": False, "reason": "未找到页面正文", "finalUrl": url}), "")
        provider._goto = Mock(return_value=url)
        bridge = Mock(spec=zhihu.Bridge)
        bridge.evaluate.return_value = {
            "hasContent": True, "content": "<p>其他回答</p>", "finalUrl": redirect,
        }
        with self.assertRaisesRegex(RuntimeError, "重定向"):
            provider._from_page(bridge, "answer", url)

    def test_lazy_images_replace_only_the_real_src_attribute(self):
        for tag in ('<img data-actualsrc="real" src="blank">',
                    '<img data-actualsrc="real">',
                    '<img data-original="real" data-actualsrc="small" src="blank">',
                    '<img data-actualsrc="real" />'):
            with self.subTest(tag=tag):
                body = zhihu._clean_zhihu_html(tag)
                self.assertEqual(body.count(' src="real"'), 1)
                self.assertNotIn("blank", body)
                self.assertEqual(zhihu._clean_zhihu_html(body), body)

    def test_unclosed_math_span_does_not_swallow_the_rest_of_the_article(self):
        good = '<span class="ztext-math" data-tex="x"><span>fallback</span></span>'
        bad = '<span class="ztext-math" data-tex="y"><p>后续正文</p>'
        result = zhihu._fix_math(good + bad)
        self.assertIn("equation?tex=x", result)
        self.assertTrue(result.endswith(bad))
        self.assertEqual(zhihu._fix_math(result), result)


class EditDiffTests(unittest.TestCase):
    def test_repeated_characters_do_not_turn_one_replacement_into_a_move(self):
        self.assertEqual(zhihu._edit_chars("甲甲甲甲", "甲乙甲甲"), 1)
        self.assertEqual(zhihu._diff_para("甲甲甲甲", "甲乙甲甲"), "<p>甲〔－甲〕〔＋乙〕甲甲</p>")
        for old, new, count in (("甲乙丙", "甲丙", 1), ("甲丙", "甲乙丙", 1),
                                ("", "新增", 2), ("删除", "", 2), ("不变", "不变", 0)):
            with self.subTest(old=old, new=new):
                self.assertEqual(zhihu._edit_chars(old, new), count)

    def test_only_changed_middle_goes_to_character_diff(self):
        prefix = "相同开头" * 100
        suffix = "相同结尾" * 100
        old, new = prefix + "旧字" + suffix, prefix + "新稿" + suffix
        with patch.object(zhihu.difflib, "SequenceMatcher", wraps=zhihu.difflib.SequenceMatcher) as sm:
            self.assertEqual(zhihu._edit_chars(old, new), 2)
            annotated = zhihu._annotate_edit(f"<p>{old}</p>", f"<p>{new}</p>")
        self.assertIn("〔－旧字〕〔＋新稿〕", annotated)
        for call in sm.call_args_list:
            if isinstance(call.args[1], str):
                self.assertLessEqual(len(call.args[1]), 2)
                self.assertLessEqual(len(call.args[2]), 2)
