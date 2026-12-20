"""用假 WebBridge 验证每日备份，不访问真实账号。"""

import csv
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli
from localrss.bilibili_history import backup_daily
from localrss.bridge import Bridge


def response(**data):
    return {"ok": True, "body": {"code": 0, "data": data}}


def item(ts, progress=5):
    return {"history": {"business": "archive", "oid": 1, "cid": 8},
            "title": "=1+1", "view_at": ts, "progress": progress, "duration": 10}


def page(*items):
    return response(list=list(items), cursor={"max": 1, "view_at": 100, "business": "archive"})


LOGIN = response(isLogin=True, mid=88)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.folder = self.root / "bilibili-history"
        self.folder.mkdir()
        self.raw = self.folder / "history.json"
        self.status = self.folder / "status.json"
        self.raw.write_text(json.dumps([item(100), item(50)]))
        self.bridge = Mock(spec=Bridge)
        wait = patch("localrss.bilibili_history.time.sleep")
        wait.start()
        self.addCleanup(wait.stop)

    def run_backup(self, *responses):
        self.bridge.fetch_json.side_effect = responses
        with redirect_stdout(StringIO()):
            backup_daily(self.bridge, self.root, "RSS")

    def test_merge_rewatch_update_skip_and_next_day(self):
        self.run_backup(LOGIN, page(item(200)), page(item(100, -1)), LOGIN)
        self.assertEqual(json.loads(self.raw.read_text()), [item(200), item(100, -1), item(50)])
        with (self.folder / "history.csv").open(encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[1]["播放进度"], "已看完")
        self.assertEqual(rows[0]["标题"], "'=1+1")
        status = json.loads(self.status.read_text())
        self.assertEqual((status["added"], status["total"]), (1, 3))
        self.bridge.reset_mock()
        self.run_backup()
        self.assertFalse(self.bridge.mock_calls)
        self.status.write_text(json.dumps(dict(status, date="2025-01-01")))
        self.run_backup(LOGIN, page(item(200, -1)), LOGIN)
        self.assertEqual(json.loads(self.status.read_text())["added"], 0)
        self.assertEqual(json.loads(self.raw.read_text())[0]["progress"], -1)

    def test_partial_failure_retries_without_losing_saved_records(self):
        before = self.raw.read_bytes()
        with self.assertRaises(RuntimeError):
            self.run_backup(LOGIN, page(item(200)), {"ok": False})
        self.assertEqual(self.raw.read_bytes(), before)
        self.assertFalse(self.status.exists())
        self.run_backup(LOGIN, page(item(200)), page(), LOGIN)
        self.assertEqual(json.loads(self.status.read_text())["total"], 3)

    def test_stalled_cursor_is_not_a_completed_backup(self):
        with self.assertRaises(ValueError):
            self.run_backup(LOGIN, page(item(200)), page(item(200)))
        self.assertFalse(self.status.exists())

    def test_account_switch_or_login_failure_does_not_replace_files(self):
        before = self.raw.read_bytes()
        other = response(isLogin=True, mid=99)
        self.status.write_text(json.dumps({"uid": 88, "date": "2025-01-01"}))
        for responses in [(response(isLogin=False),), (other,), (LOGIN, page(item(100)), other)]:
            with self.assertRaises(RuntimeError):
                self.run_backup(*responses)
        self.assertEqual(self.raw.read_bytes(), before)
        self.assertFalse((self.folder / "history.csv").exists())

    def test_only_scheduled_refresh_runs_backup_even_when_feed_fails(self):
        cfg = self.root / "config.yaml"
        cfg.write_text("feeds:\n  - id: test\n    type: bilibili\n    options: {backup_history: true}\n")
        with (patch.object(cli, "_setup_signals"), patch.object(cli, "check_bridge"),
              patch.object(cli, "Bridge"), patch.object(cli, "backup_daily") as backup,
              patch.object(cli, "_run_feed", side_effect=RuntimeError("feed error")),
              patch.dict(os.environ, LOCAL_RSS_SCHEDULED="0"),
              redirect_stdout(StringIO()), redirect_stderr(StringIO())):
            args = ["-c", str(cfg), "--keep-tabs"]
            self.assertEqual(cli.main(args), 1)
            backup.assert_not_called()
            os.environ["LOCAL_RSS_SCHEDULED"] = "1"
            self.assertEqual(cli.main(args), 1)
            backup.assert_called_once()
