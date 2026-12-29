"""用临时目录和假的 WebBridge 测试定时刷新，不访问真实浏览器或 PM2。"""

import os
import plistlib
import shutil
import socket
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
        from localrss.schedule import OFFSET, STEP
        self.assertEqual(job["StartCalendarInterval"],
                         [{"Minute": m} for m in range(OFFSET // 60 + 1, 60, STEP // 60)])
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
        lock = self.root / "state/.locks/refresh.lock"
        lock.write_text(f"0\n{int(time.time()) - 61}\n")
        self.assertEqual(self.refresh(), 4)

    def test_failed_run_can_retry_immediately(self):
        self.assertEqual(self.refresh(status=2), 1)
        self.assertEqual(self.refresh(), 2)

    def test_partial_failure_still_counts_as_completed(self):
        self.assertEqual(self.refresh(status=1), 1)
        self.assertEqual(self.refresh(), 1)

    def launch(self, pid, *, expected=0, custom_home=False):
        # 直接测试 plist 里的脚本，PATH 上只有替身，没有系统安装的 pm2。
        job = plistlib.loads((ROOT / "deploy/com.localrss.refresh.plist").read_bytes())
        pm2 = self.root / "pm2"
        pm2.write_text('#!/bin/bash\necho "$*" >> pm2-calls\n'
                       'if [ "$1" = pid ]; then echo "$FAKE_PID"; fi\n')
        pm2.chmod(0o700)
        if not (self.root / "python3").exists():
            (self.root / "python3").symlink_to(sys.executable)
        env = dict(HOME=str(self.root), PATH=str(self.root), FAKE_PID=pid)
        if custom_home:
            env["PM2_HOME"] = str(self.root / "custom")
        calls = self.root / "pm2-calls"
        calls.unlink(missing_ok=True)
        result = subprocess.run(job["ProgramArguments"], cwd=self.root, env=env,
                                capture_output=True, text=True, timeout=4)
        self.assertEqual(result.returncode, expected, result.stderr)
        return calls.read_text().splitlines() if calls.exists() else []

    def test_launch_skips_missing_daemon_and_stale_socket(self):
        self.assertEqual(self.launch("0", expected=69), [])
        (self.root / ".pm2").mkdir()
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(str(self.root / ".pm2/rpc.sock"))
        self.assertEqual(self.launch("0", expected=69), [])

    def test_launch_restarts_only_single_registered_idle_process(self):
        for custom in (False, True):
            directory = self.root / ("custom" if custom else ".pm2")
            directory.mkdir()
            with socket.socket(socket.AF_UNIX) as sock:
                sock.bind(str(directory / "rpc.sock"))
                sock.listen(12)
                for pid, code in [("0", 0), ("123", 0), ("", 69), ("0\n0", 1), ("bad", 1)]:
                    with self.subTest(custom=custom, pid=pid):
                        calls = self.launch(pid, expected=code, custom_home=custom)
                        self.assertEqual(calls, ["pid local-rss"] + (
                            ["restart local-rss --cron-restart 0 --silent"] if pid == "0" else []
                        ))
                sock.settimeout(0.1)
                for _ in range(5):
                    conn, _ = sock.accept()
                    with conn:
                        self.assertEqual(conn.recv(100), b"")
