"""取流端最小安装包和参数检查。替换所有系统安装命令，不接触真实个人配置。"""

import importlib.util
import json
import os
import plistlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import bili_player, bili_video

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "https://page.example.ts.net:9443"
HOST = "mac.example.ts.net:8443"


class DeployTests(unittest.TestCase):
    def setUp(self):
        stack = self.stack = ExitStack()
        self.addCleanup(stack.close)
        self.home = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.key = self.home / "test.key"
        self.key.write_bytes(b"f" * 32)
        stack.enter_context(patch.object(Path, "home", return_value=self.home))
        stack.enter_context(patch.dict(os.environ, BILI_MAC_CLIENTS="", BILI_MAC_ORIGIN=""))
        self.args = ["--page-origin", ORIGIN, "--key-file", str(self.key)]
        spec = importlib.util.spec_from_file_location("installer", ROOT / "deploy/install-bili-mac.py")
        self.install = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(self.install)
        self.node = {"DNSName": "mac.example.ts.net.", "TailscaleIPs": ["100.64.0.9", "fd00::99"]}

    def test_minimal_install_can_import_without_repository_or_site_packages(self):
        with (patch.object(subprocess, "check_output", return_value=json.dumps({"Self": self.node})),
              patch.object(subprocess, "run") as execute, redirect_stdout(StringIO()) as result):
            self.install.main(self.args)
        self.assertEqual([c.args[0][:2] for c in execute.call_args_list],
                         [["launchctl", "bootout"], ["launchctl", "bootstrap"]])
        self.assertIn("BILI_MAC_ORIGIN=https://" + HOST, result.getvalue())
        plist, = (self.home / "Library/LaunchAgents").glob("*.plist")
        job = plistlib.loads(plist.read_bytes())
        command = job["ProgramArguments"]
        self.assertEqual(command[-4:], ["--page-origin", ORIGIN, "--mac-clients", "100.64.0.9,fd00::99"])
        base = Path(job["WorkingDirectory"])
        self.assertTrue(base.is_relative_to(self.home))
        self.assertEqual({f.name for f in (base / "localrss").iterdir()}, set(self.install.MODULES))
        self.assertNotIn("config.yaml", self.install.MODULES)
        check = subprocess.run([sys.executable, "-E", "-B", "-S", "-m", "localrss.bili_player", "--help"],
                               cwd=base, timeout=5, capture_output=True, text=True)
        self.assertEqual(check.returncode, 0, check.stderr)
        self.assertIn("--page-origin", check.stdout)
        with patch.object(bili_player, "ThreadingHTTPServer") as server, redirect_stdout(StringIO()):
            bili_player.main(command[command.index("localrss.bili_player") + 1:])
            media = server.call_args.args[1]
            self.assertEqual(media.page_origin, ORIGIN)
            self.assertEqual(media.shared_https_host, HOST)
            self.assertEqual(media.mac_clients, ("100.64.0.9", "fd00::99"))

    def test_bad_configuration_does_not_start_installation(self):
        with (patch.object(subprocess, "check_output") as status, patch.object(subprocess, "run") as run,
              redirect_stderr(StringIO())):
            for origin in ("http://mac.test.ts.net", "https://example.invalid", ORIGIN + "/path",
                           "https://mac.example.ts.net:0", "https://mac.example.ts.net:65536"):
                with self.subTest(origin=origin), self.assertRaises(SystemExit):
                    self.install.main(["--page-origin", origin, "--key-file", str(self.key)])
            status.assert_not_called()
            for node in ({}, dict(self.node, DNSName=""), dict(self.node, TailscaleIPs=[]),
                         dict(self.node, TailscaleIPs=["not-an-address"])):
                status.return_value = json.dumps({"Self": node})
                with self.subTest(node=node), self.assertRaises(SystemExit):
                    self.install.main(self.args)
            run.assert_not_called()
            self.assertFalse((self.home / "Library").exists())

    def test_client_list_rejects_empty_elements_and_invalid_ips(self):
        self.assertEqual(bili_video.player_clients("100.64.0.9, fd00:0::99,100.64.0.9"),
                         ("100.64.0.9", "fd00::99"))
        with (patch.object(bili_player, "ThreadingHTTPServer") as server,
              patch.object(bili_player, "read_player_key") as key, redirect_stderr(StringIO())):
            for clients in (",", "100.64.0.9,", " ", "invalid", "100.64.0.9,not-an-address"):
                with self.subTest(clients=clients), self.assertRaises(SystemExit):
                    bili_player.main([*self.args, "--https-host", HOST, "--mac-clients", clients])
            server.assert_not_called()
            key.assert_not_called()
