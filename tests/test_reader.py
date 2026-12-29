import json
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import notify, reader


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.state = self.root / "hub.json"

    def test_wait_only_for_current_live_subscriptions(self):
        hub = {"subscriptions": {"feed": [{"lease_end": time.time() + 600}],
                                 "expired": [{"lease_end": 1}]},
               "digests": {"feed": "old"}}
        self.state.write_text(json.dumps(hub))

        def delivered(_):
            hub["digests"]["feed"] = "new"
            self.state.write_text(json.dumps(hub))

        with patch.object(reader.time, "sleep", side_effect=delivered) as sleep:
            reader.wait_for_pushes({"feed": "new", "other": "x", "expired": "y"}, self.state)
            sleep.assert_called_once()
            reader.wait_for_pushes({"feed": "new"}, self.state)
            sleep.assert_called_once()
        with redirect_stdout(StringIO()) as output:
            reader.wait_for_pushes({"feed": "later"}, self.state, timeout=0)
            self.assertIn("1 个源未确认", output.getvalue())

    def test_background_launch_then_wait_for_menu_and_previous_sync(self):
        calls = [Mock(returncode=0)] + [
            Mock(returncode=0, stdout=s) for s in ("starting", "no-menu", "busy", "ok\n")
        ]
        with (patch.object(reader.shutil, "which", return_value="/bin/hs"),
              patch.object(reader, "running", side_effect=[False, True]),
              patch.object(reader.subprocess, "run", side_effect=calls) as run,
              patch.object(reader.time, "sleep") as sleep, redirect_stdout(StringIO())):
            reader.refresh_nnw()
        self.assertEqual(run.call_args_list[0].args[0],
                         ["/usr/bin/open", "-gj", "-b", reader.BUNDLE_ID])
        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(run.call_args.args[0], ["/bin/hs", "-q", "-c", reader.REFRESH])

    def test_busy_timeout_without_opening_running_app(self):
        with (patch.object(reader.shutil, "which", return_value="/bin/hs"),
              patch.object(reader, "running", return_value=True),
              patch.object(reader.subprocess, "run", return_value=Mock(returncode=0, stdout="busy")) as run,
              self.assertRaisesRegex(RuntimeError, "busy")):
            reader.refresh_nnw(timeout=0)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], "/bin/hs")

    def test_detached_worker_without_inherited_lock_or_pipes(self):
        with (patch.object(reader.subprocess, "Popen") as launch, redirect_stdout(StringIO())):
            reader.schedule_refresh({"topic": "digest"}, self.state, self.root / "logs/nnw.log")
        args = launch.call_args.args[0]
        self.assertEqual(json.loads(args[-2]), {"topic": "digest"})
        self.assertEqual(args[-1], str(self.state))
        kwargs = launch.call_args.kwargs
        self.assertTrue(kwargs["close_fds"])
        self.assertTrue(kwargs["start_new_session"])
        self.assertEqual(kwargs["stdin"], reader.subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], reader.subprocess.STDOUT)
        self.assertEqual(Path(kwargs["stdout"].name), self.root / "logs/nnw.log")

    def test_spawn_failure_only_logs(self):
        with (patch.object(reader.subprocess, "Popen", side_effect=OSError("offline")),
              redirect_stderr(StringIO()) as error):
            reader.schedule_refresh({}, self.state, self.root / "nnw.log")
        self.assertIn("offline", error.getvalue())

    def test_delivery_before_refresh_and_failure_is_logged(self):
        calls = []
        with (patch.dict(reader.os.environ, NNW_REFRESH_DELAY=""),
              patch.object(reader, "wait_for_pushes", side_effect=lambda *a: calls.append(a)),
              patch.object(reader, "refresh_nnw", side_effect=lambda: calls.append("refresh")),
              redirect_stdout(StringIO()), redirect_stderr(StringIO()) as error):
            args = ["--published", '{"feed":"new"}', str(self.state)]
            self.assertEqual(reader.main(args), 0)
            self.assertEqual(calls, [({"feed": "new"}, self.state), "refresh"])
            with patch.object(reader, "refresh_nnw", side_effect=RuntimeError("offline")):
                self.assertEqual(reader.main(args), 1)
                self.assertIn("offline", error.getvalue())

    def test_nnw_icon_uses_dedicated_sender_and_preserves_click(self):
        exe = self.root / "Local RSS.app/Contents/MacOS/terminal-notifier"
        exe.parent.mkdir(parents=True)
        exe.touch()
        with (patch.object(notify, "_NNW_NOTIFIER", exe),
              patch.object(notify, "_run", return_value=(True, "")) as run):
            self.assertTrue(notify.send("local_rss", "news", open_app="NetNewsWire"))
            args = run.call_args.args[0]
            self.assertEqual(args[0], str(exe))
            self.assertNotIn("-contentImage", args)
            self.assertNotIn("-sender", args)
            self.assertEqual(args[-2:], ["-execute", "/usr/bin/open -a NetNewsWire"])
            self.assertNotEqual(notify._terminal_notifier("Other"), str(exe))


class LateDeliveryTests(unittest.TestCase):
    def test_first_refresh_then_one_late_refresh_for_multiple_topics(self):
        calls = []
        pending = {"a": "1", "b": "2"}
        def wait(expected, state):
            calls.append("initial")
            return pending
        def live(_):
            calls.append("check")
            if calls.count("check") == 1:
                return {"a": "1", "b": "old"}
            return pending
        with (patch.dict(reader.os.environ, NNW_REFRESH_DELAY=""),
              patch.object(reader, "wait_for_pushes", side_effect=wait),
              patch.object(reader, "live_digests", side_effect=live),
              patch.object(reader.time, "sleep"),
              patch.object(reader, "refresh_nnw", side_effect=lambda: calls.append("refresh")),
              redirect_stdout(StringIO())):
            self.assertEqual(reader.main(["--published", json.dumps(pending), "state"]), 0)
        self.assertEqual(calls, ["initial", "refresh", "check", "check", "refresh"])

    def test_no_late_refresh_without_confirmations(self):
        for live in ({}, {"a": "still old"}, {"other": "1"}):
            with self.subTest(live=live), patch.object(reader, "live_digests", return_value=live):
                self.assertFalse(reader._late_delivery({"a": "1"}, Path("unused"), timeout=0))

    def test_partial_completion_refreshes_once_at_timeout(self):
        with patch.object(reader, "live_digests", return_value={"a": "1", "b": "still old"}):
            self.assertTrue(reader._late_delivery({"a": "1", "b": "2"}, Path("unused"), timeout=0))

    def test_fixed_delay_override_and_invalid_inputs(self):
        with (patch.dict(reader.os.environ, NNW_REFRESH_DELAY="1.25"),
              patch.object(reader, "wait_for_pushes") as wait,
              patch.object(reader, "refresh_nnw") as refresh,
              patch.object(reader.time, "sleep") as sleep,
              redirect_stderr(StringIO()), redirect_stdout(StringIO())):
            for bad in ("[]", "null", '{"t":null}', '{"t": []}'):
                self.assertEqual(reader.main(["--published", bad, "state"]), 1)
            self.assertEqual(reader.main(["--published", "{}", "state"]), 0)
            for bad in ("-1", "NaN", "Infinity"):
                reader.os.environ["NNW_REFRESH_DELAY"] = bad
                self.assertEqual(reader.main(["--published", "{}", "state"]), 1)
            sleep.assert_called_once_with(1.25)
            wait.assert_not_called()
            refresh.assert_called_once()
