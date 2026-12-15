"""用真实的合并、过滤、落盘及 RSS 生成流程回放多轮编辑，网络只用桩。"""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime
from io import StringIO
from pathlib import Path
from unittest.mock import Mock

from localrss import cli
from localrss.config import load_config
from localrss.models import Item
from localrss.store import Store

LINK = "https://www.zhihu.com/question/123/answer/456"


def answer(version, verb="answer", preview="preview", **extra):
    return Item(
        f"{verb}-{version}", title="A", link=LINK,
        content=f'<p>{verb}</p><p>{preview}</p><p><a href="{LINK}">{LINK}</a></p>',
        published=datetime.fromtimestamp(1000 if verb == "answer" else 2000),
        extra={"type": "answer", "verb": verb, "updated": version, **extra},
    )


class EditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        config = root / "config.yaml"
        config.write_text("feeds:\n  - id: person\n    type: zhihu\n    options: {token: test}\n")
        self.cfg = load_config(config)
        self.feed = self.cfg.feeds[0]
        self.state = Store(root / "state/person.json")

    def refresh(self, *incoming, body="<p>original</p>"):
        provider = cli._make_provider(self.feed, self.cfg)
        provider.setup = Mock()
        provider.fetch = Mock(return_value=list(incoming))
        provider._fulltext_with_retry = Mock(return_value=body)
        if isinstance(body, Exception):
            provider._fulltext_with_retry.side_effect = body
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            result = cli._run_feed(self.feed, self.cfg, None, provider=provider)
        self.calls = provider._fulltext_with_retry.call_count
        self.xml = ET.parse(result["path"]).findall("channel/item")
        return result

    def identity(self):
        self.assertEqual(len(self.xml), 1)
        return (self.xml[0].findtext("guid"), self.xml[0].findtext("pubDate"))

    def test_same_guid_and_date_for_minor_major_and_repeated_edits(self):
        self.assertEqual(self.refresh(answer(1100), answer(1100, "collect"))["new_visible"], 1)
        self.assertEqual(self.calls, 1)
        original = self.identity()
        self.assertEqual(original[0], "answer-1100")
        for version, body in [(1200, "<p>original!</p>"),
                              (1300, '<p><img src="a">' + "完全改写" * 200 + "</p>")]:
            result = self.refresh(answer(version, "collect"), answer(version), body=body)
            self.assertTrue(result["changed"])
            self.assertEqual(self.calls, 1)
            self.assertEqual(result["new_visible"], 0)
            self.assertEqual(self.identity(), original)
            self.assertIn(body, self.xml[0].findtext("description"))
            repeat = self.refresh(answer(version, "collect"), answer(version))
            self.assertFalse(repeat["changed"])
            self.assertEqual(self.calls, 0)
            self.assertEqual(self.identity(), original)

    def test_other_action_and_delayed_fulltext_do_not_realert(self):
        self.refresh(answer(1100))
        original = self.identity()
        failed = self.refresh(answer(3000, "collect"), body=RuntimeError("offline"))
        self.assertEqual(failed["held"], 1)
        self.assertFalse(failed["changed"])
        self.assertEqual(self.identity(), original)
        result = self.refresh(body="<p>new</p>")
        self.assertEqual((result["released"], result["new_visible"]), (0, 0))
        self.assertEqual(self.identity(), original)
        self.assertIn("<p>new</p>", self.xml[0].findtext("description"))

    def test_first_fulltext_still_notifies_once(self):
        self.assertEqual(self.refresh(answer(1100), body=RuntimeError())["held"], 1)
        self.assertEqual(self.xml, [])
        self.assertEqual(self.refresh()["new_visible"], 1)
        self.assertEqual(self.refresh()["new_visible"], 0)

    def test_migrate_annotated_and_suppressed_versions(self):
        old = answer(1100, edit_clean="<p>complete</p>", fulltext=True, content_locked=True)
        old.content = "<p>…〔＋change〕</p>"
        self.state.save([old])
        self.refresh()
        self.assertEqual(self.xml[0].findtext("description"), "<p>complete</p>")
        original = self.identity()
        revised = answer(1300, edit_suppressed=True, fulltext=True, content_locked=True)
        revised.content = "<p>complete!</p>"
        self.state.merge([revised])
        self.assertEqual(self.refresh()["new_visible"], 0)
        self.assertEqual(self.identity(), original)
        self.assertEqual(self.xml[0].findtext("description"), revised.content)

    def test_out_of_window_answer_with_changed_preview_is_not_new(self):
        self.refresh(answer(1100))
        self.state.save([])
        result = self.refresh(answer(4000, "collect", preview="different"))
        self.assertEqual(result["new_visible"], 0)
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.xml, [])
