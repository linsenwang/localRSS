"""只使用模拟命令与 Python 子进程，避免向真实桌面发送通知。"""

import io
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from localrss import notify


class NotifierTests(unittest.TestCase):
    def test_unused_command_output_may_contain_arbitrary_bytes(self):
        for code in (0, 7):
            with self.subTest(code=code):
                stub = ("import os; os.write(1, b'\\xff'); "
                        f"os.write(2, b'\\xfePRIVATE'); raise SystemExit({code})")
                ok, detail = notify._run([sys.executable, "-I", "-c", stub])
                self.assertEqual(ok, code == 0)
                self.assertNotIn("PRIVATE", detail)
                if code:
                    self.assertIn(str(code), detail)

    def test_unavailable_executables_do_not_mask_a_usable_one(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            unusable = root / "broken"
            unusable.touch(mode=0o600)
            usable = root / "ok"
            usable.write_text("#!/bin/sh\nexit 0\n")
            usable.chmod(0o700)
            paths = tuple(map(str, (root, unusable, usable)))
            with (patch.object(notify, "_TERMINAL_NOTIFIER_CANDIDATES", paths),
                  patch.dict(os.environ, PATH=folder)):
                self.assertEqual(notify._terminal_notifier(), str(usable))
                usable.unlink()
                self.assertFalse(notify._terminal_notifier())

    def test_success_uses_one_notifier_and_preserves_quoted_arguments(self):
        application = "/Applications/Mary's Reader.app"
        body = '动态 "最新"\n换行'
        with (patch.object(notify, "_terminal_notifier", return_value="stub"),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
            self.assertTrue(notify.send("本地 RSS", body, "更新", application))
        run.assert_called_once()
        command = run.call_args.args[0]
        self.assertEqual(command[command.index("-message") + 1], body)
        self.assertEqual(command[command.index("-subtitle") + 1], "更新")
        self.assertEqual(shlex.split(command[-1]), ["/usr/bin/open", "-a", application])
        self.assertFalse(run.call_args.kwargs.get("shell"))
        self.assertEqual(run.call_args.kwargs["timeout"], 15)

    def test_no_terminal_notifier_only_uses_osascript(self):
        body = '正文 "引号" \\ 换行\n'
        with (patch.object(notify, "_terminal_notifier", return_value=""),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run):
            self.assertTrue(notify.send("本地 RSS", body))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["osascript", "-e", notify.SCRIPT, body, "本地 RSS", ""])

    def test_fallback_when_notifier_disappears_or_times_out(self):
        for cause in (FileNotFoundError("PRIVATE"), PermissionError("PRIVATE"),
                      subprocess.TimeoutExpired(["stub", "PRIVATE"], 15),
                      subprocess.SubprocessError("PRIVATE")):
            with (self.subTest(cause=type(cause).__name__),
                  patch.object(notify, "_terminal_notifier", return_value="stub"),
                  patch.object(subprocess, "run", side_effect=[cause, subprocess.CompletedProcess([], 0)]) as run,
                  redirect_stderr(io.StringIO()) as log):
                self.assertTrue(notify.send("本地 RSS", "PRIVATE"))
                self.assertEqual([c.args[0][0] for c in run.call_args_list], ["stub", "osascript"])
                self.assertNotIn("PRIVATE", log.getvalue())

    def test_notifier_lookup_failure_can_still_use_osascript(self):
        with (patch.object(notify, "_terminal_notifier", side_effect=OSError("PRIVATE")),
              patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run,
              redirect_stderr(io.StringIO()) as log):
            self.assertTrue(notify.send("本地 RSS", "消息"))
        self.assertEqual(run.call_args.args[0][0], "osascript")
        self.assertNotIn("PRIVATE", log.getvalue())

    def test_failure_logs_neither_arguments_nor_tool_output(self):
        failures = [subprocess.CompletedProcess([], 9, stderr="PRIVATE"),
                    subprocess.TimeoutExpired(["fake", "PRIVATE"], 15)]
        with (patch.object(notify, "_terminal_notifier", return_value="stub"),
              patch.object(subprocess, "run", side_effect=failures) as run,
              redirect_stderr(io.StringIO()) as log):
            self.assertFalse(notify.send("PRIVATE", "PRIVATE"))
        self.assertEqual(run.call_count, 2)
        self.assertNotIn("PRIVATE", log.getvalue())
        self.assertIn("9", log.getvalue())
        self.assertIn("超时", log.getvalue())

    def test_invalid_arguments_do_not_abort_refresh(self):
        with (patch.object(notify, "_terminal_notifier", return_value="stub"),
              patch.object(subprocess, "run", side_effect=ValueError("PRIVATE")),
              redirect_stderr(io.StringIO()) as log):
            self.assertFalse(notify.send("本地 RSS", "PRIVATE\0"))
            self.assertFalse(notify.send("本地 RSS", "消息", open_app=["PRIVATE"]))
        self.assertNotIn("PRIVATE", log.getvalue())
