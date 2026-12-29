"""B 站视频卡片在 RSS 正文里的布局和重复刷新。"""

import unittest
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from localrss.models import Item
from localrss.bili_video import verified_metadata
from localrss.providers import bilibili


class Frames(HTMLParser):
    def __init__(self, content):
        super().__init__()
        self.frames = []
        self.feed(content)

    def handle_starttag(self, tag, attrs):
        if tag == "iframe":
            self.frames.append(dict(attrs))


class BilibiliPlayerTests(unittest.TestCase):
    def test_hosted_cards_survive_refresh_and_restore_covers(self):
        bv = "BV1234567890"
        title = '新视频 "A & B"'
        cover = "https://i0.hdslb.com/c.jpg?a=1&b=2"
        card = bilibili._content_html({"archive": {"title": title, "bvid": bv, "cover": cover}})
        item = Item("reposts", content=card * 2)
        bilibili._apply_player(item, "html5player")
        with tempfile.TemporaryDirectory() as tmp:
            key_path = Path(tmp) / "test.key"
            key_path.write_bytes(b"x" * 32)
            origin = "https://player.example.ts.net:9443"
            provider = bilibili.BilibiliProvider({
                "fulltext": False, "embed_player": "self_hosted", "player_origin": origin + "/",
                "player_key_file": str(key_path),
            })
            provider.postprocess([item], None)
            hosted = item.content
            self.assertNotIn("独立播放", hosted)
            self.assertNotIn("在 B 站观看", hosted)
            self.assertNotIn("/watch/", hosted)
            self.assertEqual(hosted.count(f'href="{bilibili.VIDEO_URL}{bv}"'), 2)
            self.assertNotIn("blackboard/", hosted)
            self.assertNotIn("<img", hosted)
            frames = Frames(hosted).frames
            self.assertEqual(len(frames), 2)
            for frame in frames:
                self.assertTrue(frame["src"].startswith(origin + "/embed/" + bv + "?v="))
                token, = parse_qs(urlsplit(frame["src"]).query)["v"]
                self.assertEqual(verified_metadata(key_path.read_bytes(), bv, token), (title, cover))
            # 新旧卡片混排的合集，升级时只删除旧版生成的链接行。
            watch = frames[0]["src"].replace("/embed/", "/watch/")
            legacy = (f'<p><a href="{watch}">独立播放</a> · '
                      f'<a href="{bilibili.VIDEO_URL}{bv}">在 B 站观看</a></p>')
            item.content = hosted.replace("</iframe>", "</iframe>" + legacy, 1)
            provider.postprocess([item], None)
            self.assertEqual(item.content, hosted)
            provider.postprocess([item], None)
            self.assertEqual(item.content, hosted)
            provider.options["embed_player"] = False
            provider.postprocess([item], None)
            self.assertEqual(item.content, card * 2)

    def test_switch_player_and_disable_on_cached_card(self):
        title = 'A & B "测试" <视频>'
        card = bilibili._content_html({"archive": {
            "bvid": "BV1abc", "title": title, "desc": "第一行\n第二行",
            "cover": "//i0.hdslb.com/cover.jpg?a=1&b=2",
        }})
        old = '<iframe src="https://www.bilibili.com/blackboard/html5player.html?bvid=BV1abc"></iframe>'
        item = Item("cached", content=card + old)
        provider = bilibili.BilibiliProvider({"fulltext": False})
        for style, template in bilibili.PLAYER_STYLES.items():
            with self.subTest(style=style):
                provider.options["embed_player"] = style
                provider.postprocess([item], None)
                self.assertIn('第一行<br>第二行</p><p><a href="https://www.bilibili.com/video/BV1abc">'
                              '<img src="https://i0.hdslb.com/cover.jpg?a=1&amp;b=2"', item.content)
                self.assertIn("</a></p><iframe", item.content)
                frame, = Frames(item.content).frames
                self.assertEqual(frame["src"], template.format(bvid="BV1abc"))
                params = parse_qs(urlsplit(frame["src"]).query)
                if style in ("mobile", "html5player"):
                    self.assertNotIn("autoplay", params)
                else:
                    self.assertEqual(params["autoplay"], ["0"])
                self.assertEqual(frame["title"], title)
                self.assertEqual(frame["loading"], "lazy")
                self.assertIn("width:100%", frame["style"])
                self.assertIn("aspect-ratio:16/9", frame["style"])
                self.assertIn("allowfullscreen", frame)
                self.assertIn("fullscreen", frame["allow"])
                self.assertIn("picture-in-picture", frame["allow"])
                self.assertIn("autoplay 'none'", frame["allow"])
                before = item.content
                provider.postprocess([item], None)
                self.assertEqual(item.content, before)

        provider.options["embed_player"] = False
        provider.postprocess([item], None)
        self.assertEqual(item.content, card)

    def test_same_video_in_multiple_reposts_stays_with_each_card(self):
        video = {"archive": {"bvid": "BV1abc", "title": "视频"}}
        repost = bilibili._content_html({"orig": video})
        item = Item("digest", content=repost + repost)
        bilibili._apply_player(item, "html5player")
        self.assertEqual(item.content.count("</iframe></blockquote>"), 2)
        self.assertEqual(len(Frames(item.content).frames), 2)

    def test_missing_cover_and_description_dont_consume_next_card(self):
        first = bilibili._content_html({"season": "合集", "archive": {
            "bvid": "BV1abc", "title": "第一条",
        }})
        second = bilibili._content_html({"archive": {
            "bvid": "BV2abc", "title": "第二条", "desc": "简介",
        }})
        item = Item("digest", content=first + second)
        bilibili._apply_player(item, "html5player")
        self.assertTrue(item.content.startswith(first + "<iframe"))
        self.assertIn("</iframe>" + second + "<iframe", item.content)
        self.assertEqual([f["title"] for f in Frames(item.content).frames], ["第一条", "第二条"])
