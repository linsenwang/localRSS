"""用独立源模拟完整刷新，验证并发依赖、异常隔离、增量和通知。"""

import hashlib
import json
import os
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import cli, providers
from localrss.bridge import BridgeError
from localrss.models import Item
from localrss.providers.base import Provider


class Local(Provider):
    needs_browser = False

    def page_url(self):
        return "https://example.org"

    def setup(self, bridge):
        pass

    def fetch(self, bridge, known_ids):
        return [Item("one", content="first")]


class PipelineTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.config = self.root / "config.yaml"
        self.out = stack.enter_context(redirect_stdout(StringIO()))
        self.err = stack.enter_context(redirect_stderr(StringIO()))
        stack.enter_context(patch.object(cli, "_setup_signals"))
        stack.enter_context(patch.object(cli, "_mute_signals"))
        stack.enter_context(patch.dict(os.environ, LOCAL_RSS_SCHEDULED="0", LOCAL_RSS_CHANGE_FILE=""))
        providers.load_providers()
        stack.enter_context(patch.dict(providers._REGISTRY, local=Local))
        stack.enter_context(patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")))
        self.bridge = stack.enter_context(patch.object(cli, "check_bridge"))
        self.ping = stack.enter_context(patch.object(cli, "_notify_hub", return_value=True))
        self.refresh = stack.enter_context(patch.object(cli.reader, "schedule_refresh"))
        self.notify = stack.enter_context(patch.object(cli.notify, "send"))

    def run_cli(self, *args):
        return cli.main(["-c", str(self.config), *args])

    def test_serial_bridge_unavailable_still_runs_local(self):
        self.config.write_text("feeds: [{id: site, type: bilibili}, {id: news, type: local}]")
        self.bridge.side_effect = BridgeError("offline")
        self.assertEqual(self.run_cli(), 1)
        self.assertTrue((self.root / "output/news.xml").exists())
        self.assertFalse((self.root / "output/site.xml").exists())
        self.assertEqual(self.run_cli("site"), 3)

    def test_cleanup_checks_current_and_legacy_sessions_and_hides_url_secrets(self):
        self.config.write_text("""
concurrency: 4
bridge: {session: rss}
feeds:
 - {id: news, type: local}
 - {id: follow, type: bilibili, site_url: 'https://www.bilibili.com/'}
 - {id: replies, type: bilibili_notify, site_url: 'https://message.bilibili.com/'}
 - {id: replies2, type: bilibili_notify, site_url: 'https://message.bilibili.com/'}
 - {id: other, type: zhihu, enabled: false}
""")
        with patch.object(cli, "Bridge") as bridge:
            bridge.return_value.close_session.side_effect = [
                (2, []), (1, [{"url": "https://u:sensitive@example.org/page?token=secret#fragment"}]),
                (0, [{"url": "data:text/plain,secret", "title": "旧\n页面"}]),
            ]
            self.assertEqual(self.run_cli("--clean"), 1)
            self.assertEqual([c.kwargs["session"] for c in bridge.call_args_list],
                             ["rss", "rss-www.bilibili.com", "rss-message.bilibili.com"])
        self.bridge.assert_called_once()
        self.assertIn("关闭了 3", self.out.getvalue())
        log = self.err.getvalue()
        self.assertIn("https://example.org/page", log)
        self.assertIn("旧 页面", log)
        for text in ("sensitive", "secret", "fragment"):
            self.assertNotIn(text, log)

    def test_ping_skips_unconfigured_feeds_and_reports_missing_output(self):
        self.config.write_text("""
output: {base_url: https://feeds.invalid}
feeds:
 - {id: ignored, type: local}
 - {id: missing, type: local, hub: https://feeds.invalid/hub}
 - {id: ready, type: local, hub: https://feeds.invalid/hub}
""")
        output = self.root / "output"
        output.mkdir()
        (output / "ready.xml").write_text("<rss/>")
        self.assertEqual(self.run_cli("--ping"), 1)
        self.assertIn("missing", self.err.getvalue())
        self.assertNotIn("ignored", self.err.getvalue())
        self.ping.assert_called_once()
        self.assertEqual(self.ping.call_args.args[0].id, "ready")
        self.bridge.assert_not_called()
        self.assertFalse((self.root / "state").exists())

    def test_concurrent_fetch_waits_for_same_round_dedupe_before_postprocessing(self):
        both = threading.Barrier(2, timeout=3)
        fetched = threading.Event()

        class Products(Local):
            def fetch(self, bridge, known_ids):
                both.wait()
                if not fetched.wait(2):
                    raise RuntimeError("抓取没有并行执行")
                return [Item("a", "new product")]

        class Articles(Local):
            def fetch(self, bridge, known_ids):
                both.wait()
                fetched.set()
                return [Item("b", "article")]

            def postprocess(self, items, bridge):
                source = self.common["feed_paths"][self.opt("dedupe_feed")]
                items[0].content = ET.parse(source).findtext("channel/item/title")
                return items

        self.config.write_text("""
concurrency: 2
feeds:
 - {id: news, type: ithome, options: {dedupe_feed: products}}
 - {id: products, type: xiaomi_shop, file: special/name.xml}
""")
        with patch.dict(providers._REGISTRY, ithome=Articles, xiaomi_shop=Products):
            self.assertEqual(self.run_cli(), 0, self.err.getvalue())
        rss = ET.parse(self.root / "output/news.xml")
        self.assertEqual(rss.findtext("channel/item/description"), "new product")

    def test_serial_dedupe_and_failure_use_latest_available_output(self):
        class Products(Local):
            fail = False

            def fetch(self, bridge, known_ids):
                if self.fail:
                    raise RuntimeError("offline")
                return [Item("a", "product")]

        seen = []
        class Articles(Local):
            def postprocess(self, items, bridge):
                seen.append(self.common["feed_paths"]["products"].is_file())
                return items

        self.config.write_text("""
feeds:
 - {id: news, type: ithome, options: {dedupe_feed: products}}
 - {id: products, type: xiaomi_shop}
""")
        with patch.dict(providers._REGISTRY, ithome=Articles, xiaomi_shop=Products):
            self.assertEqual(self.run_cli(), 0)
            Products.fail = True
            self.assertEqual(self.run_cli(), 1)
            self.assertEqual(self.run_cli("news"), 0)
        self.assertEqual(seen, [True, True, True])

    def test_dependency_cycle_is_reported_without_fetch(self):
        self.config.write_text("""
feeds:
 - {id: a, type: ithome, options: {dedupe_feed: b}}
 - {id: b, type: ithome, options: {dedupe_feed: a}}
""")
        with patch.dict(providers._REGISTRY, ithome=Local), patch.object(cli, "_run_feed") as run:
            self.assertEqual(self.run_cli("--check"), 2)
            self.assertEqual(self.run_cli(), 2)
            run.assert_not_called()
        self.assertIn("循环", self.err.getvalue())

    def test_relative_filename_is_encoded_in_feed_and_marker(self):
        self.config.write_text("""
output: {base_url: https://example.org, hub_url: https://example.org/hub, refresh_nnw: true}
feeds:
 - {id: test, type: local, file: '中文/RSS #1.xml'}
""")
        self.assertEqual(self.run_cli(), 0)
        path = self.root / "output/中文/RSS #1.xml"
        href = ET.parse(path).find("channel/{http://www.w3.org/2005/Atom}link").get("href")
        self.assertEqual(href, "https://example.org/%E4%B8%AD%E6%96%87/RSS%20%231.xml")
        self.assertEqual(self.refresh.call_args.args[0], {href: hashlib.sha256(path.read_bytes()).hexdigest()})

    def test_refresh_reports_pending_pagination_without_cursor_values(self):
        self.config.write_text("feeds: [{id: a, type: local}]")
        items = [Item("one", extra={"scan_gap": {"cursor": "sensitive"}}),
                 Item("two", extra={"scan_gap": None})]
        with patch.object(Local, "fetch", return_value=items):
            self.assertEqual(self.run_cli(), 0)
        self.assertIn("待补分页 1 处", self.out.getvalue())
        self.assertNotIn("sensitive", self.out.getvalue() + self.err.getvalue())

    def test_unwritable_rss_preserves_state_and_after_save_position(self):
        self.config.write_text("feeds: [{id: a, type: local}]")
        with (patch("localrss.feed.atomic_write_bytes", side_effect=OSError("disk full")),
              patch.object(Local, "after_save") as mark):
            self.assertEqual(self.run_cli(), 1)
            mark.assert_not_called()
        self.assertFalse((self.root / "state/a.json").exists())
        self.assertFalse((self.root / "output/a.xml").exists())
        self.assertEqual(self.run_cli(), 0)
        self.notify.assert_called_once()

    def test_failed_state_save_does_not_expose_uncommitted_rss(self):
        self.config.write_text("feeds: [{id: a, type: local}]")
        self.assertEqual(self.run_cli(), 0)
        path = self.root / "output/a.xml"
        expected = path.read_bytes()
        with (patch.object(Local, "fetch", return_value=[Item("two")]),
              patch.object(cli.Store, "save", side_effect=OSError("disk full")),
              patch.object(Local, "after_save") as mark):
            self.assertEqual(self.run_cli(), 1)
            mark.assert_not_called()
        self.assertEqual(path.read_bytes(), expected)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.notify.assert_called_once()

    def test_conflicting_public_guids_cannot_displace_previous_feed_or_archive(self):
        self.config.write_text("output: {history: 2}\nfeeds: [{id: a, type: local}]")
        self.assertEqual(self.run_cli(), 0)
        paths = [self.root / "output/a.xml", self.root / "state/a.json"]
        snapshot = [path.read_bytes() for path in paths]
        now = datetime.now(timezone.utc)
        incoming = [Item("a", published=now), Item("revision", published=now, extra={"rss_guid": "a"})]
        with (patch.object(Local, "fetch", return_value=incoming),
              patch.object(Local, "after_save") as mark):
            self.assertEqual(self.run_cli(), 1)
            mark.assert_not_called()
        self.assertIn("guid", self.err.getvalue())
        self.assertEqual([path.read_bytes() for path in paths], snapshot)
        self.assertFalse((self.root / "archive/a.jsonl").exists())
        self.notify.assert_called_once()

    def test_auxiliary_action_does_not_prevent_publication(self):
        self.config.write_text("""
output: {base_url: https://example.org, hub_url: https://example.org/hub}
feeds: [{id: a, type: local}]
""")
        with patch.object(Local, "after_save", side_effect=RuntimeError("badge offline")):
            self.assertEqual(self.run_cli(), 0)
        self.assertIn("badge offline", self.err.getvalue())
        self.ping.assert_called_once()
        self.notify.assert_called_once()

    def test_archiving_recovers_after_unavailable_disk_with_no_new_items(self):
        self.config.write_text("output: {history: 1}\nfeeds: [{id: a, type: local}]")
        fetch = [Item("one"), Item("two", content="unpublished"), Item("three")]
        arch = cli.Archive(self.root / "archive", "a")
        with (patch.object(Local, "fetch", return_value=fetch),
              patch.object(cli.Archive, "append", side_effect=OSError("disk full"))):
            self.assertEqual(self.run_cli(), 0)
        self.assertIn("下轮重试", self.err.getvalue())
        self.assertIn("<guid isPermaLink=\"false\">one", (self.root / "output/a.xml").read_text())
        self.assertEqual(len(list(arch.iter_items())), 0)
        with patch.object(Local, "fetch", return_value=[]):
            self.assertEqual(self.run_cli(), 0)
        with patch.object(Local, "fetch", return_value=fetch):
            self.assertEqual(self.run_cli("--force"), 0)
        self.assertEqual(list(arch.iter_items()), fetch[1:])
        self.assertFalse(list((self.root / "state/.pending").glob("*")))

    def test_archive_dump_limit_and_filter(self):
        self.config.write_text("feeds: [{id: a, type: local}]")
        arch = cli.Archive(self.root / "archive", "a")
        arch.append([Item(str(n), author="someone" if n % 2 else "other") for n in range(10)])
        with patch.object(cli.Archive, "iter_records", side_effect=AssertionError("full scan")):
            self.assertEqual(self.run_cli("--archive-dump", "a", "--limit", "2",
                                          "--json", "--grep", "SOME"), 0)
        records = [json.loads(line) for line in self.out.getvalue().splitlines()]
        self.assertEqual([row["item"]["id"] for row in records], ["7", "9"])

    def test_partial_archive_dump_preserves_jsonl_and_reports_damaged_segments(self):
        self.config.write_text("feeds: [{id: a, type: local}]")
        arch = cli.Archive(self.root / "archive", "a")
        arch.append([Item("good", title="hello")])
        (arch.dir / "a.20260101-000000-1.jsonl.gz").write_bytes(b"sensitive")
        with arch.live.open("ab") as stream:
            stream.write(b"broken-sensitive\n\n")
        for args in ([], ["--limit", "5"], ["--limit", "5", "--grep", "HELLO"]):
            with self.subTest(args=args), redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                self.assertEqual(self.run_cli("--archive-dump", "a", "--json", *args), 1)
                self.assertEqual(json.loads(out.getvalue())["item"]["id"], "good")
                self.assertIn("1 条无效记录", err.getvalue())
                self.assertIn("1 个文件", err.getvalue())
                self.assertNotIn("sensitive", out.getvalue() + err.getvalue())
        arch.append([Item("only")])
        # 只要最新一条，既不扫描也不误报未读到的坏行和旧分段。
        self.assertEqual(self.run_cli("--archive-dump", "a", "--json", "--limit", "1"), 0)
        self.assertEqual(json.loads(self.out.getvalue())["item"]["id"], "only")
        self.assertEqual(self.err.getvalue(), "")

    def test_archive_stats_reports_partial_results_without_printing_bad_contents(self):
        self.config.write_text("feeds: [{id: a, type: local}, {id: b, type: local, archive: false}]")
        arch = cli.Archive(self.root / "archive", "a")
        self.assertEqual(self.run_cli("--archive-stats"), 0)
        arch.append([Item("one", published=datetime.now(timezone.utc))])
        self.assertEqual(self.run_cli("--archive-stats"), 0)
        with arch.live.open("ab") as stream:
            stream.write(b'invalid-private\n')
        self.assertEqual(self.run_cli("--archive-stats"), 1)
        self.assertIn("1 条无效记录", self.err.getvalue())
        self.assertIn("已关闭", self.out.getvalue())
        self.assertNotIn("invalid-private", self.out.getvalue() + self.err.getvalue())
        self.bridge.assert_not_called()

    def test_edition_evicted_on_the_same_round_is_archived_with_original(self):
        self.config.write_text("output: {history: 1}\nfeeds: [{id: a, type: local}]")
        self.assertEqual(self.run_cli(), 0)
        latest = Item("two", published=datetime.now(timezone.utc))
        edit = Item("one", content="edited")
        archive = cli.Archive(self.root / "archive", "a")
        with patch.object(Local, "fetch", return_value=[latest, edit]):
            self.assertEqual(self.run_cli(), 0)
            self.assertEqual([i.content for i in archive.iter_items()], ["first", "edited"])
            self.assertEqual(self.run_cli("--force"), 0)
        self.assertEqual([i.content for i in archive.iter_items()], ["first", "edited"])

    def test_archiving_a_locked_article_never_substitutes_a_summary(self):
        self.config.write_text("output: {history: 1}\nfeeds: [{id: a, type: local}]")
        original = Item("one", content="full", extra={"content_locked": True})
        with patch.object(Local, "fetch", return_value=[original]):
            self.assertEqual(self.run_cli(), 0)
        latest = Item("two", published=datetime.now(timezone.utc))
        with patch.object(Local, "fetch", return_value=[latest, Item("one", content="summary")]):
            self.assertEqual(self.run_cli(), 0)
        self.assertEqual(list(cli.Archive(self.root / "archive", "a").iter_items()), [original])

    def setup_websub(self):
        self.config.write_text("""
output: {base_url: https://example.org, hub_url: https://example.org/hub, refresh_nnw: true}
feeds: [{id: a, type: local}]
""")
        return "https://example.org/a.xml"

    def test_retry_failed_ping_with_stored_exact_digest_and_no_duplicate_alert(self):
        topic = self.setup_websub()
        self.ping.side_effect = [False, True]
        self.assertEqual(self.run_cli(), 0)
        output = self.root / "output/a.xml"
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        expected = {topic: digest}
        self.assertEqual(self.refresh.call_args.args[0], {})
        original = cli.feed_mod.build_rss
        def later(*args, **kwargs):
            return original(*args, **kwargs).replace(b"<lastBuildDate>", b"<lastBuildDate>later ")
        with patch.object(cli.feed_mod, "build_rss", side_effect=later):
            self.assertEqual(self.run_cli(), 0)
            self.assertEqual(self.refresh.call_args.args[0], expected)
            self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.ping.call_count, 2)
        self.assertEqual(self.refresh.call_count, 2)
        self.notify.assert_called_once()
        self.assertIn("重试", self.out.getvalue())
        self.assertEqual(hashlib.sha256(output.read_bytes()).hexdigest(), digest)

    def test_local_async_hub_needs_acknowledgement_of_all_callbacks(self):
        topic = self.setup_websub()
        state = self.root / "state/hub.json"
        state.parent.mkdir()
        data = {"subscriptions": {topic: [{"lease_end": 5_000_000_000}]}, "digests": {}}
        state.write_text(json.dumps(data))
        self.assertEqual(self.run_cli(), 0)
        digest = self.refresh.call_args.args[0][topic]
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.ping.call_count, 2)
        data["digests"][topic] = digest
        state.write_text(json.dumps(data))
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.ping.call_count, 2)
        self.notify.assert_called_once()
        self.assertFalse(list((self.root / "state/.pending").glob("*")))

    def test_newer_change_replaces_failed_delivery(self):
        topic = self.setup_websub()
        self.ping.side_effect = [False, True]
        self.assertEqual(self.run_cli(), 0)
        with patch.object(Local, "fetch", return_value=[Item("one", content="edited")]):
            self.assertEqual(self.run_cli(), 0)
            self.assertEqual(self.run_cli(), 0)
        digest = hashlib.sha256((self.root / "output/a.xml").read_bytes()).hexdigest()
        self.assertEqual(self.refresh.call_args.args[0], {topic: digest})
        self.assertEqual(self.ping.call_count, 2)
        self.notify.assert_called_once()

    def test_two_hub_requests_can_finish_in_parallel(self):
        self.config.write_text("""
output: {base_url: https://example.org, hub_url: https://example.org/hub, refresh_nnw: true}
feeds: [{id: a, type: local}, {id: b, type: local}]
""")
        barrier = threading.Barrier(2, timeout=2)
        def accept(*args):
            barrier.wait()
            return True
        self.ping.side_effect = accept
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(len(self.refresh.call_args.args[0]), 2)

    def test_retry_can_publish_previous_good_xml_if_new_fetch_fails(self):
        topic = self.setup_websub()
        self.ping.side_effect = [False, True]
        self.assertEqual(self.run_cli(), 0)
        digest = hashlib.sha256((self.root / "output/a.xml").read_bytes()).hexdigest()
        with patch.object(Local, "fetch", side_effect=RuntimeError("feed unavailable")):
            self.assertEqual(self.run_cli(), 1)
        self.assertEqual(self.ping.call_count, 2)
        self.assertEqual(self.refresh.call_args.args[0], {topic: digest})
        self.notify.assert_called_once()

    def test_retry_survives_total_browser_outage(self):
        self.setup_websub()
        self.ping.side_effect = [False, True]
        self.assertEqual(self.run_cli(), 0)
        self.config.write_text(self.config.read_text().replace("type: local", "type: bilibili"))
        self.bridge.side_effect = BridgeError("offline")
        self.assertEqual(self.run_cli(), 3)
        self.assertEqual(self.ping.call_count, 2)

    def test_no_redundant_retry_after_explicit_ping(self):
        self.setup_websub()
        self.ping.side_effect = [False, True]
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.run_cli("--ping"), 0)
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.ping.call_count, 2)

    def test_failed_marker_update_rechecks_actual_file_when_retrying(self):
        topic = self.setup_websub()
        self.ping.side_effect = [False, False, True]
        self.assertEqual(self.run_cli(), 0)
        with patch.object(Local, "fetch", return_value=[Item("one", content="edited")]):
            with patch.object(cli.websub, "atomic_write_text", side_effect=OSError("full")):
                self.assertEqual(self.run_cli(), 0)
            self.assertEqual(self.run_cli(), 0)
        digest = hashlib.sha256((self.root / "output/a.xml").read_bytes()).hexdigest()
        self.assertEqual(self.refresh.call_args.args[0], {topic: digest})
        self.assertEqual(self.ping.call_count, 3)

    def test_corrupt_hub_does_not_clear_delivery_marker(self):
        self.setup_websub()
        state = self.root / "state/hub.json"
        state.parent.mkdir()
        state.write_text("{bad")
        self.assertEqual(self.run_cli(), 0)
        self.assertTrue((self.root / "state/.pending/a.websub").exists())
        self.assertEqual(state.read_text(), "{bad")

    def test_permanent_archive_outage_does_not_repeat_same_pending_item(self):
        self.config.write_text("output: {history: 1}\nfeeds: [{id: a, type: local}]")
        fetch = [Item("one"), Item("two", content="keep")]
        with (patch.object(Local, "fetch", return_value=fetch),
              patch.object(cli.Archive, "append", side_effect=OSError("archive offline"))):
            for _ in range(5):
                self.assertEqual(self.run_cli(), 0)
            fetch[1].content = "updated"
            self.assertEqual(self.run_cli(), 0)
        pending = json.loads((self.root / "state/.pending/a.archive.json").read_text())
        self.assertEqual([i["content"] for i in pending], ["keep", "updated"])

    def test_replace_failure_recovers_desktop_news_once(self):
        self.config.write_text("feeds: [{id: a, type: local}]")
        replace = os.replace
        def fail_xml(src, path):
            if Path(path).suffix == ".xml":
                raise OSError("xml unavailable")
            replace(src, path)
        with patch("localrss.atomic.os.replace", side_effect=fail_xml):
            self.assertEqual(self.run_cli(), 1)
        self.notify.assert_not_called()
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.run_cli(), 0)
        self.notify.assert_called_once()
        self.assertIn("+1", self.notify.call_args.args[1])

    def test_stop_wakes_retry_and_skips_remaining_work(self):
        self.config.write_text("feeds: [{id: a, type: local}, {id: b, type: local}]")
        calls = []
        class Failing(Local):
            def fetch(self, bridge, known):
                def request():
                    calls.append("request")
                    self.stop_event.set()
                    raise OSError("offline")
                return self.retry(request, attempts=3, delay_s=0.05)
        with patch.dict(providers._REGISTRY, local=Failing):
            self.assertEqual(self.run_cli(), 130)
        self.assertEqual(calls, ["request"])
        self.assertFalse((self.root / "output").exists())
        self.notify.assert_not_called()

    def test_stop_event_interrupts_provider_backoff(self):
        from localrss.bridge import StopRequested
        provider = Local()
        provider.stop_event = threading.Event()
        provider.stop_event.set()
        with patch("localrss.providers.base.time.sleep") as sleep, self.assertRaises(StopRequested):
            provider.pause(60)
        sleep.assert_not_called()
        with self.assertRaises(StopRequested):
            provider.retry(lambda: self.fail("request after stop"))
        with self.assertRaises(ValueError):
            provider.retry(lambda: None, attempts=0)

    def test_stop_during_last_local_fetch_avoids_followup_actions(self):
        self.setup_websub()

        class Stopping(Local):
            def fetch(self, bridge, known_ids):
                self.stop_event.set()
                return super().fetch(bridge, known_ids)

        with patch.dict(providers._REGISTRY, local=Stopping):
            self.assertEqual(self.run_cli(), 130)
        self.notify.assert_not_called()
        self.ping.assert_not_called()
        self.refresh.assert_not_called()

    def test_unknown_type_is_reported_without_launching_browser(self):
        self.config.write_text("feeds: [{id: a, type: invalid}]")
        self.assertEqual(self.run_cli(), 1)
        self.assertIn("未知的源类型", self.err.getvalue())
        self.bridge.assert_not_called()

    def test_stale_snapshots_cannot_publish_or_archive(self):
        self.config.write_text("output: {history: 1}\nfeeds: [{id: a, type: local}]")
        cfg = cli.load_config(self.config)
        source = cfg.feeds[0]
        self.assertEqual(self.run_cli(), 0)
        stale = cli._load_state(source, cfg)
        with patch.object(Local, "fetch", return_value=[Item("one", content="latest")]):
            self.assertEqual(self.run_cli(), 0)
        for data in ([], [Item("new"), Item("discarded")]):
            with (self.subTest(data=data), patch.object(Local, "fetch", return_value=data),
                  self.assertRaisesRegex(RuntimeError, "其他进程")):
                cli._run_feed(source, cfg, None, state=stale)
        self.assertIn("latest", (self.root / "output/a.xml").read_text())
        self.assertEqual(list(cli.Archive(self.root / "archive", "a").iter_items()), [])

    def test_delivery_intent_written_before_xml_appears(self):
        topic = self.setup_websub()
        seen = []
        replace = os.replace
        def inspect(src, path):
            if Path(path).suffix == ".xml":
                receipt = self.root / "state/.pending/a.websub"
                self.assertTrue(receipt.exists())
                seen.append(receipt.read_text())
            replace(src, path)
        with patch("localrss.atomic.os.replace", side_effect=inspect):
            self.assertEqual(self.run_cli(), 0, self.err.getvalue())
        self.assertEqual(seen, [self.refresh.call_args.args[0][topic]])

    def test_only_channel_title_changed_invalidates_old_refresh(self):
        self.config.write_text("feeds: [{id: a, type: local, title: old}]")
        self.assertEqual(self.run_cli(), 0)
        cfg = cli.load_config(self.config)
        source = cfg.feeds[0]
        old = cli._load_state(source, cfg)
        self.config.write_text("feeds: [{id: a, type: local, title: new}]")
        self.assertEqual(self.run_cli(), 0)
        with self.assertRaisesRegex(RuntimeError, "其他进程"):
            cli._run_feed(source, cfg, None, state=old)
        self.assertEqual(ET.parse(self.root / "output/a.xml").findtext("channel/title"), "new")
        self.notify.assert_called_once()

    def test_local_delivery_recovered_when_first_marker_write_failed(self):
        topic = self.setup_websub()
        state = self.root / "state/hub.json"
        state.parent.mkdir()
        subs = {"subscriptions": {topic: [{"lease_end": 5_000_000_000}]}, "digests": {}}
        state.write_text(json.dumps(subs))
        self.ping.side_effect = [False, True]
        with patch.object(cli.websub, "atomic_write_text", side_effect=OSError("disk full")):
            self.assertEqual(self.run_cli(), 0)
        marker = self.root / "state/.pending/a.websub"
        self.assertFalse(marker.exists())
        self.assertEqual(self.run_cli(), 0)
        digest = hashlib.sha256((self.root / "output/a.xml").read_bytes()).hexdigest()
        self.assertEqual(marker.read_text(), digest)
        subs["digests"][topic] = digest
        state.write_text(json.dumps(subs))
        self.assertEqual(self.run_cli(), 0)
        self.assertFalse(marker.exists())
        self.assertEqual(self.run_cli(), 0)
        self.assertEqual(self.ping.call_count, 2)
        self.notify.assert_called_once()

    def test_manual_ping_waits_for_xml_commit_before_repairing_marker(self):
        topic = self.setup_websub()
        self.assertEqual(self.run_cli(), 0)
        output = self.root / "output/a.xml"
        delivery = cli.websub.Delivery(self.root / "state", "a", topic)
        store = cli.Store(self.root / "state/a.json")
        old = hashlib.sha256(output.read_bytes()).hexdigest()
        new_xml = b"<rss><channel><title>new</title></channel></rss>"
        new = hashlib.sha256(new_xml).hexdigest()
        delivery.hub_state.write_text(json.dumps({
            "subscriptions": {topic: [{"lease_end": 5_000_000_000}]}, "digests": {topic: old}
        }))
        probing = threading.Event()
        result = []

        def check():
            probing.set()
            result.append(delivery.pending(output))

        with store.publication():
            delivery.remember(new)
            check_thread = threading.Thread(target=check, daemon=True)
            check_thread.start()
            self.assertTrue(probing.wait(2))
            check_thread.join(.05)
            output.write_bytes(new_xml)
        check_thread.join(2)
        self.assertEqual(result, [new])
        self.assertEqual(delivery.path.read_text(), new)
