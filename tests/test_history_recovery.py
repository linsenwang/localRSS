"""观看历史的跨页去重和提交中断恢复。只使用合成响应和临时归档。"""

import csv
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import bilibili_history as history
from localrss.bridge import Bridge, StopRequested
from tests.test_bilibili_history import LOGIN, item, page, response


class HistoryRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "bilibili-history"
        self.folder.mkdir()
        self.raw = self.folder / "history.json"
        self.table = self.folder / "history.csv"
        self.status = self.folder / "status.json"
        self.bridge = Mock(spec=Bridge)
        wait = patch.object(history.time, "sleep")
        wait.start()
        self.addCleanup(wait.stop)

    def refresh(self, *responses):
        self.bridge.fetch_json.side_effect = responses
        with redirect_stdout(StringIO()):
            history.backup_daily(self.bridge, self.root, "RSS")

    def test_overlap_keeps_newest_progress_and_distinct_rewatches(self):
        self.raw.write_text(json.dumps([item(100), item(50)]))
        self.refresh(LOGIN, page(item(200), item(100, -1)), page(item(100, 1), item(50)), LOGIN)
        self.assertEqual(json.loads(self.raw.read_text()), [item(200), item(100, -1), item(50)])
        with self.table.open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[1]["播放进度"], "已看完")
        self.assertEqual(json.loads(self.status.read_text())["added"], 1)

    def test_same_page_keeps_first_snapshot_even_when_rewound(self):
        self.raw.write_text(json.dumps([item(100, 7)]))
        self.refresh(LOGIN, page(item(100, 2), item(100, 6)), LOGIN)
        self.assertEqual(json.loads(self.raw.read_text()), [item(100, 2)])

    def test_invalid_response_does_not_publish_partial_page_or_echo_body(self):
        self.raw.write_text(json.dumps([item(100)]))
        original = self.raw.read_bytes()
        for bad in (None, "private-text", {"ok": True, "body": ["private-text"]},
                    dict(page(), ok="false"), {"ok": True, "body": dict(page()["body"], code=False)},
                    {"ok": False, "status": "private-text", "body": {"code": "private-text"}},
                    {"ok": True, "body": {"code": 0, "data": "private-text"}}):
            with self.subTest(bad=bad), self.assertRaises(RuntimeError) as caught:
                self.refresh(LOGIN, page(item(200)), bad)
            self.assertNotIn("private-text", str(caught.exception))
            self.assertEqual(self.raw.read_bytes(), original)
            self.assertFalse(self.status.exists())
            self.assertFalse(self.table.exists())

    def test_bad_cursor_or_record_aborts_cleanly(self):
        for bad in (response(list=[item(100)], cursor=None),
                    response(list=[item(100)], cursor={"max": 1, "view_at": True, "business": "archive"}),
                    response(list=[item(100)], cursor={}), page({"history": {}})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.refresh(LOGIN, bad)
            self.assertFalse(self.status.exists())
            self.assertFalse(self.raw.exists())

    def test_malformed_login_never_starts_history_scan(self):
        for bad in (response(isLogin="false", mid=88), response(isLogin=True, mid="0"),
                    response(isLogin=True, mid=-1), response(isLogin=True, mid={})):
            self.bridge.reset_mock()
            with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                self.refresh(bad)
            self.bridge.fetch_json.assert_called_once_with(history.API + "nav")
            self.assertEqual(list(self.folder.iterdir()), [])

    def test_stopped_scan_leaves_saved_snapshot_untouched(self):
        self.raw.write_text(json.dumps([item(100)]))
        original = self.raw.read_bytes()
        with self.assertRaises(StopRequested):
            self.refresh(LOGIN, page(item(200)), StopRequested())
        self.assertEqual(self.raw.read_bytes(), original)
        self.assertFalse(self.status.exists())

    def test_invalid_existing_archive_is_never_treated_as_empty(self):
        self.raw.write_text("{}")
        with self.assertRaises(ValueError):
            self.refresh(LOGIN, page(item(200)), page(), LOGIN)
        self.assertEqual(self.raw.read_text(), "{}")
        self.assertFalse(self.status.exists())

    def test_invalid_status_is_never_treated_as_unowned(self):
        self.raw.write_text(json.dumps([item(100)]))
        for status in ({}, [], {"uid": 88, "total": "1"}):
            self.status.write_text(json.dumps(status))
            with self.subTest(status=status), self.assertRaises(ValueError):
                self.refresh()
            self.assertEqual(json.loads(self.raw.read_text()), [item(100)])
            self.assertEqual(json.loads(self.status.read_text()), status)
            self.bridge.ensure_tab.assert_not_called()

    def test_reject_incomplete_or_conflicting_pending_backup(self):
        self.raw.write_text(json.dumps([item(100)]))
        self.table.write_text("old CSV")
        self.status.write_text(json.dumps({"uid": 88, "total": 1}))
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        pending = self.folder / ".pending"
        pending.mkdir()
        (pending / self.raw.name).write_text(json.dumps([item(200)]))
        for uid, total, complete in [(88, 1, False), (99, 1, True), (88, 0, True)]:
            if complete:
                (pending / self.table.name).write_text("new CSV")
            (pending / self.status.name).write_text(json.dumps({"uid": uid, "total": total}))
            with self.subTest(uid=uid, total=total, complete=complete), self.assertRaises(RuntimeError):
                self.refresh()
            self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir() if p.is_file()}, before)
            self.bridge.ensure_tab.assert_not_called()

    def test_staging_failure_does_not_change_any_previous_file(self):
        self.raw.write_text(json.dumps([item(100)]))
        self.table.write_text("old CSV")
        self.status.write_text(json.dumps({"date": "2025-01-01", "uid": 88, "total": 1}))
        before = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        with (patch.object(history, "_row", side_effect=OSError("no space")),
              self.assertRaises(OSError)):
            self.refresh(LOGIN, page(item(100, -1)), LOGIN)
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, before)

    def test_resume_after_each_interrupted_rename_keeps_account_and_counts(self):
        replace = os.replace
        for target in (self.raw, self.table, self.status):
            def interrupt(source, dest, failed=target):
                if Path(dest) == failed:
                    raise OSError("interrupted")
                return replace(source, dest)

            with (self.subTest(target=target.name),
                  patch.object(history.os, "replace", side_effect=interrupt),
                  self.assertRaises(OSError)):
                self.refresh(LOGIN, page(item(100, -1)), page(), LOGIN)
            self.assertFalse(self.status.exists())
            # 新一轮即使浏览器已经退出或换号，也先完成上轮已核对过账号的快照。
            self.bridge.reset_mock()
            self.refresh(response(isLogin=True, mid=99), page(item(200)), page(), response(isLogin=True, mid=99))
            self.bridge.ensure_tab.assert_not_called()
            self.assertEqual(json.loads(self.raw.read_text()), [item(100, -1)])
            self.assertEqual(set(self.folder.iterdir()), {self.raw, self.table, self.status})
            status = json.loads(self.status.read_text())
            self.assertEqual((status["uid"], status["total"], status["added"]), (88, 1, 1))
            with self.table.open(encoding="utf-8-sig") as f:
                self.assertEqual([r["播放进度"] for r in csv.DictReader(f)], ["已看完"])
            for path in (self.raw, self.table, self.status):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.unlink()
