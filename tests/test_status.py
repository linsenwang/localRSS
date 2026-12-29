"""单进程离线状态概览和只读命令入口。"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import cli, feed
from localrss.archive import Archive
from localrss.models import Item
from localrss.store import Store

ROOT = Path(__file__).resolve().parents[1]


class StatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = self.root / "config.yaml"
        self.cfg.write_text("""
output:
  dir: custom
  state_dir: cache
  archive_dir: past
  base_url: https://example.org
  hub_url: https://example.org/hub
feeds:
  - {id: a, type: ithome, file: nested/a.xml}
  - {id: b, type: ithome, archive: false}
  - {id: disabled, type: latepost, enabled: false}
""")
        self.out = self.root / "custom/nested/a.xml"
        self.state = self.root / "cache/a.json"

    def status(self, *args, code=0):
        with (patch.object(cli, "check_bridge") as bridge, patch.object(cli, "_run_feed") as run,
              redirect_stdout(StringIO()) as log, redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main(["-c", str(self.cfg), "--status", "--json", *args]),
                             code, err.getvalue())
        bridge.assert_not_called()
        run.assert_not_called()
        self.assertNotIn("sensitive", log.getvalue())
        return json.loads(log.getvalue())

    def test_empty_status_is_read_only(self):
        rows = self.status()
        self.assertEqual([row["id"] for row in rows], ["a", "b"])
        self.assertIsNone(rows[0]["output"])
        self.assertIsNone(rows[1]["archive"])
        self.assertEqual(list(self.root.iterdir()), [self.cfg])

    def test_status_respects_configured_paths_and_checks_delivery(self):
        items = [Item("a", "sensitive", extra={"content_locked": True})]
        feed.write_if_changed(self.out, feed.build_rss("sensitive", "url", items=items))
        Store(self.state).save(items)
        topic = "https://example.org/nested/a.xml"
        (self.root / "cache/hub.json").write_text(json.dumps({
            "subscriptions": {topic: [{"callback": "sensitive", "lease_end": 5_000_000_000}]},
            "digests": {topic: hashlib.sha256(self.out.read_bytes()).hexdigest()},
        }))
        Archive(self.root / "past", "a").append(items)
        with patch.object(Archive, "iter_items", side_effect=AssertionError("expensive scan")):
            row, = self.status("a")
        self.assertEqual((row["output"]["items"], row["state"]["fulltext"]), (1, 1))
        self.assertEqual(row["delivery"], "已确认")
        self.assertGreater(row["archive"]["bytes"], 0)
        self.assertNotIn("digest", row["output"])
        self.assertEqual(row["errors"], [])

    def test_corrupt_one_source_does_not_hide_other_rows(self):
        self.state.parent.mkdir()
        self.state.write_text("{sensitive")
        self.out.parent.mkdir(parents=True)
        self.out.write_text("<invalid>")
        a, b = self.status(code=1)
        self.assertEqual(len(a["errors"]), 2)
        self.assertEqual(b["errors"], [])
        self.assertEqual(self.state.read_text(), "{sensitive")

    def test_duplicate_guid_and_pending_records(self):
        item = Item("a")
        feed.write_if_changed(self.out, "<rss><channel>" + "<item><guid>a</guid></item>" * 2 + "</channel></rss>")
        Store(self.state).save([item])
        pending = self.state.parent / ".pending"
        pending.mkdir()
        (pending / "a.websub").touch()
        (pending / "a.archive.json").touch()
        row, = self.status("a", code=1)
        self.assertEqual(row["output"]["duplicate_guids"], 1)
        self.assertEqual(row["delivery"], "待确认")
        self.assertTrue(row["pending_archive"])

    def test_status_distinguishes_pagination_from_held_and_failed_publication(self):
        records = [
            Item("n", extra={"scan_gap": {"cursor": "sensitive"}, "held": True,
                             "pending_entries": {"at": {"cursor": "sensitive"}, "love": None}}),
            Item("m", extra={"scan_gap": {"cursor": 12}, "pending_entries": 1}),
            Item("old", extra={"scan_gap": None, "rss_unreported": True}),
        ]
        feed.write_if_changed(self.out, feed.build_rss("n", "url", items=[records[1]]))
        Store(self.state).save(records)
        row, = self.status("a")
        state = row["state"]
        self.assertEqual((state["pending_scans"], state["held"], state["unreported"]), (3, 1, 1))
        with redirect_stdout(StringIO()) as log:
            self.assertEqual(cli.main(["--status", "a", "-c", str(self.cfg)]), 0)
        self.assertIn("待补分页 3 处", log.getvalue())
        self.assertIn("待重新发布 1 条", log.getvalue())
        self.assertNotIn("sensitive", log.getvalue())

    def test_streaming_status_ignores_body_markup_and_handles_split_guids(self):
        self.out.parent.mkdir(parents=True)
        # 一个 GUID 横跨 128 KiB 的读取边界，正文里的 XML 片段不算条目。
        xml = '<rss><channel><title>' + 'x' * (128 * 1024 - 58)
        xml += ('</title><item><guid>test &amp; 分块 <![CDATA[<abc>]]></guid>'
                '<description><![CDATA[<item><guid>not an item</guid></item>]]></description></item>'
                '<item><guid>test &amp; 分块 &lt;abc&gt;</guid></item>'
                '<item><guid>  </guid></item><item/><item><guid>unique</guid></item>'
                '</channel></rss>')
        self.out.write_text(xml)
        Store(self.state).save([])
        row, = self.status("a", code=1)
        report = row["output"]
        self.assertEqual((report["items"], report["missing_guids"], report["duplicate_guids"]),
                         (5, 2, 1))
        self.assertEqual(report["bytes"], len(xml.encode()))

    def test_damaged_hub_is_distinct_from_no_subscriptions(self):
        self.state.parent.mkdir()
        (self.state.parent / "hub.json").write_text("{sensitive")
        a, b = self.status(code=1)
        self.assertEqual(a["delivery"], "状态不可读")
        self.assertIn("Hub", b["errors"][0])

    def test_invalid_rss_structure_or_doctype_is_reported(self):
        self.out.parent.mkdir(parents=True)
        for xml in ("<html><channel/></html>", "<rss/>", "<rss><channel>",
                    "<rss><channel><item><guid>a</guid><guid>b</guid></item></channel></rss>",
                    "<rss><channel><item><guid>a<em>b</em></guid></item></channel></rss>",
                    '<!DOCTYPE rss [<!ENTITY n "sensitive">]><rss><channel>&n;</channel></rss>'):
            with self.subTest(xml=xml):
                self.out.write_text(xml)
                row, = self.status("a", code=1)
                self.assertFalse(row["output"])
                self.assertIn("RSS 读取失败", row["errors"][0])

    def test_text_summary_reports_pending_and_missing_state_without_contents(self):
        item = Item("a", "sensitive", extra={"held": True, "content_locked": True})
        Store(self.state).save([item])
        pending = self.state.parent / ".pending"
        pending.mkdir()
        (pending / "a.archive.json").write_text("sensitive")
        with redirect_stdout(StringIO()) as log:
            self.assertEqual(cli.main(["--status", "a", "-c", str(self.cfg)]), 1)
        for expected in ("待发 1", "全文 1", "待补写", "缺少 RSS 输出", "共 1 个源"):
            self.assertIn(expected, log.getvalue())
        self.assertNotIn("sensitive", log.getvalue())

    def test_readonly_commands_never_take_over_an_active_refresh(self):
        shutil.copy(ROOT / "main.sh", self.root)
        (self.root / "rss.py").write_text(
            "import json,os,sys\nprint(json.dumps([sys.argv[1:],os.getenv('LOCAL_RSS_TAKEOVER')]))\n"
        )
        script = self.root / "run.sh"
        script.write_text('#!/bin/bash\necho "$LOCAL_RSS_TAKEOVER $*"\n')
        script.chmod(0o700)
        def run(*args):
            return subprocess.check_output(
                ["/bin/bash", "./main.sh", *args], cwd=self.root, text=True,
                env=dict(HOME=str(self.root), TMPDIR=str(self.root), PYTHON=sys.executable, PATH=os.defpath),
                timeout=5,
            ).strip()
        for args, expected in [
            (["check", "a"], ["--check", "a"]),
            (["list"], ["--list"]),
            (["--list-types"], ["--list-types"]),
            (["-c", "alt.yaml", "--check"], ["-c", "alt.yaml", "--check"]),
            (["status", "--json"], ["--status", "--json"]),
            (["archive", "dump", "a"], ["--archive-dump", "a"]),
            (["-c", "alt.yaml", "--json"], ["-c", "alt.yaml", "--json"]),
            (["--limit=3"], ["--limit=3"]),
            (["--grep", "x"], ["--grep", "x"]),
            (["--froce"], ["--froce"]),
        ]:
            self.assertEqual(json.loads(run(*args)), [expected, None])
        self.assertEqual(run("clean", "-c", "alt.yaml"), "0 --clean -c alt.yaml")
        self.assertEqual(run("--clean"), "0 --clean")
        self.assertEqual(run("force", "a"), "1 --force a")
