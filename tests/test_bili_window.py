"""B 站同 ID 编辑和增量断档，走临时目录的真实合并、保存、RSS 生成。"""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

from localrss import cli
from localrss.bridge import Bridge, BridgeError, StopRequested
from localrss.config import load_config
from localrss.providers.bilibili import DRAW_DYNAMIC_TYPE, FORWARD_DYNAMIC_TYPE
from localrss.store import Store


def row(n, text=None, **values):
    return {"id": str(n), "ts": 1_790_000_000 + n, "text": text or f"内容 {n}", **values}


def article(n, text, title=""):
    return {"id": str(n), "ts": 1_790_000_000 + n, "type": DRAW_DYNAMIC_TYPE,
            "opus": {"summary": text, "title": title}}


def page(*rows, offset=""):
    return {"ok": True, "items": list(rows), "has_more": bool(offset), "offset": offset}


def body(text):
    return {"ok": True, "html": f"<p>{text}</p>"}


class WindowTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / "config.yaml"
        config.write_text(
            "output: {archive: false, notify: false}\n"
            "feeds:\n"
            "  - id: dyn\n"
            "    type: bilibili\n"
            "    options: {max_pages: 2, show_avatar: false, embed_player: false}\n"
        )
        self.cfg = load_config(config)
        self.feed = self.cfg.feeds[0]
        self.store = Store(root / "state/dyn.json")
        self.bridge = Mock(spec=Bridge)
        self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def refresh(self, *responses, force=False):
        provider = cli._make_provider(self.feed, self.cfg)
        provider.setup = Mock()
        self.bridge.reset_mock()
        self.bridge.evaluate.side_effect = list(responses)
        result = cli._run_feed(self.feed, self.cfg, self.bridge, force=force, provider=provider)
        self.state = self.store.load()
        self.xml = Path(result["path"]).read_text()
        self.ids = [i.id for i in self.state]
        self.scripts = [c.args[0] for c in self.bridge.evaluate.call_args_list]
        return result


class EditTests(WindowTests):
    def test_held_opus_with_emoji_and_goods_links_joins_digest_once(self):
        self.feed.options.update(image_digest_size=2, image_digest_max_age_hours=0)
        prefix = "文" * 100
        source = page(article(8, prefix + "[表情包_灵魂出窍]\n模型一...模型二..."))
        self.assertEqual(self.refresh(source, BridgeError("timeout"))["held"], 1)
        rich = (prefix + '<span class="opus-text-rich-emoji large">'
                '<img alt="[表情包_灵魂出窍]" src="//example.com/e.png"></span>'
                '<a href="/one">模型一...\u200b</a><a href="/two">模型二...\u200b</a>')
        result = self.refresh(page(), body(rich))
        self.assertEqual(result["held"], 0)
        item, = self.state
        self.assertTrue(item.extra["content_locked"])
        self.assertIn("digest_pending_since", item.extra)
        self.assertNotIn("held", item.extra)
        self.assertEqual(self.refresh(page(article(9, "另一条")))["new_visible"], 1)
        self.assertIn('alt="[表情包_灵魂出窍]"', self.xml)
        self.assertIn('href="https://www.bilibili.com/two"', self.xml)
        self.assertFalse(self.refresh(source)["changed"])

    def test_emoji_and_zero_width_spaces_match_without_ignoring_emoji_edits(self):
        source = page(article(8, "模型一...模型二[开心]开箱..."))
        rich = '模型一...\u200b模型二<img src="/emoji" alt="[开心]">开箱全文'
        self.assertEqual(self.refresh(source, body(rich))["new_visible"], 1)
        edited = page(article(8, "模型一...模型二[大笑]开箱..."))
        self.assertFalse(self.refresh(edited, body(rich))["changed"])
        self.assertIn("[开心]", self.xml)
        self.refresh(edited, body(rich.replace("[开心]", "[大笑]")))
        self.assertIn("[大笑]", self.xml)

    def test_edited_text_refreshes_locked_body_without_republishing_guid(self):
        self.refresh(page(article(8, "第一版...")), body("第一版全文"))
        changed = self.refresh(page(article(8, "修订版...")), body("修订版全文"))
        item, = self.state
        self.assertEqual(item.title, "修订版...")
        self.assertIn("修订版全文", item.content)
        self.assertNotIn("第一版", self.xml)
        self.assertEqual(item.rss_guid, "bilibili:8")
        self.assertEqual(changed["new_visible"], 0)
        self.assertTrue(changed["changed"])
        self.assertTrue(item.extra["content_locked"])
        again = self.refresh(page(article(8, "修订版...")))
        self.assertFalse(again["changed"])
        self.assertEqual(len(self.scripts), 1)

    def test_edited_summary_with_same_title_must_also_refresh(self):
        self.refresh(page(article(8, "文章开头...", "同一标题")), body("文章开头和正文"))
        self.refresh(page(article(8, "替换开头...", "同一标题")), body("替换开头和正文"))
        self.assertIn("替换开头和正文", self.xml)
        self.assertNotIn("文章开头", self.xml)

    def test_stale_cached_html_with_same_prefix_does_not_override_an_edit(self):
        prefix = "同" * 100
        self.refresh(page(article(8, prefix + "旧...")), body(prefix + "旧版正文"))
        published = self.xml
        changed = page(article(8, prefix + "新..."))
        self.assertFalse(self.refresh(changed, body(prefix + "旧版正文"))["changed"])
        self.assertEqual(self.xml, published)
        self.refresh(changed, body(prefix + "新版正文"))
        self.assertIn("新版正文", self.xml)

    def test_legacy_locked_body_is_reused_but_detects_subsequent_edits(self):
        original = page(article(8, "写于周一...", "日记"))
        self.refresh(original, body("写于周一的正文"))
        self.state[0].extra.pop("source_text_hash", None)
        self.store.save(self.state)
        self.assertFalse(self.refresh(original)["changed"])
        self.assertEqual(len(self.scripts), 1)
        self.refresh(page(article(8, "写于周二...", "日记")), body("写于周二的正文"))
        self.assertIn("写于周二的正文", self.xml)

    def test_edit_waiting_for_fulltext_budget_stays_visible(self):
        self.feed.options["max_fulltext_per_run"] = 1
        self.refresh(page(article(8, "原版...")), body("原版全文"))
        result = self.refresh(page(article(9, "新文章..."), article(8, "改稿...")), body("新文章全文"))
        self.assertIn("原版全文", self.xml)
        self.assertNotIn("改稿", self.xml)
        self.assertEqual(result["new_visible"], 1)
        self.refresh(page(article(9, "新文章...")), body("改稿全文"))
        self.assertIn("改稿全文", self.xml)

    def test_failed_edit_keeps_published_snapshot_and_retries_off_the_first_page(self):
        self.refresh(page(article(8, "原版...")), body("原版完整内容"))
        published = self.xml
        for failure in ({"ok": False, "status": 503}, BridgeError("offline"),
                        body("不匹配的正文"), {"ok": True, "html": ["异常结构"]},
                        {"ok": False, "status": 404}):
            with self.subTest(failure=failure):
                result = self.refresh(page(article(8, "修订版...")), failure)
                self.assertEqual(self.xml, published)
                self.assertEqual(self.state[0].title, "原版...")
                self.assertFalse(result["changed"])
                self.assertEqual(result["held"], 0)
                self.assertEqual(result["released"], 0)
                self.assertEqual(len(self.scripts), 2)
        result = self.refresh(page(row(9)), body("修订版和补充内容"))
        self.assertIn("修订版和补充内容", self.xml)
        self.assertNotIn("原版", self.xml)
        self.assertEqual(result["new_visible"], 1)
        self.assertEqual(result["released"], 0)
        self.assertFalse(self.refresh(page(row(9)))["changed"])

    def test_failed_edit_cannot_republish_filtered_version(self):
        self.refresh(page(article(8, "广告...")), body("广告旧全文"))
        self.feed.exclude_keywords = ["广告"]
        self.refresh(page(article(8, "改稿...")), BridgeError("offline"))
        self.assertNotIn("广告", self.xml)
        self.assertNotIn("改稿", self.xml)
        self.refresh(page(), body("改稿全文"))
        self.assertIn("改稿全文", self.xml)

    def test_pending_edit_is_superseded_by_latest_source_or_reverted(self):
        self.refresh(page(article(8, "原版...")), body("原版完整内容"))
        self.refresh(page(article(8, "修订一...")), BridgeError("timeout"))
        self.refresh(page(article(8, "修订二...")), body("修订二完整内容"))
        self.assertIn("修订二完整内容", self.xml)
        self.refresh(page(article(8, "修订三...")), BridgeError("offline"))
        self.assertFalse(self.refresh(page(article(8, "修订二...")))["changed"])
        self.assertFalse(self.refresh(page())["changed"])
        self.assertIn("修订二完整内容", self.xml)

    def test_edit_to_short_body_then_long_again(self):
        self.refresh(page(article(8, "原版...")), body("原版全文"))
        self.refresh(page(article(8, "短文")), force=True)
        self.assertIn("<p>短文</p>", self.xml)
        self.assertFalse(self.state[0].extra.get("content_locked"))
        self.refresh(page(article(8, "长文...")), body("长文全文"))
        self.assertIn("长文全文", self.xml)
        self.assertTrue(self.state[0].extra["content_locked"])

    def test_repost_uses_edited_original_and_preserves_reposters_text(self):
        def forward(text):
            return row(10, "自己的话", type=FORWARD_DYNAMIC_TYPE, orig=article(8, text))

        self.refresh(page(forward("原稿...")), body("原稿完整内容"))
        self.refresh(page(forward("新稿...")), body("新稿完整内容"))
        self.assertIn("/opus/8", self.scripts[-1])
        self.assertIn("<p>自己的话</p><blockquote>", self.xml)
        self.assertIn("新稿完整内容", self.xml)
        self.assertNotIn("原稿", self.xml)

    def test_already_published_digest_remains_a_snapshot(self):
        self.feed.options.update(image_digest_size=2, image_digest_max_age_hours=0)
        self.refresh(page(article(9, "另一个成员"), article(8, "原版...")), body("原版全文"))
        original = self.xml
        updated = self.refresh(page(article(9, "另一个成员"), article(8, "改稿...")))
        self.assertEqual(len(self.scripts), 1)
        self.assertEqual(self.xml, original)
        self.assertEqual(updated["new_visible"], 0)
        self.assertEqual(len(ET.fromstring(self.xml).findall(".//item")), 1)
        self.assertIn("原版全文", self.xml)
        self.feed.options["image_digest_size"] = 0
        self.refresh(page(), body("改稿全文"))
        self.assertIn("改稿全文", self.xml)

    def test_cancel_does_not_commit_new_title(self):
        self.refresh(page(article(8, "原版...")), body("原版全文"))
        previous = self.store.path.read_bytes()
        with self.assertRaises(StopRequested):
            self.refresh(page(article(8, "改稿...")), StopRequested())
        self.assertEqual(self.store.path.read_bytes(), previous)


class PaginationTests(WindowTests):
    def test_limit_gap_resumes_by_offset_and_page_number_through_old_boundary(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        for number, offset, next_offset, next_page in ((6, "a", "b", 2), (4, "b", "c", 3), (2, "c", "d", 4)):
            result = self.refresh(head, page(row(number), row(number - 1), offset=next_offset))
            self.assertEqual(len(self.scripts), 2)
            self.assertIn("page=1&", self.scripts[0])
            self.assertIn(f"page={next_page}&", self.scripts[1])
            self.assertIn(f"&offset={offset}", self.scripts[1])
            self.assertEqual(result["added"], {6: 4, 4: 2, 2: 0}[number])
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(8, 1, -1)])
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))
        self.assertFalse(self.refresh(head)["changed"])
        self.assertEqual(len(self.scripts), 1)

    def test_initial_force_and_joined_history_do_not_expand_backward(self):
        head = page(row(8), row(7), offset="a")
        older = page(row(6), row(5), offset="b")
        self.refresh(head, older)
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))
        self.refresh(head, older, force=True)
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))
        self.refresh(page(row(11), row(10), offset="x"), page(row(9), row(8), offset="y"))
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_new_head_during_backfill_does_not_hide_or_restart_gap(self):
        self.refresh(page(row(2)))
        self.refresh(page(row(8), row(7), offset="a"), page(row(6), row(5), offset="b"))
        newer = page(row(9), row(8), offset="new")
        self.refresh(newer, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])
        self.assertEqual(self.ids[0], "bilibili:9")
        self.refresh(newer, page(row(2), row(1)))
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(9, 1, -1)])

    def test_removed_boundary_does_not_pull_older_history(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.refresh(head, page(row(1), offset="d"))
        self.assertNotIn("bilibili:1", self.ids)
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_space_cursor_is_opaque_and_missing_dates_use_id_boundary(self):
        def undated(n):
            return row(n, ts=None)

        self.feed.options.update(mode="space", uid=42)
        self.refresh(page(undated(2)))
        head = page(undated(8), undated(7), offset="start")
        self.refresh(head, page(undated(6), undated(5), offset="a+b/1&2"))
        self.refresh(head, page(undated(4), undated(3), offset="c"))
        self.assertIn("host_mid=42", self.scripts[-1])
        self.assertIn("&offset=a%2Bb%2F1%262", self.scripts[-1])
        self.assertNotIn("&page=", self.scripts[-1])
        self.refresh(head, page(undated(2), undated(1)))
        self.assertEqual(set(self.ids), {f"bilibili:{n}" for n in range(8, 1, -1)})
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_empty_last_page_clears_finished_backfill(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.refresh(head, page())
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))
        self.refresh(head)
        self.assertEqual(len(self.scripts), 1)

    def test_bad_or_wrong_space_cursor_is_discarded(self):
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5)))
        for invalid in ("bad", {"page": "3", "offset": "opaque"},
                        {"uid": "22", "page": 3, "offset": "other", "id": "bilibili:2", "until": 2}):
            with self.subTest(invalid=invalid):
                self.state[0].extra["scan_gap"] = invalid
                self.store.save(self.state)
                self.refresh(head)
                self.assertEqual(len(self.scripts), 1)
                self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_known_pinned_post_does_not_disguise_missing_rows(self):
        self.refresh(page(row(2)))
        head = page(row(2), row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])
        self.assertIn("bilibili:3", self.ids)

    def test_repeated_pin_is_not_the_old_boundary_of_a_newer_page(self):
        self.refresh(page(row(2)))
        head = page(row(2), row(8), row(7), offset="a")
        self.refresh(head, page(row(2), row(6), row(5), offset="b"))
        self.refresh(head, page(row(2), row(4), row(3), offset="c"))
        self.assertIn("bilibili:3", self.ids)
        self.refresh(head, page(row(2), row(2), row(1), offset="d"))
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(8, 1, -1)])
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_failed_head_edit_keeps_the_advanced_backfill_cursor(self):
        self.refresh(page(row(2)))
        head = page(article(8, "原版..."), row(7), offset="a")
        revised = page(article(8, "修订..."), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"), body("原版全文"))
        self.refresh(revised, page(row(4), row(3), offset="c"), BridgeError("offline"))
        self.assertIn("原版全文", self.xml)
        self.assertEqual(self.state[0].extra["scan_gap"]["offset"], "c")
        self.refresh(revised, page(row(2), row(1)), body("修订全文"))
        self.assertIn("&offset=c", self.scripts[1])
        self.assertIn("修订全文", self.xml)
        self.assertFalse(any(i.extra.get("scan_gap") or i.extra.get("edit_retry") for i in self.state))

    def test_backfill_failure_does_not_advance_saved_offset(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        saved = self.store.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.refresh(head, {"ok": False, "error": "offline"})
        self.assertEqual(saved, self.store.path.read_bytes())
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])

    def test_another_burst_preserves_original_boundary(self):
        self.refresh(page(row(2)))
        self.refresh(page(row(8), row(7), offset="a"), page(row(6), row(5), offset="b"))
        head = page(row(14), row(13), offset="x")
        self.refresh(head, page(row(12), row(11), offset="y"))
        for n in (10, 8, 6, 4, 2):
            self.refresh(head, page(row(n), row(n - 1), offset=f"z{n}"))
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(14, 1, -1)])
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_new_forced_head_does_not_hide_prior_progress(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        fresh = page(row(10), row(9), offset="x")
        self.refresh(fresh, head, force=True)
        self.refresh(fresh, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(10, 1, -1)])

    def test_forced_burst_does_not_jump_over_the_newer_gap(self):
        self.refresh(page(row(2)))
        self.refresh(page(row(8), row(7), offset="a"), page(row(6), row(5), offset="b"))
        head = page(row(14), row(13), offset="x")
        self.refresh(head, page(row(12), row(11), offset="y"), force=True)
        self.refresh(head, page(row(10), row(9), offset="z10"))
        self.assertIn("&offset=y", self.scripts[-1])
        for n in (8, 6, 4, 2):
            self.refresh(head, page(row(n), row(n - 1), offset=f"z{n}"))
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(14, 1, -1)])

    def test_invalid_saved_cursor_restarts_from_live_pages_with_original_boundary(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.state[0].extra["scan_gap"]["offset"] = []
        self.store.save(self.state)
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.assertIn("&offset=a", self.scripts[-1])
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])
        self.assertIn("bilibili:3", self.ids)

    def test_rejected_or_ignored_old_cursor_uses_current_homepage_cursor(self):
        head = page(row(8), row(7), offset="a")
        for stale in ({"ok": False, "code": -400}, head, page(offset="b"),
                      page(row(6), row(5), offset="b")):
            with self.subTest(stale=stale):
                self.store.save([])
                self.refresh(page(row(2)))
                self.refresh(head, page(row(6), row(5), offset="b"))
                self.refresh(head, stale)
                self.assertEqual(self.state[0].extra["scan_gap"]["offset"], "a")
                self.assertEqual(self.state[0].extra["scan_gap"]["page"], 2)
                self.refresh(head, page(row(6), row(5), offset="b"))
                self.refresh(head, page(row(4), row(3), offset="c"))
                self.assertIn("bilibili:3", self.ids)

    def test_repeated_cursor_and_one_page_budget(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        with self.assertRaisesRegex(RuntimeError, "游标"):
            self.refresh(head, page(row(6), row(5), offset="a"))
        self.assertEqual([i.id for i in self.store.load()], ["bilibili:2"])
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))
        self.feed.options["max_pages"] = 1
        self.refresh(page(row(12), row(11), offset="new"))
        self.assertFalse(any(i.extra.get("scan_gap") for i in self.state))

    def test_empty_intermediate_page_does_not_disconnect_history(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        with self.assertRaisesRegex(RuntimeError, "空页"):
            self.refresh(head, page(offset="b"))
        with self.assertRaisesRegex(RuntimeError, "格式"):
            self.refresh(head, dict(page(offset="b"), items={"unexpected": True}))
        self.assertEqual([i.id for i in self.store.load()], ["bilibili:2"])
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.assertIn("bilibili:3", self.ids)

    def test_page_with_only_unsupported_dynamic_types_keeps_the_cursor(self):
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page({"id": "6"}, {"id": "5"}, offset="b"))
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in (8, 7, 4, 3, 2)])

    def test_temporary_one_page_budget_does_not_skip_second_burst(self):
        self.refresh(page(row(2)))
        self.refresh(page(row(8), row(7), offset="a"), page(row(6), row(5), offset="b"))
        head = page(row(12), row(11), offset="new")
        self.feed.options["max_pages"] = 1
        self.refresh(head)
        self.feed.options["max_pages"] = 2
        self.refresh(head, page(row(10), row(9), offset="z10"))
        self.assertIn("&offset=new", self.scripts[-1])
        for n in (8, 6, 4, 2):
            self.refresh(head, page(row(n), row(n - 1), offset=f"z{n}"))
        self.assertEqual(self.ids, [f"bilibili:{n}" for n in range(12, 1, -1)])

    def test_single_record_history_still_advances_the_gap(self):
        self.feed.history = 1
        self.refresh(page(row(2)))
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.assertEqual(self.ids, ["bilibili:8"])
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.assertIn("&offset=b", self.scripts[-1])
        self.refresh(head, page(row(2), row(1), offset="d"))
        self.assertIn("&offset=c", self.scripts[-1])
        self.assertFalse(self.state[0].extra.get("scan_gap"))

    def test_tied_or_missing_dates_cannot_permanently_pin_a_clipped_window(self):
        self.feed.history = 1
        for stamp in (None, 1_790_000_000):
            with self.subTest(stamp=stamp):
                self.store.save([])
                self.refresh(page(row(2, ts=stamp)))
                head = page(row(8, ts=stamp), row(7, ts=stamp), offset="a")
                for n, cursor, next_cursor in ((6, "a", "b"), (4, "b", "c"), (2, "c", "d")):
                    self.refresh(head, page(row(n, ts=stamp), row(n - 1, ts=stamp), offset=next_cursor))
                    self.assertEqual(self.ids, ["bilibili:8"])
                    self.assertIn(f"&offset={cursor}", self.scripts[-1])
                self.assertFalse(self.state[0].extra.get("scan_gap"))

    def test_unrepresentable_history_date_falls_back_to_old_id(self):
        self.refresh(page(row(2)))
        self.state[0].published = datetime.min
        self.store.save(self.state)
        head = page(row(8), row(7), offset="a")
        self.refresh(head, page(row(6), row(5), offset="b"))
        self.assertEqual(self.state[0].extra["scan_gap"]["until"], 0)
        self.refresh(head, page(row(4), row(3), offset="c"))
        self.refresh(head, page(row(2), row(1)))
        self.assertNotIn("bilibili:1", self.ids)
