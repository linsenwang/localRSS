"""走真实脚本入口，从 README 试用配置到本机阅读器。禁止对外联网。"""

import http.client
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import cli
from localrss.providers.ithome import _Http

ROOT = Path(__file__).resolve().parents[1]


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.output = self.work / ".example-rss/output"
        self.state = self.work / "cache/hub.json"
        # 路径中有空格的虚拟环境解释器。不会触及当前目录的配置、服务或端口。
        wrapper = self.work / "test python"
        wrapper.write_text('#!/bin/sh\ntouch "$HOME/interpreter-used"\nexec "$TEST_PYTHON" "$@"\n')
        wrapper.chmod(0o700)
        self.env = dict(HOME=str(self.work), PYTHON=str(wrapper), TEST_PYTHON=sys.executable,
                        PATH=os.defpath, HOST="127.0.0.1", PORT="0", RSS_OUTPUT_DIR=str(self.output),
                        HUB_HOST="127.0.0.1", HUB_PORT="0", HUB_STATE=str(self.state),
                        NO_PROXY="*", no_proxy="*")

    def launch_once(self, name, *args, **env):
        return subprocess.run(["/bin/bash", str(ROOT / name), *args], cwd=self.work,
                              env={**self.env, **env}, text=True, capture_output=True, timeout=5)

    @contextmanager
    def server(self, name, *args, **env):
        flag = self.work / "interpreter-used"
        flag.unlink(missing_ok=True)
        with subprocess.Popen(["/bin/bash", str(ROOT / name), *args], cwd=self.work,
                              env={**self.env, **env}, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT) as child:
            try:
                ready, _, _ = select.select([child.stdout], [], [], 5)
                self.assertTrue(ready, "未读到监听地址")
                line = child.stdout.readline()
                match = re.search(r"http://127\.0\.0\.1:(\d+)/", line)
                self.assertIsNotNone(match, line)
                port = int(match[1])
                self.assertGreater(port, 0)
                self.assertTrue(flag.is_file())
                yield port
            finally:
                if child.poll() is None:
                    child.terminate()
                try:
                    child.wait(3)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(3)

    def get(self, port, path="/"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            return response.read()
        finally:
            conn.close()

    def test_example_config_offline_then_read_from_shell_service(self):
        config = shutil.copy(ROOT / "config.example.yaml", self.work)
        args = ["-c", str(config)]
        row = ('<li data-ot="2026-04-23T00:00:00+08:00">'
               '<a href="/0/901/001.htm" class="title">本机测试 &amp; 试读</a></li>')
        with (patch.dict(os.environ, LOCAL_RSS_SCHEDULED="0", LOCAL_RSS_CHANGE_FILE=""),
              patch.object(_Http, "get", return_value=row) as first,
              patch.object(_Http, "post_empty") as later,
              patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network")) as net,
              patch.object(cli, "check_bridge") as bridge, patch.object(cli.notify, "send") as send,
              patch.object(cli.reader, "schedule_refresh") as refresh, redirect_stdout(StringIO()),
              redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main([*args, "--check"]), 0)
            self.assertFalse(self.output.parent.exists())
            self.assertEqual(cli.main([*args, "news"]), 0, err.getvalue())
            first.assert_called_once()
            for unused in (later, net, bridge, send, refresh):
                unused.assert_not_called()
        self.assertFalse((self.work / "output").exists())
        with self.server("serve.sh") as port:
            self.assertIn(b"news.xml", self.get(port))
            xml = self.get(port, "/news.xml")
            self.assertEqual(xml, (self.output / "news.xml").read_bytes())
            self.assertEqual(ET.fromstring(xml).findtext("channel/item/title"), "本机测试 & 试读")

    def test_benchmark_is_standalone_and_uses_disposable_data(self):
        args = [sys.executable, "-B", "-S", str(ROOT / "tools/benchmark_rss.py"), "--json", "--rounds"]
        env = {**self.env, "TMPDIR": str(self.work)}
        trial = subprocess.run([*args, "1"], cwd=self.work, env=env, text=True,
                               timeout=15, capture_output=True)
        self.assertEqual(trial.returncode, 0, trial.stderr)
        report = json.loads(trial.stdout)
        self.assertEqual((report["rounds"], report["items"]), (1, 200))
        self.assertGreater(report["xml_bytes"], 1 << 20)
        self.assertEqual(len(report["results"]), 5)
        for row in report["results"]:
            self.assertGreaterEqual(row["median_ms"], 0)
            self.assertGreater(row["peak_mib"], 0)
        bad = subprocess.run([*args, "0"], cwd=self.work, env=env, timeout=5, capture_output=True)
        self.assertEqual(bad.returncode, 2)
        self.assertFalse(list(self.work.glob("rss-bench-*")))
        self.assertFalse(self.output.exists())

    def test_hub_reports_assigned_port_without_creating_state(self):
        with self.server("hub.sh", "-p", "0", HUB_PORT="bad") as port:
            self.assertIn("订阅 0 个", self.get(port).decode())
        self.assertFalse(self.state.exists())

    def test_command_line_can_override_environment(self):
        self.output.mkdir(parents=True)
        (self.output / "trial.xml").write_text("<rss/>")
        with self.server("serve.sh", "-p", "0", "-d", str(self.output),
                         PORT="bad", RSS_OUTPUT_DIR=str(self.work / "unused")) as port:
            self.assertEqual(self.get(port, "/trial.xml"), b"<rss/>")
        self.assertFalse((self.work / "unused").exists())

    def test_invalid_port_and_help_never_start_servers(self):
        for name, variable in (("serve.sh", "PORT"), ("hub.sh", "HUB_PORT")):
            for value in ("oops", "65536", "-1"):
                with self.subTest(name=name, port=value):
                    result = self.launch_once(name, **{variable: value})
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("--port", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            result = self.launch_once(name, "--help", **{variable: "oops"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--port", result.stdout)
        self.assertFalse(self.output.exists())

    def test_busy_port_and_wrong_output_type_give_clean_errors(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen()
            for name in ("serve.sh", "hub.sh"):
                result = self.launch_once(name, "-p", str(busy.getsockname()[1]))
                self.assertEqual(result.returncode, 1)
                self.assertIn("启动失败", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        file = self.work / "file"
        file.write_text("unchanged")
        result = self.launch_once("serve.sh", "-d", str(file))
        self.assertEqual(result.returncode, 1)
        self.assertIn("启动失败", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(file.read_text(), "unchanged")
