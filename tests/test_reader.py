import fcntl
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import reader


class ReaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.request = self.root / "nnw.request"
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

    def test_listener_busy_keeps_request_without_restarting(self):
        with (self.request.with_suffix(".listener").open("w") as lock,
              patch.object(reader.subprocess, "run") as wake,
              patch.object(reader.time, "sleep"), redirect_stdout(StringIO())):
            fcntl.flock(lock, fcntl.LOCK_EX)
            reader.request_refresh(self.request)
            wake.assert_not_called()
            self.assertAlmostEqual(float(self.request.read_text()), time.time(), delta=1)
        self.assertFalse(reader.listener_running(self.request))

    def test_atomic_delivery_no_wakeup_and_no_temporary_file(self):
        def consume(_):
            self.assertGreater(float(self.request.read_text()), 0)
            self.request.unlink()

        with (patch.object(reader.subprocess, "run") as wake,
              patch.object(reader.time, "sleep", side_effect=consume), redirect_stdout(StringIO())):
            reader.request_refresh(self.request)
            wake.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_missing_listener_wakes_once_and_preserves_request(self):
        with (patch.object(reader.subprocess, "run", side_effect=OSError) as wake,
              patch.object(reader.time, "sleep"), redirect_stdout(StringIO())):
            reader.request_refresh(self.request)
            wake.assert_called_once()
            self.assertTrue(self.request.exists())
