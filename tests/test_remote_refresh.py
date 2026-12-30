"""隔离测试 Chrome 线程、远端镜像以及与被测主机独立的监控。"""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

from deploy import heartbeat
from deploy.watch import watch
from localrss import cli, feed, mirror
from localrss.chrome import ChromeBridge
from localrss.config import load_config
from localrss.models import Item
from localrss.store import Store


class MirrorTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = self.base / "config.yaml"
        config.write_text("""
adaptive_schedule: true
output: {base_url: 'http://local.test', hub_url: 'http://hub.test'}
feeds:
 - {id: topic, mirror_ssh: worker, type: bilibili}
 - {id: other, mirror_ssh: worker, type: zhihu}
 - {id: local, type: wechat_mp}
""")
        self.cfg = load_config(config)
        self.source = self.cfg.feeds[0]
        self.root = self.cfg.state_dir / ".mirror/worker"
        self.state = self.root / "state/topic.json"
        Store(self.state).save([Item("post", content="消息")])
        (self.root / "state/.schedule").mkdir()
        (self.root / "state/.schedule/topic.json").write_text("{}")
        self.xml = self.root / "output/topic.xml"
        self.xml.parent.mkdir()
        self.xml.write_bytes(feed.build_rss(
            "Topic", "https://example.org", items=[Item("post", content="消息")],
            self_url="http://remote/topic.xml", hub_url="http://remote/hub", as_bytes=True))

    def sync(self):
        return mirror.sync([self.source], self.cfg, threading.Event(), False, cli._feed_url)[0]

    def test_background_only_mirrors_and_preserves_local_subscription(self):
        with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="1"),
              patch.object(mirror, "backup_archive") as archive,
              patch.object(mirror.subprocess, "run") as run):
            _, row, error = self.sync()
            self.assertIsNone(error)
            self.assertEqual(row["new_visible"], 1)
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][0], "rsync")
            self.assertNotIn("chrome", run.call_args.kwargs["input"])
            archive.assert_called_once()
            xml = (self.cfg.output_dir / "topic.xml").read_text()
            self.assertIn('href="http://local.test/topic.xml" rel="self"', xml)
            self.assertIn('href="http://hub.test" rel="hub"', xml)
            self.assertIn("消息", xml)
            self.assertNotIn("http://remote", xml)
            self.assertEqual(self.sync()[1]["new_visible"], 0)
            self.assertFalse(self.sync()[1]["changed"])

    def test_manual_goes_to_remote_once_no_local_browser(self):
        with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="0"),
              patch.object(mirror.subprocess, "run", return_value=Mock(returncode=0)) as run):
            self.assertIsNone(self.sync()[2])
            self.assertEqual(run.call_count, 2)
            self.assertIn("./deploy/linux-refresh.sh -- topic", run.call_args_list[0].args[0][-1])
            self.assertEqual(run.call_args_list[1].args[0][0], "rsync")
        groups = cli._feed_groups(self.cfg.feeds, cli.providers.available_types())
        self.assertEqual(len(groups), 2)
        self.assertFalse(cli._needs_browser(self.source, cli.providers.available_types()))

    def test_partial_remote_failure_only_downloads_completed_feeds(self):
        result = subprocess.CompletedProcess([], 1, '部分失败\nLOCAL_RSS_COMPLETED=["topic"]\n')
        with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="0"),
              patch.object(mirror.subprocess, "run", side_effect=[result, None]) as run):
            rows = mirror.sync(self.cfg.feeds[:2], self.cfg, threading.Event(), False, cli._feed_url)
            self.assertEqual(rows[0][1]["new_visible"], 1)
            self.assertIsInstance(rows[1][2], RuntimeError)
            self.assertNotIn("other", run.call_args.kwargs["input"])
            self.assertIn("output/topic.xml", run.call_args.kwargs["input"])

    def test_remote_failure_without_confirmed_success_never_installs_old_cache(self):
        for status, output in [(255, ""), (1, "没有结果"), (1, 'LOCAL_RSS_COMPLETED=["foreign"]\n')]:
            result = subprocess.CompletedProcess([], status, output)
            with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="0"),
                  patch.object(mirror.subprocess, "run", return_value=result) as run,
                  self.assertRaises(subprocess.CalledProcessError)):
                self.sync()
            run.assert_called_once()

    def test_archive_upload_requires_opt_in_and_only_sends_selected_articles(self):
        directory = self.cfg.archive_dir
        directory.mkdir()
        for name in ("local.jsonl", "local.20261229-010203-1.jsonl.gz", "local.other.jsonl",
                     "local.memory.json", "topic.jsonl", "local.db"):
            (directory / name).touch()
        with patch.object(mirror.subprocess, "run") as run:
            mirror.backup_local_articles(self.cfg, "worker")
            self.cfg.feeds[-1].options["archive_backup_ssh"] = "worker"
            mirror.backup_local_articles(self.cfg, "other")
            run.assert_not_called()
            mirror.backup_local_articles(self.cfg, "worker")
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs["input"].splitlines(),
                             ["local.20261229-010203-1.jsonl.gz", "local.jsonl"])
            self.assertEqual(run.call_args.args[0][-1], "worker:.local/share/local-rss-backup/mac/")

    def test_invalid_or_mixed_snapshots_keep_last_valid_xml(self):
        with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="1"),
              patch.object(mirror, "backup_archive"), patch.object(mirror.subprocess, "run")):
            self.sync()
            cached = self.cfg.output_dir / "topic.xml"
            saved = cached.read_bytes()
            Store(self.state).save([Item("other")])
            self.assertIsInstance(self.sync()[2], ValueError)
            self.xml.write_bytes(b"<invalid")
            self.assertIsInstance(self.sync()[2], ET.ParseError)
            self.assertEqual(cached.read_bytes(), saved)


class ChromeTests(unittest.TestCase):
    def test_navigation_evaluation_and_shutdown_share_one_worker(self):
        bridge = ChromeBridge(Path("/unused"), "www.zhihu.com", None)
        threads = []
        def mark(*a, **kw):
            threads.append(threading.get_ident())

        def start():
            bridge.context = Mock()
            bridge.page = Mock()
            bridge.page.goto.side_effect = mark
            bridge.page.evaluate.side_effect = lambda code: (mark(), 42)[1]
            bridge.context.close.side_effect = mark

        with patch.object(bridge, "_open", start):
            self.assertFalse(bridge.session_tabs())
            bridge.call("navigate", {"url": "https://www.zhihu.com"})
            self.assertEqual(bridge.evaluate("42"), 42)
            self.assertEqual(bridge.close_session(), (1, []))
        self.assertEqual(len(threads), 3)
        self.assertEqual(len(set(threads)), 1)
        self.assertNotEqual(threads[0], threading.get_ident())


class WatchTests(unittest.TestCase):
    def test_debounce_and_recovery_without_duplicates(self):
        state = {}
        for n, down in enumerate([False, True, False, True, True, True, True, False, False]):
            watch.update(state, ["断线"] if down else [], 1800000000 + n * 300)
        self.assertEqual([x[1] for x in state["events"]], ["已恢复", "异常 · 断线", "监控已启用"])
        entries = ET.fromstring(watch.render(state["events"])).findall("./channel/item")
        self.assertEqual(len({x.findtext("guid") for x in entries}), 3)

    def test_unreachable_producer_does_not_block_alert(self):
        with patch.object(watch.HTTP, "open", side_effect=TimeoutError):
            issues = watch.check(1800000000)
        self.assertTrue(any("心跳" in x for x in issues))
        self.assertTrue(any("WebSub" in x for x in issues))

    def test_heartbeat_and_websub_lag_are_independent(self):
        now = 1800000000
        rows = [dict(id=str(i), output={"items": 0}, errors=[], delivery="已确认", pending_archive=False)
                for i in range(10)]
        response = Mock(status=200)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with (patch.object(watch.HTTP, "open", return_value=response),
              patch.object(Path, "read_text", return_value=json.dumps({"last": now}))):
            response.read.return_value = heartbeat.heartbeat(rows, 0, now)
            self.assertFalse(watch.check(now))
            self.assertTrue(any("中断" in x for x in watch.check(now + 2100)))
            rows[1]["delivery"] = "摘要不符"
            response.read.return_value = heartbeat.heartbeat(rows, 0, now)
            self.assertEqual(watch.check(now), ["1 WebSub 摘要不符"])
            self.assertTrue(any("80 分钟" in x for x in watch.check(now + 5000)))
