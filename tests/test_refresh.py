"""离线回归测试，不需要启动 WebBridge 或发送真实通知。"""

import hashlib
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli, feed, providers
from localrss.bridge import Bridge, BridgeError, StopRequested
from localrss.config import FeedConfig
from localrss.models import Item
from localrss.providers import zhihu
from localrss.providers.base import Provider
from localrss.providers.bilibili import BilibiliProvider
from localrss.providers.bilibili_notify import BilibiliNotifyProvider
from localrss.store import Store


class BrowserTests(unittest.TestCase):
    def setUp(self):
        cache = patch.dict(zhihu._AVATAR_CACHE, clear=True)
        cache.start()
        self.addCleanup(cache.stop)

    def test_daemon_only_starts_when_offline_and_does_not_inherit_lock(self):
        bridge = Bridge()
        with (patch.dict(os.environ, LOCAL_RSS_WEBBRIDGE_BIN="/fake/bridge"),
              patch.object(bridge, "ping", side_effect=[False, True, True]),
              patch.object(bridge, "daemon_status", side_effect=[None, {}]),
              patch("localrss.bridge.subprocess.run") as run, redirect_stderr(StringIO())):
            cli.check_bridge(bridge)
            cli.check_bridge(bridge)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["/fake/bridge", "start"])
            self.assertTrue(run.call_args.kwargs["close_fds"])

    def test_bilibili_shares_one_site(self):
        feeds = [
            FeedConfig("dyn", "bilibili", site_url="https://t.bilibili.com/"),
            FeedConfig("msg", "bilibili_notify", site_url="https://message.bilibili.com/"),
        ]
        groups = cli._feed_groups(feeds, providers.available_types())
        self.assertEqual(list(groups.values()), [feeds])
        self.assertEqual(BilibiliProvider.lightweight_url, BilibiliNotifyProvider.lightweight_url)

    def test_lightweight_fallback_and_stop(self):
        provider = BilibiliProvider()
        bridge = Mock(spec=Bridge)
        bridge.evaluate.side_effect = [
            provider.lightweight_url, BridgeError("unavailable"), {"ok": True, "items": []},
        ]
        provider.setup(bridge)
        self.assertEqual(provider.fetch(bridge, set()), [])
        self.assertEqual([c.args[0] for c in bridge.ensure_tab.call_args_list],
                         [provider.lightweight_url, provider.page_url()])
        bridge.evaluate.side_effect = StopRequested()
        with self.assertRaises(StopRequested):
            provider.setup(bridge)

    def test_prefetch_uses_correct_source_and_retries_only_failure(self):
        a = zhihu.ZhihuProvider({"token": "a"})
        n = zhihu.ZhihuProvider({"mode": "notifications"})
        bad = zhihu.ZhihuProvider({"token": "bad"})
        skip = zhihu.ZhihuProvider({"token": "skip", "prefetch": False})
        bridge = Mock(spec=Bridge)
        def page(name):
            return {"ok": True, "items": [], "avatar": {
                "ok": True, "avatar_url": f"https://example.com/{name}.jpg",
            }}
        bridge.evaluate.side_effect = [
            [page("notifications"), page("a"), {"ok": False}],
            page("bad"), page("a"),
        ]
        a.prefetch(bridge, [n, bad, skip])
        script = bridge.evaluate.call_args.args[0]
        self.assertNotIn("/moments/skip/", script)
        self.assertLess(script.index("/notifications/v2"), script.index("/moments/a/"))
        for source, name in [(a, "a"), (n, "notifications"), (bad, "bad")]:
            self.assertEqual(source.fetch(bridge, set()), [])
            self.assertEqual(source.feed_image(bridge), f"https://example.com/{name}.jpg")
        self.assertEqual(bridge.evaluate.call_count, 2)
        self.assertIn("/moments/bad/", bridge.evaluate.call_args.args[0])
        a.fetch(bridge, set())
        self.assertEqual(bridge.evaluate.call_count, 3)

    def test_prefetch_does_not_replace_pagination(self):
        n = zhihu.ZhihuProvider({"mode": "notifications"})
        a = zhihu.ZhihuProvider({"token": "a"})
        bridge = Mock(spec=Bridge)
        bridge.evaluate.side_effect = [[{
            "ok": True, "items": [{"id": "1"}], "next": "http://www.zhihu.com/next",
            "avatar": {"ok": True, "avatar_url": "https://example.com/n.jpg"},
        }, {"ok": False}], {"ok": True, "items": [{"id": "2"}], "is_end": True}]
        a.prefetch(bridge, [n])
        self.assertEqual([i.id for i in n.fetch(bridge, set())],
                         ["zhihu-notif:1", "zhihu-notif:2"])
        self.assertIn("https://www.zhihu.com/next", bridge.evaluate.call_args.args[0])

    def test_fulltext_once_per_url_preserves_actions_and_locked_version(self):
        source = zhihu.ZhihuProvider({"token": "a"})
        url = "https://www.zhihu.com/question/1/answer/2"
        items = [Item(str(i), link=url, content=f"<p>{action}</p><p>preview</p>",
                      extra={"type": "answer"}) for i, action in enumerate(["回答", "收藏"])]
        old = Item("old", link=url, content="old", extra={
            "type": "answer", "content_locked": True, "fulltext": True,
        })
        with (patch.object(source, "_fulltext_with_retry", return_value="<p>body</p>") as get,
              patch.object(zhihu.time, "sleep") as sleep, redirect_stdout(StringIO())):
            source._enrich_fulltext([old, *items], Mock())
            get.assert_called_once()
            sleep.assert_not_called()
        self.assertEqual(old.content, "old")
        self.assertEqual([i.content for i in items],
                         ["<p>回答</p><p>body</p>", "<p>收藏</p><p>body</p>"])
        self.assertTrue(all(zhihu._has_fulltext(i) for i in items))


class OutputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_local_source_starts_during_bridge_check_and_survives_failure(self):
        config = self.root / "config.yaml"
        config.write_text(
            "concurrency: 2\noutput: {notify: false}\nfeeds:\n"
            "  - {id: browser, type: bilibili}\n"
            "  - {id: local, type: test, site_url: https://example.org}\n"
        )
        marker = self.root / "changed"
        ready = threading.Barrier(2, timeout=3)

        class Local(Provider):
            needs_browser = False

            def setup(self, bridge):
                ready.wait()

            def fetch(self, bridge, known_ids):
                return [Item("id", content="local")]

        def check(bridge):
            ready.wait()
            raise BridgeError("offline")

        with (patch.dict(providers._REGISTRY, test=Local),
              patch.dict(os.environ, LOCAL_RSS_CHANGE_FILE=str(marker)),
              patch.object(cli, "_setup_signals"), patch.object(cli, "check_bridge", check),
              patch.object(Bridge, "close_session") as close,
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            self.assertEqual(cli.main(["-c", str(config)]), 1)
            close.assert_not_called()
        self.assertTrue(marker.exists())
        self.assertTrue((self.root / "output/local.xml").exists())
        self.assertFalse((self.root / "output/browser.xml").exists())

    def test_compare_only_ignores_timestamp_and_avatar_host(self):
        path = self.root / "out.xml"
        xml = feed.build_rss("test", "https://example.org", items=[Item("1", content="old")],
                             image_url="https://pic1.zhimg.com/a.jpg")
        self.assertTrue(feed.write_if_changed(path, xml))
        later = xml.replace("pic1.", "picx.").replace("<lastBuildDate>", "<lastBuildDate>later ")
        self.assertFalse(feed.write_if_changed(path, later))
        self.assertEqual(path.read_text(), xml)
        self.assertTrue(feed.write_if_changed(path, later.replace("a.jpg", "b.jpg")))
        self.assertTrue(feed.write_if_changed(path, later.replace("a.jpg", "b.jpg").replace("old", "new")))

    def test_close_finished_group_on_partial_failure_and_respect_keep_tabs(self):
        config = self.root / "config.yaml"
        config.write_text(
            "concurrency: 2\nfeeds:\n"
            "  - {id: fast, type: bilibili}\n"
            "  - {id: slow, type: zhihu, options: {token: abc}}\n"
        )
        finished = threading.Event()
        closed = []

        def close(bridge):
            closed.append(bridge.session)
            finished.set()
            return 1, []

        def run(source, *args, **kwargs):
            if source.id == "fast":
                raise RuntimeError("test error")
            if not finished.wait(2):
                raise RuntimeError("fast group still open")
            return dict(total=0, dropped=0, grouped=0, held=0, suppressed=0, released=0,
                        added=0, new_visible=0, archived=0, changed=False, path="test.xml")

        with (redirect_stdout(StringIO()), redirect_stderr(StringIO()),
              patch.object(cli, "_setup_signals"), patch.object(cli, "check_bridge"),
              patch.object(cli, "_run_feed", side_effect=run),
              patch.object(Bridge, "close_session", close)):
            self.assertEqual(cli.main(["-c", str(config)]), 1)
            self.assertEqual(closed, ["local-rss-www.bilibili.com", "local-rss-www.zhihu.com"])
            closed.clear()
            self.assertEqual(cli.main(["-c", str(config), "--keep-tabs"]), 1)
            self.assertEqual(closed, [])

    def test_merge_preserves_archive_and_locked_content(self):
        store = Store(self.root / "state.json")
        before = [Item("a", content="full", extra={"content_locked": True, "nested": [1]})]
        merged, added = store.merge_items(before, [Item("a", content="preview")])
        self.assertEqual(added, 0)
        self.assertEqual(merged[0].content, "full")
        merged[0].extra["nested"].append(2)
        self.assertEqual(before[0].extra["nested"], [1])
        self.assertFalse(store.path.exists())

    def test_no_change_no_writes_or_push_and_same_id_edit(self):
        class Local(Provider):
            needs_browser = False
            content = "one"

            def setup(self, bridge):
                pass

            def fetch(self, bridge, known_ids):
                return [Item("id", content=self.content)]

        config = self.root / "config.yaml"
        config.write_text(
            "output: {base_url: https://example.org, hub_url: https://example.org/hub, refresh_nnw: true}\n"
            "feeds:\n  - {id: local, type: test, site_url: https://example.org}\n"
        )
        marker = self.root / "changed"
        paths = [self.root / "output/local.xml", self.root / "state/local.json"]
        with (redirect_stdout(StringIO()), patch.dict(providers._REGISTRY, test=Local),
              patch.dict(os.environ, LOCAL_RSS_CHANGE_FILE=str(marker)),
              patch.object(cli, "_setup_signals"),
              patch.object(cli, "_notify_hub") as ping,
              patch.object(cli.reader, "schedule_refresh") as refresh,
              patch.object(cli.notify, "send") as notify):
            self.assertEqual(cli.main(["-c", str(config)]), 0)
            self.assertEqual(json.loads(marker.read_text()), {
                "https://example.org/local.xml": hashlib.sha256(paths[0].read_bytes()).hexdigest(),
            })
            marker.unlink()
            for path in paths:
                os.utime(path, (1, 1))
            self.assertEqual(cli.main(["-c", str(config)]), 0)
            self.assertEqual([p.stat().st_mtime for p in paths], [1, 1])
            self.assertFalse(marker.exists())
            ping.assert_called_once()
            refresh.assert_called_once()
            Local.content = "two"
            self.assertEqual(cli.main(["-c", str(config)]), 0)
            self.assertEqual(json.loads(marker.read_text()), {
                "https://example.org/local.xml": hashlib.sha256(paths[0].read_bytes()).hexdigest(),
            })
            self.assertEqual(ping.call_count, 2)
            self.assertEqual(refresh.call_count, 2)
            self.assertEqual(refresh.call_args.args[0], json.loads(marker.read_text()))
            notify.assert_called_once()
            self.assertIn("two", paths[0].read_text())

            # 正常的 run.sh 不设置外部更新标记，后台任务依然需要本轮摘要。
            os.environ.pop("LOCAL_RSS_CHANGE_FILE")
            Local.content = "three"
            self.assertEqual(cli.main(["-c", str(config)]), 0)
            self.assertEqual(refresh.call_count, 3)
            self.assertEqual(refresh.call_args.args[0], {
                "https://example.org/local.xml": hashlib.sha256(paths[0].read_bytes()).hexdigest(),
            })
            config.write_text(config.read_text().replace("refresh_nnw: true", "refresh_nnw: false"))
            Local.content = "four"
            self.assertEqual(cli.main(["-c", str(config)]), 0)
            self.assertEqual(refresh.call_count, 3)
            self.assertEqual(ping.call_count, 4)


if __name__ == "__main__":
    unittest.main()
