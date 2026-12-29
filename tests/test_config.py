"""配置错误应在触碰状态、浏览器和网络前被发现。"""

import signal
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss import cli
from localrss.config import load_config


class ConfigTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.config = self.root / "config.yaml"

    def read(self, text):
        self.config.write_text(text, encoding="utf-8")
        return load_config(self.config)

    def test_valid_config_keeps_inheritance_and_handles_quoted_switches(self):
        cfg = self.read("""
defaults: &defaults
  enabled: true
  type: ithome
output:
  archive: "false"
  history: "100"
  notify: 'off'
  refresh_nnw: "0"
bridge: {close_session: "true", browser: false}
exclude_keywords: [广告, '  ', 'APP']
feeds:
  - <<: *defaults
    id: 产品
    file: 资讯/产品 1.xml
    history: 5
  - <<: *defaults
    id: morning
    enabled: "false"
    archive: 'false'
""")
        self.assertTrue(cfg.close_session)
        self.assertEqual(cfg.browser, "")
        self.assertFalse(cfg.refresh_nnw or cfg.notify or cfg.archive)
        self.assertEqual(cfg.history, 100)
        self.assertEqual(cfg.exclude_keywords, ["广告", "APP"])
        self.assertEqual([f.id for f in cfg.enabled_feeds()], ["产品"])
        self.assertFalse(cfg.feeds[1].archive)
        self.assertEqual(cfg.output_dir, self.root / "output")
        self.assertEqual(cfg.feeds[0].filename, "资讯/产品 1.xml")
        self.assertEqual(cfg.feeds[0].history, 5)

    def test_bad_shape_does_not_enable_accidental_defaults(self):
        cases = [
            ("[]", "根"), ("feeds: {x: foo}", "feeds"),
            ("bridge: 123", "bridge"), ("output: []", "output"),
            ("output: {archive_rotate_mb: -1}", "archive_rotate_mb"),
            ("output: {dir: []}", "output.dir"),
            ("output: {history: 0}", "history"),
            ("output: {notify: maybe}", "notify"),
            ("concurrency: 1.5", "concurrency"),
            ("concurrency: true", "concurrency"),
            ("exclude_keywords: '广告'", "exclude_keywords"),
            ("feeds: [{id: foo, type: ithome, options: abc}]", "options"),
            ("feeds: [{id: foo, type: ithome, history: -99}]", "history"),
            ("feeds: [{id: foo, type: ithome, enabled: 'ture'}]", "enabled"),
            ("feeds: [{id: foo, type: ithome, exclude_keywords: a}]", "exclude_keywords"),
            ("feeds: [{id: foo, type: ithome, file: 2}]", "file"),
        ]
        for text, key in cases:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, key):
                self.read(text)

    def test_quoted_provider_switches_do_not_enable_history_or_fulltext(self):
        cfg = self.read("""
feeds:
  - id: video
    type: bilibili
    options: {backup_history: "false", fulltext: "off", show_avatar: "no"}
  - id: activity
    type: zhihu
    options: {prefetch: "0", batch_answers: "false", dedupe_by_content: "on"}
  - id: custom
    type: external
    options: {prefetch: "unchanged"}
""")
        self.assertEqual(cfg.feeds[0].options, dict(backup_history=False, fulltext=False, show_avatar=False))
        self.assertEqual(cfg.feeds[1].options, dict(prefetch=False, batch_answers=False, dedupe_by_content=True))
        self.assertEqual(cfg.feeds[2].options["prefetch"], "unchanged")
        with self.assertRaisesRegex(ValueError, "backup_history"):
            self.read("feeds: [{id: v, type: bilibili, options: {backup_history: flase}}]")

    def test_duplicate_keys_and_paths(self):
        cases = [
            "feeds: []\nfeeds: []", "output: {dir: a, dir: b}",
            "feeds: [{id: demo, type: ithome}, {id: demo, type: zhihu}]",
            "feeds: [{id: product, type: ithome}, {id: PRODUCT, type: zhihu}]",
            "feeds: [{id: a, type: ithome}, {id: b, type: ithome, file: A.xml}]",
            "feeds: [{id: x, type: ithome}, {id: x, type: ithome, enabled: false}]",
            "feeds: [{id: hub, type: ithome}]",
        ]
        for text in cases:
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "重复|冲突|保留"):
                self.read(text)

    def test_output_and_state_stay_in_their_directory(self):
        for key, value in (("id", "../x"), ("id", "a/b"), ("id", "/x"), ("id", "  "),
                           ("file", "../elsewhere.xml"), ("file", "/demo.xml"),
                           ("file", "news/../a.xml"), ("file", "a\\b.xml"),
                           ("file", "dir/"), ("file", "a//b.xml")):
            spec = "type: ithome, " + ("id: demo, " if key == "file" else "")
            with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                self.read("feeds: [{" + spec + f"{key}: '{value}'" + "}]")

    def test_cli_invalid_yaml_does_not_echo_data_or_touch_bridge(self):
        self.config.write_text("feeds: [unterminated-private-value", encoding="utf-8")
        with (patch.object(cli, "_setup_signals"), patch.object(cli, "check_bridge") as check,
              redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main(["-c", str(self.config)]), 2)
        check.assert_not_called()
        self.assertIn("配置错误", err.getvalue())
        self.assertNotIn("private-value", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())

    def test_query_modifiers_cannot_trigger_a_refresh(self):
        for args in (["--json"], ["--limit", "0"], ["--grep", ""], ["--list", "--force"],
                     ["--status", "--grep", "match"], ["--archive-stats", "--limit=1"],
                     ["--check", "--ping"], ["--archive-dump", "a", "--limit", "-1"],
                     ["--clean", "--keep-tabs"], ["--clean", "one"]):
            with (self.subTest(args=args), patch.object(cli, "load_config") as config,
                  patch.object(cli, "check_bridge") as bridge, redirect_stderr(StringIO()) as err):
                self.assertEqual(cli.main(args), 2, err.getvalue())
                self.assertIn("参数错误", err.getvalue())
                config.assert_not_called()
                bridge.assert_not_called()

    def test_clean_invalid_site_fails_before_opening_bridge(self):
        self.config.write_text("concurrency: 2\nfeeds: [{id: a, type: zhihu, site_url: 'http://['}]")
        with (patch.object(cli, "_setup_signals"), patch.object(cli, "check_bridge") as bridge,
              redirect_stderr(StringIO()) as err):
            self.assertEqual(cli.main(["-c", str(self.config), "--clean"]), 2)
            self.assertIn("配置错误", err.getvalue())
            bridge.assert_not_called()

    def test_takeover_validation_checks_selected_sources_without_running_them(self):
        self.config.write_text(
            "feeds: [{id: local, type: ithome}, {id: invalid, type: zhihu}, "
            "{id: off-source, type: bilibili, enabled: false}]"
        )
        with (patch.object(cli, "check_bridge") as bridge, patch.object(cli, "_run_feed") as run,
              redirect_stdout(StringIO()) as output, redirect_stderr(StringIO())):
            for flags, code in [
                (["local"], 0), (["--force", "local", "--keep-tabs"], 0),
                (["missing"], 2), (["off-source"], 2), (["invalid"], 2),
                (["--ping"], 2), (["--json"], 2), (["--clean"], 2),
            ]:
                with self.subTest(flags=flags):
                    args = ["--config", str(self.config), *flags]
                    self.assertEqual(cli.check_refresh_request(args), code)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(list(self.root.iterdir()), [self.config])
            bridge.assert_not_called()
            run.assert_not_called()

    def test_imported_cli_restores_signal_handlers_after_errors(self):
        self.config.write_text("feeds: [{id: a, type: bilibili}]")
        previous = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
        try:
            with (patch.object(cli, "check_bridge", side_effect=cli.BridgeError("offline")),
                  redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                for args in ([], ["--clean"]):
                    self.assertEqual(cli.main(["-c", str(self.config), *args]), 3)
                    self.assertEqual({s: signal.getsignal(s) for s in previous}, previous)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)

    def test_offline_check_validates_provider_options_without_creating_files(self):
        args = ["-c", str(self.config), "--check"]
        for spec, expected in (
            ("type: ithome", 0), ("type: zhihu", 2), ("type: unknown", 2),
            ("type: zhihu, options: {mode: notifications, entry_name: invalid}", 2),
            ("type: bilibili, options: {mode: space}", 2),
            ("type: bilibili, options: {mode: spac}", 2),
            ("type: bilibili, options: {mode: space, uid: '../a'}", 2),
            ("type: bilibili, options: {mode: space, uid: 12345}", 0),
            ("type: bilibili, options: {embed_player: self_hosted}", 2),
            ("type: bilibili, options: {embed_player: self_hosted, player_origin: 'https://demo.ts.net:65536'}", 2),
            ("type: bilibili, options: {embed_player: self_hosted, player_origin: 'https://demo.ts.net:9443'}", 0),
        ):
            self.config.write_text("feeds: [{id: a, " + spec + "}]", encoding="utf-8")
            with (self.subTest(spec=spec), patch.object(cli, "_setup_signals"),
                  patch.object(cli, "check_bridge") as bridge,
                  patch.object(cli, "_run_feed") as run,
                  redirect_stdout(StringIO()), redirect_stderr(StringIO())):
                self.assertEqual(cli.main(args), expected)
                bridge.assert_not_called()
                run.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [self.config])

    def test_detect_prefix_collision_and_unsafe_urls(self):
        for text in (
            "feeds: [{id: a, type: ithome}, {id: b, type: ithome, file: A.xml/b.xml}]",
            "feeds: [{id: b, type: ithome, file: A.xml/b.xml}, {id: a, type: ithome}]",
            "feeds: [{id: a, type: ithome, site_url: 'https://['}]",
            *("output: {base_url: '" + url + "'}\nfeeds: [{id: a, type: ithome}]" for url in
               ["https://feed.test?", "https://feed.test#", "https://example@feed.test/"]),
        ):
            self.config.write_text(text, encoding="utf-8")
            with (self.subTest(text=text), patch.object(cli, "check_bridge") as check,
                  redirect_stderr(StringIO()), redirect_stdout(StringIO())):
                self.assertEqual(cli.main(["-c", str(self.config), "--check"]), 2)
                check.assert_not_called()

    def test_disabled_dedupe_does_not_create_cycle(self):
        for days in ("'0'", "-1", "0.0"):
            self.config.write_text(
                f"feeds: [{{id: a, type: ithome, options: {{dedupe_days: {days}, dedupe_feed: a}}}}]"
            )
            with self.subTest(days=days), redirect_stderr(StringIO()), redirect_stdout(StringIO()):
                self.assertEqual(cli.main(["-c", str(self.config), "--check"]), 0)

    def test_outputs_cannot_overwrite_state_archives_or_config(self):
        for filename in ("x.json", "hub.json", "config.yaml", "x.jsonl", "x.dropped.log",
                         "other.json", ".pending/x.websub", ".locks/x.json", ".x.archive.lock",
                         ".x.tail.json", "x.jsonl.rotating", ".pending", ".locks"):
            with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "冲突"):
                self.read("output: {dir: ., state_dir: ., archive_dir: ., log_dir: .}\n"
                          "feeds:\n"
                          f"  - {{id: x, type: ithome, file: '{filename}'}}\n"
                          "  - {id: other, type: ithome}\n")

    def test_custom_refresh_lock_cannot_be_replaced_by_rss(self):
        with patch.dict("os.environ", LOCAL_RSS_LOCK_DIR=str(self.root / "output/locks")):
            for filename in ("refresh.lock", "refresh.lock.gate", "REFRESH.LOCK"):
                with self.subTest(filename=filename), self.assertRaisesRegex(ValueError, "冲突"):
                    self.read(f"feeds: [{{id: a, type: ithome, file: locks/{filename}}}]")

    def test_child_symlink_cannot_write_outside_output(self):
        (self.root / "output").mkdir()
        (self.root / "output/subdir").symlink_to(self.root)
        with self.assertRaisesRegex(ValueError, "目录"):
            self.read("feeds: [{id: x, type: ithome, file: subdir/unwanted.xml}]")
