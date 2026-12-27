"""用临时目录和假的 WebBridge 测试定时刷新，不访问真实浏览器或 PM2。"""

import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class ScheduleTests(unittest.TestCase):
    def test_calendar_only(self):
        job = plistlib.loads((ROOT / "deploy/com.localrss.refresh.plist").read_bytes())
        self.assertEqual(job["StartCalendarInterval"], [{"Minute": 2}, {"Minute": 32}])
        for key in ("RunAtLoad", "KeepAlive", "StartInterval"):
            self.assertFalse(job.get(key))
        subprocess.run(["/bin/bash", "-n", "-c", job["ProgramArguments"][2]], check=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for script in ("main.sh", "run.sh", "ecosystem.config.js"):
            shutil.copy(ROOT / script, self.root)
        bridge = self.root / ".kimi-webbridge/bin/kimi-webbridge"
        bridge.parent.mkdir(parents=True)
        bridge.write_text("#!/bin/sh\necho '{\"running\":true}'\n")
        bridge.chmod(0o755)
        (self.root / "rss.py").write_text(
            "import os, sys\n"
            "assert 'LOCAL_RSS_CHANGE_FILE' not in os.environ\n"
            "with open('calls', 'a') as f: print('called', os.environ['LOCAL_RSS_SCHEDULED'], file=f)\n"
            "sys.exit(int(os.environ['TEST_STATUS']))\n"
        )

    def refresh(self, *args, status=0):
        env = dict(HOME=str(self.root), TMPDIR=str(self.root), PYTHON=sys.executable,
                   PATH=os.defpath, pm_id="5", TEST_STATUS=str(status))
        result = subprocess.run(args or ["./run.sh"], cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr)
        return (self.root / "calls").read_text().count("called")

    def test_skip_after_completion_and_allow_manual_refresh(self):
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.refresh(), 1)
        self.assertEqual(self.refresh("./main.sh"), 2)
        self.assertEqual(self.refresh("./run.sh", "ithome"), 3)
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         ["called 1", "called 0", "called 0"])
        self.assertEqual(self.refresh(), 3)
        lock = self.root / "local-rss-run.lock"
        lock.write_text(f"0\n{int(time.time()) - 61}\n")
        self.assertEqual(self.refresh(), 4)

    def test_failed_run_can_retry_immediately(self):
        self.assertEqual(self.refresh(status=2), 1)
        self.assertEqual(self.refresh(), 2)

    def test_partial_failure_still_counts_as_completed(self):
        self.assertEqual(self.refresh(status=1), 1)
        self.assertEqual(self.refresh(), 1)
