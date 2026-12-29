"""按本地时间验证调度，不调用真实浏览器和系统服务。"""

import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import cli, schedule
from localrss.archive import Archive
from localrss.config import load_config, FeedConfig
from localrss.models import Item
from localrss.store import Store


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / "config.yaml"
        self.config.write_text("""
adaptive_schedule: true
output: {notify: false}
feeds:
 - {id: f, type: bilibili}
 - {id: shop, type: xiaomi_shop}
""")
        self.cfg = load_config(self.config)
        self.feed, self.shop = self.cfg.feeds
        self.now = datetime(2026, 12, 29, 10, 6)
        self.stamp = int(self.now.timestamp())
        self.out = self.enterContext(redirect_stdout(StringIO()))
        self.enterContext(redirect_stderr(StringIO()))

    def test_delay_handles_fractional_seconds_and_midnight(self):
        for published, expected in [
            ("10:00:39", "10:06"), ("10:01:00", "10:06"),
            ("10:01:00.001", "10:21"), ("10:30:00", "10:36"), ("23:58:00", "00:06")
        ]:
            dt = datetime.fromisoformat(f"2026-12-29T{published}")
            t = schedule._published(Item("id", published=dt))
            self.assertEqual(datetime.fromtimestamp(t).strftime("%H:%M"), expected)
            self.assertGreaterEqual(t - dt.timestamp(), 300)

    def test_peak_follows_distribution_and_old_samples_expire(self):
        day = self.now.date()
        def peak(hour):
            return {int((self.now.replace(hour=hour, minute=m) - timedelta(days=n)).timestamp())
                    for n in range(1, 20) for m in (6, 21, 36, 51)}
        for hour in (10, 18):
            plan = schedule.plan(self.feed, peak(hour), day)
            self.assertTrue(set(range(4 * hour, 4 * hour + 4)).issubset(plan))
            self.assertLess(len(plan), 48)
            self.assertEqual(plan[0], 0)
            self.assertLessEqual(max(b - a for a, b in zip(plan, plan[1:] + [96])), 4)
        self.assertEqual(schedule.plan(self.feed, peak(10), day + timedelta(days=43)),
                         schedule.plan(self.feed, set(), day))
        self.assertEqual(schedule.plan(self.feed, set(), day, cold=True), list(range(0, 96, 2)))
        for f in (FeedConfig("b", "bilibili_notify"),
                  FeedConfig("z", "zhihu", options={"mode": "notifications"})):
            slots = schedule.plan(f, peak(11), day)
            self.assertLessEqual(max(b - a for a, b in zip(slots, slots[1:] + [96])), 2)

    def test_seed_deduplicates_slot_and_skips_derived_items_and_future(self):
        old = self.now - timedelta(days=1, minutes=6)
        Archive(self.cfg.archive_dir, "f").append([Item("a", published=old)])
        Store(self.cfg.state_dir / "f.json").save([
            Item("b", published=old), Item("future", published=self.now + timedelta(days=7)),
            Item("digest", published=old + timedelta(hours=2), extra={"kind": "image_digest"}),
        ])
        self.assertEqual(schedule._seed(self.cfg, self.feed, self.stamp), {self.stamp - 86400})
        self.assertEqual(cli.main(["-c", str(self.config), "--schedule", "f"]), 0)
        self.assertIn("[f]", self.out.getvalue())
        self.assertNotIn("[shop]", self.out.getvalue())
        self.assertFalse((self.cfg.state_dir / ".schedule").exists())

    def test_shop_uses_discovery_not_midnight_and_keeps_learning_without_log(self):
        self.cfg.log_dir.mkdir()
        log = self.cfg.log_dir / "pm2-out.log"
        log.write_text("""2026-12-27T10:02:06: [shop] 新增 1 条
2026-12-27T12:02:06: [shop] 新增 1 条（抓到 0 条新记录）
2026-12-28T10:02:06: [shop] 新增 0 条（抓到 3 条新记录）
""")
        schedule.record(self.cfg, self.shop, self.stamp, [Item("a", published=self.now.replace(hour=0, minute=0))], False)
        log.unlink()
        schedule.record(self.cfg, self.shop, self.stamp + 900, [], False)
        data = schedule._load(self.cfg, self.shop, self.stamp + 900)
        self.assertEqual(data["samples"], [self.stamp - 2 * 86400, self.stamp - 86400, self.stamp])
        self.assertEqual(data["last"], self.stamp + 900)

    def test_wake_retry_and_missing_or_damaged_files(self):
        cfg, feed, t = self.cfg, self.feed, self.stamp
        cfg.output_dir.mkdir()
        (cfg.output_dir / feed.filename).touch()
        Store(cfg.state_dir / "f.json").save([])
        self.assertTrue(schedule.due(cfg, feed, t))
        schedule.record(cfg, feed, t, [], False)
        self.assertFalse(schedule.due(cfg, feed, t + 1799))
        self.assertTrue(schedule.due(cfg, feed, t + 1800))
        self.assertTrue(schedule.due(cfg, feed, t + 7500))
        schedule.record(cfg, feed, t + 7500, [], False)
        self.assertFalse(schedule.due(cfg, feed, t + 7501))
        schedule.record(cfg, feed, t + 7502, [], True)
        self.assertTrue(schedule.due(cfg, feed, t + 8100))
        schedule.record(cfg, feed, t + 8100, [], False)
        self.assertFalse(schedule.due(cfg, feed, t + 8101))
        pending = cfg.state_dir / ".pending"
        pending.mkdir()
        for suffix in (".archive.json", ".websub"):
            marker = pending / ("f" + suffix)
            marker.touch()
            self.assertTrue(schedule.due(cfg, feed, t + 8101))
            marker.unlink()
        for contents in ("{", json.dumps({"last": t, "samples": ["wrong"]})):
            schedule._path(cfg, feed).write_text(contents)
            self.assertTrue(schedule.due(cfg, feed, t + 8101))

    def test_manual_force_and_explicit_feeds_bypass_scheduled_selection(self):
        args = ["-c", str(self.config)]
        with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="1"),
              patch.object(schedule, "due", return_value=False) as due,
              patch.object(cli, "_refresh", return_value=0) as refresh):
            self.assertEqual(cli.main(args), 0)
            refresh.assert_not_called()
            due.side_effect = lambda cfg, f, now: f.id == "shop"
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(refresh.call_args.args[1], [self.shop])
            self.assertEqual(cli.main(args + ["f"]), 0)
            self.assertEqual(refresh.call_args.args[1], [self.feed])
            self.assertEqual(cli.main(args + ["--force"]), 0)
            self.assertEqual(refresh.call_args.args[1], self.cfg.feeds)
            os.environ["LOCAL_RSS_SCHEDULED"] = "0"
            self.assertEqual(cli.main(args), 0)
            self.assertEqual(refresh.call_args.args[1], self.cfg.feeds)
