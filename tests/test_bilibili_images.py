"""B 站多图动态的 RSS 排版。"""

import re
import unittest

from localrss.providers import bilibili


class BilibiliImageTests(unittest.TestCase):
    def setUp(self):
        self.provider = bilibili.BilibiliProvider({"fulltext": False, "filter_image_only": False})
        self.pics = [f"https://i0.hdslb.com/bfs/new_dyn/{i}.jpg" for i in range(11)]

    def test_grid_preserves_order_and_originals(self):
        for count, columns in ((2, 2), (3, 3), (4, 2), (5, 3), (9, 3), (11, 3)):
            with self.subTest(count=count):
                pics = self.pics[:count]
                item = self.provider._to_item({"id": "1", "opus": {"pics": pics}})
                original = item.content
                rendered, = self.provider.postprocess([item], None)
                self.assertIn(f"grid-template-columns:repeat({columns},", rendered.content)
                self.assertEqual(re.findall(r'href="([^"]+)"', rendered.content), pics)
                self.assertEqual(rendered.content.count("@320w_320h_1c.webp"), count)
                self.assertEqual(rendered.content.count('loading="lazy"'), count)
                self.assertEqual(item.content, original)
                self.assertEqual(self.provider.postprocess([item], None), [rendered])

    def test_single_image_and_avatar_stay_separate(self):
        item = self.provider._to_item({
            "id": "1", "face": "https://i0.hdslb.com/bfs/face/avatar.jpg", "draw": self.pics[:1],
        })
        rendered, = self.provider.postprocess([item], None)
        self.assertNotIn("display:grid", rendered.content)
        self.assertIn(f'<p><img src="{self.pics[0]}"></p>', rendered.content)
        self.assertIn('width="32"', rendered.content)

    def test_keep_query_strings_and_existing_transforms(self):
        urls = [self.pics[0] + "?a=1&b=2", self.pics[1] + "@500w.webp"]
        item = self.provider._to_item({"id": "1", "draw": urls})
        rendered, = self.provider.postprocess([item], None)
        for url in urls:
            escaped = url.replace("&", "&amp;")
            self.assertIn(f'href="{escaped}"', rendered.content)
            self.assertIn(f'src="{escaped}"', rendered.content)

    def test_cached_digest_keeps_grids_with_each_post_and_repost(self):
        self.provider.options["image_digest_size"] = 2
        items = [
            self.provider._to_item({
                "id": "1", "ts": 10, "type": bilibili.DRAW_DYNAMIC_TYPE, "draw": self.pics[:2],
            }),
            self.provider._to_item({
                "id": "2", "ts": 20, "type": bilibili.FORWARD_DYNAMIC_TYPE,
                "orig": {"name": "原作者", "opus": {"summary": "正文", "pics": self.pics[2:]}},
            }),
        ]
        digest, = self.provider.postprocess(items, None)
        self.assertEqual(digest.content.count("display:grid"), 2)
        self.assertIn("转发自 @原作者</p><p>正文</p><div", digest.content)
        self.assertIn("</div></blockquote><p>", digest.content)
        cached = next(item for item in items if item.id == digest.id)
        self.assertNotIn("display:grid", cached.content)
        self.assertEqual(self.provider.postprocess(items, None), [digest])
