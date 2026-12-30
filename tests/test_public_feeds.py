"""直连源的分页、日期、跨源去重和跨轮发布，所有响应来自内存。"""

import json
import ssl
import tempfile
import time
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from localrss import cli
from localrss.archive import Archive
from localrss.bridge import StopRequested
from localrss.config import load_config
from localrss.models import Item
from localrss.providers import ithome, latepost, xiaomi_shop
from localrss.store import Store


class PublicFeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sleep = self.enterContext(patch("localrss.providers.base.time.sleep"))
        self.enterContext(redirect_stderr(StringIO()))
        self.enterContext(redirect_stdout(StringIO()))
        network = self.enterContext(patch(
            "urllib.request.OpenerDirector.open", side_effect=AssertionError("不应访问网络")
        ))
        self.addCleanup(network.assert_not_called)

    def refresh(self, provider, force=False, history=300):
        config = self.root / "config.yaml"
        config.write_text(f"feeds:\n  - {{id: news, type: {provider.type}, history: {history}}}\n")
        cfg = load_config(config)
        return cli._run_feed(cfg.feeds[0], cfg, None, provider=provider, force=force)

    def rss_ids(self):
        return [e.text for e in ET.parse(self.root / "output/news.xml").iter("guid")]


class IthomeTests(PublicFeedTests):
    @staticmethod
    def row(path, ot):
        return (f'<li data-ot="{ot}"><a href="/0/{path}.htm" class="title">文章 {path}</a>'
                '<div class="m">A &lt; B &gt; C</div></li>')

    def test_cursor_and_overlap_survive_transient_page_error(self):
        provider = ithome.IthomeProvider()
        first = self.row("901/001", "2026-04-23T00:00:00.1234567")
        second = self.row("900/999", "1776873600000")
        provider.http = Mock()
        provider.http.get.return_value = first + '<li data-ot="1776873600123"></li>'
        provider.http.post_empty.side_effect = [
            b'{"success":false}',
            json.dumps({"success": True, "content": {"count": 2, "html": first + second}}).encode(),
        ]
        items = provider.fetch(None, set())
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].published.isoformat(), "2026-04-23T00:00:00.123456+08:00")
        self.assertEqual(items[1].published.isoformat(), "2026-04-23T00:00:00+08:00")
        calls = provider.http.post_empty.call_args_list
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c.args[0].endswith("?page=1&ot=1776873600123") for c in calls))

    def test_digest_ids_and_order_are_stable_across_refreshes(self):
        page = "".join(
            self.row(path, f"2026-04-23T0{hour}:00:00+08:00")
            for hour, path in enumerate(["900/123", "900/124", "901/123", "901/124"])
        )

        def refresh(force=False):
            provider = ithome.IthomeProvider({"max_pages": 1, "digest_size": 2})
            provider.http.get = Mock(return_value=page)
            return self.refresh(provider, force)

        self.assertEqual(refresh()["new_visible"], 2)
        guids = self.rss_ids()
        self.assertEqual(len(set(guids)), 2)
        rows = list(ET.parse(self.root / "output/news.xml").iter("item"))
        self.assertIn("901/124.htm", rows[0].findtext("description"))
        self.assertIn("A &lt; B &gt; C", rows[0].findtext("description"))
        self.assertFalse(refresh()["changed"])
        self.assertFalse(refresh(force=True)["changed"])
        self.assertEqual(self.rss_ids(), guids)

    def test_undated_article_times_out_once_and_counts_as_new(self):
        def refresh():
            provider = ithome.IthomeProvider()
            provider.http.get = Mock(return_value=self.row("900/123", ""))
            return self.refresh(provider)

        self.assertEqual(refresh()["total"], 0)
        store = Store(self.root / "state/news.json")
        items = store.load()
        self.assertTrue(items[0].extra["held"])
        items[0].extra["ithome_seen_at"] = time.time() - 25 * 3600
        store.save(items)
        self.assertEqual(refresh()["new_visible"], 1)
        self.assertNotIn("held", store.load()[0].extra)
        self.assertEqual(refresh()["new_visible"], 0)

    def test_undated_article_does_not_block_older_dated_articles(self):
        provider = ithome.IthomeProvider()
        old = datetime.now(ithome.CST) - timedelta(days=2)
        items, _ = provider._parse_html(
            self.row("900/123", "bad") + self.row("900/124", old.isoformat())
        )
        digest, = provider.postprocess(items, None)
        self.assertEqual(len(digest.extra["digest_ids"]), 2)
        self.assertTrue(all("held" not in i.extra for i in items))

    def test_small_window_keeps_pending_batch_and_archives_it_only_once(self):
        def refresh(page):
            provider = ithome.IthomeProvider({
                "max_pages": 1, "digest_size": 4, "digest_max_age_hours": 0,
            })
            provider.http.get = Mock(return_value=page)
            return self.refresh(provider, history=2)

        for n in range(8):
            page = self.row(f"901/{n:03d}", f"2026-04-23T0{n}:00:00+08:00")
            self.assertEqual(refresh(page)["new_visible"], int(n % 4 == 3))
            self.assertFalse(refresh(page)["changed"])
        archived, = Archive(self.root / "archive", "news").iter_items()
        self.assertEqual(len(archived.extra["digest_ids"]), 4)
        self.assertNotIn(archived.id, self.rss_ids())

    def test_legacy_times_are_normalized_before_trimming(self):
        provider = ithome.IthomeProvider({"digest_size": 0})
        old = Item("old", published=datetime(2020, 4, 23, 10))
        new = Item("new", published=datetime(2020, 4, 23, 11, tzinfo=ithome.CST))
        self.assertEqual(provider.trim_history([old, new], 1), [new])
        undated = Item("unknown", extra={"ithome_id": "123"})
        self.assertEqual(provider.trim_history([new, undated], 1), [undated])
        self.assertIsNone(undated.published)

    def test_custom_feed_filename_and_independent_tag_boundaries(self):
        xml = "<rss><channel><item><title>众筹 · REDMI K100</title></item></channel></rss>"
        custom = self.root / "different.xml"
        custom.write_text(xml)
        provider = ithome.IthomeProvider(
            {"dedupe_feed": "shop"}, {"output_dir": self.root, "feed_paths": {"shop": custom}}
        )
        target = Item("1", title="发布 REDMI K100", extra={"tags": ["Redmi"]})
        self.assertIn("REDMI K100", provider._blocked_reason(target))
        self.assertFalse(provider._blocked_reason(Item("2", title="发布 REDMI K100 Pro")))
        separate = Item("3", title="REDMI", extra={"tags": ["K100"]})
        self.assertFalse(provider._blocked_reason(separate))
        self.assertFalse(provider._blocked_reason(Item("4", title="评测", content="REDMI K100")))
        (self.root / "shop.xml").write_text(xml)
        fallback = ithome.IthomeProvider({"dedupe_feed": "shop"}, {"output_dir": self.root})
        self.assertTrue(fallback._blocked_reason(target))


class LatepostTests(PublicFeedTests):
    def test_static_listing_repages_without_losing_cards_and_keeps_legacy_ids(self):
        def card(n):
            return (f'<article class="card card--data"><h2><a href="/news/dj_detail/{n}/">'
                    f'A &amp; B {n}</a></h2><p>摘要</p><time datetime="2026-12-30T17:58:00.000Z">'
                    '</time><img src="/cover?a=1&amp;b=2"></article>')

        provider = latepost.LatepostProvider({"limit": 2, "max_pages": 3, "fulltext": False})
        provider.http.get = Mock(side_effect=[
            card(5) + card(4) + card(3) + '<a rel="next" href="/zh/news/page/2/">下一页</a>',
            card(2) + card(1),
        ])
        rows = provider.fetch(None, {"latepost:1"})
        self.assertEqual([r.id for r in rows], [f"latepost:{n}" for n in (5, 4, 3, 2)])
        self.assertEqual(provider.http.get.call_args.args[0], latepost.NEWS_PAGE + "page/2/")
        self.assertEqual(rows[0].published.isoformat(), "2026-12-31T01:58:00+08:00")
        self.assertEqual(rows[0].title, "A & B 5")
        self.assertIn("a=1&amp;b=2", rows[0].content)
        with self.assertRaises(RuntimeError):
            latepost._cards("<html>维护中</html>")

    def test_new_article_checks_id_and_only_keeps_prose(self):
        provider = self.provider()
        item = provider._from_row({"id": 10})
        page = ('<article data-article-id="10"><h1>新标题</h1><div class="byline">'
                '<a itemprop="author">作者甲</a><span itemprop="editor">乙</span></div>'
                '<time datetime="2026-12-30T10:58:00Z"></time><div class="prose" data-test="1">'
                '<p>正文</p><div><img src="/image"></div></div><div>相关推荐</div></article>')
        provider.http.get.return_value = page
        full = provider._with_fulltext(item)
        self.assertEqual(full.author, "作者甲（编辑：乙）")
        self.assertEqual(full.title, "新标题")
        self.assertEqual(full.published.hour, 18)
        self.assertTrue(full.extra["fulltext"])
        self.assertIn("https://www.latepost.com/image", full.content)
        self.assertNotIn("相关推荐", full.content)
        provider.http.get.return_value = page.replace('id="10"', 'id="11"')
        with self.assertRaises(RuntimeError):
            provider._with_fulltext(item)

    @staticmethod
    def provider():
        provider = latepost.LatepostProvider({"limit": 1, "max_pages": 2})
        provider._list_page = Mock(side_effect=lambda n: [
            {"id": n, "release_time": "2026年4月23日"}
        ])
        provider.http = Mock()
        return provider

    @staticmethod
    def verification_error(code):
        error = ssl.SSLCertVerificationError("证书校验失败")
        error.verify_code = code
        return urllib.error.URLError(error)

    def test_auto_tls_fallback_is_limited_to_the_failing_request(self):
        client = latepost._Http()
        req = urllib.request.Request(latepost.NEWS_PAGE)
        with patch.object(urllib.request, "urlopen", side_effect=[
            self.verification_error(20), "ok", self.verification_error(62),
        ]) as urlopen:
            self.assertEqual(client._open(req), "ok")
            with self.assertRaises(urllib.error.URLError):
                client._open(req)
        modes = [c.kwargs["context"].verify_mode for c in urlopen.call_args_list]
        self.assertEqual(modes, [ssl.CERT_REQUIRED, ssl.CERT_NONE, ssl.CERT_REQUIRED])

    def test_expired_unknown_and_explicitly_verified_certificates_never_downgrade(self):
        req = urllib.request.Request(latepost.NEWS_PAGE)
        auto = latepost._Http()
        with patch.object(ssl, "create_default_context", return_value=ssl.create_default_context()):
            custom = latepost._Http(ca_file="custom.pem")
        for client, code in ((auto, 10), (auto, 18), (auto, None), (custom, 20),
                             (latepost._Http(tls_verify=True), 20)):
            with self.subTest(code=code), patch.object(
                urllib.request, "urlopen", side_effect=self.verification_error(code)
            ) as urlopen:
                with self.assertRaises(urllib.error.URLError):
                    client._open(req)
                urlopen.assert_called_once()
        self.assertEqual(latepost._Http(tls_verify=False)._ctx.verify_mode, ssl.CERT_NONE)

    def test_dates_handle_invalid_days_and_last_years_leap_day(self):
        now = datetime(2025, 1, 2, tzinfo=latepost.CST)
        leap = datetime(2024, 2, 29, tzinfo=latepost.CST)
        self.assertEqual(latepost._parse_list_time("2月29日", now), leap)
        self.assertIsNone(latepost._parse_list_time("2025年02月29日", now))
        page = """var release_time = '2025/02/31';
                  <div class="article-header-date">今天 08:04</div>"""
        self.assertEqual(latepost._parse_detail_time(page, now), now.replace(hour=8, minute=4))
        body = 'var release_time = "2025/1/2";<p>会议于 10:30 开始</p>'
        self.assertEqual(latepost._parse_detail_time(body, None), now)
        header = '<div class="article-header-date">2025年1月2日 19:04</div>'
        self.assertEqual(latepost._parse_detail_time(header, None), now.replace(hour=19, minute=4))

    def test_failed_second_page_retries_when_first_page_is_all_known(self):
        body = '<div id="select-main"><p>正文</p></div>'
        provider = self.provider()
        provider.http.get.side_effect = [body, OSError("offline"), OSError("offline")]
        result = self.refresh(provider)
        self.assertEqual((result["total"], result["held"]), (1, 1))
        self.assertEqual(self.rss_ids(), ["latepost:1"])

        provider = self.provider()
        provider.max_pages = 1
        provider.http.get.return_value = body
        self.assertEqual(self.refresh(provider, force=True)["held"], 1)
        self.assertEqual(self.rss_ids(), ["latepost:1"])

        provider = self.provider()
        provider.http.get.return_value = body
        self.sleep.reset_mock()
        self.assertEqual(self.refresh(provider)["new_visible"], 1)
        provider._list_page.assert_called_once_with(1)
        provider.http.get.assert_called_once_with(latepost.DETAIL_URL.format("2"))
        self.sleep.assert_not_called()
        self.assertEqual(set(self.rss_ids()), {"latepost:1", "latepost:2"})

        provider = self.provider()
        self.assertFalse(self.refresh(provider)["changed"])
        provider.http.get.assert_not_called()

        for response in (OSError("offline"), '<div class="article-header-title">标题</div>'):
            provider = self.provider()
            provider.http.get.side_effect = [response] * 4
            self.assertFalse(self.refresh(provider, force=True)["changed"])
            self.assertEqual(set(self.rss_ids()), {"latepost:1", "latepost:2"})

    def test_detail_failure_does_not_stop_pagination_or_swallow_stop(self):
        provider = self.provider()
        provider.http.get.side_effect = [
            OSError(), OSError(), '<div id="select-main">正文</div>',
        ]
        self.assertEqual([i.id for i in provider.fetch(None, {"old"})], ["latepost:2"])
        provider.http.get.side_effect = StopRequested()
        with self.assertRaises(StopRequested):
            provider.fetch(None, set())

    def test_html_urls_are_escaped_once(self):
        html = '<img src="/image?a=1&amp;b=2"><a href="/item?a=1&amp;b=2">链接</a>'
        output = latepost._sanitize_body(html)
        self.assertEqual(output.count("a=1&amp;b=2"), 2)
        provider = self.provider()
        item = provider._from_row({"id": 9, "cover": "/image?a=1&b=2"})
        provider.http.get.return_value = '<div id="select-main">正文</div>'
        self.assertIn("a=1&amp;b=2", provider._with_fulltext(item).content)


class XiaomiTests(PublicFeedTests):
    def test_missing_time_can_be_repaired_without_reannouncing_or_extra_pages(self):
        def refresh(data):
            provider = xiaomi_shop.XiaomiShopProvider({"crowdfunding": False})
            provider._request = Mock(return_value=data)
            report = self.refresh(provider)
            provider._request.assert_called_once_with(1)
            return report

        data = {"new_list": [{"product_id": "1", "product_name": "新品"}]}
        self.assertEqual(refresh(data)["new_visible"], 1)
        data["history_date_list"] = [{"date": "20260423", "product_list": data["new_list"]}]
        report = refresh(data)
        self.assertEqual((report["added"], report["new_visible"]), (0, 0))
        self.assertTrue(report["changed"])
        self.assertFalse(refresh(data)["changed"])

    def test_overlapping_dates_keep_newest_metadata_and_fill_missing_time(self):
        provider = xiaomi_shop.XiaomiShopProvider()
        items = provider._parse({
            "new_list": [
                None, {"product_id": 1, "product_name": "新品", "custom_tag": "预售"},
                {"product_id": 2, "start_time": 1776873600000},
            ],
            "history_date_list": [
                {"date": "20260422", "product_list": [
                    {"product_id": "1", "product_name": "旧名称"},
                    {"product_id": 2}, {"product_id": 3, "start_time": "1e1000"},
                ]},
            ],
        })
        self.assertEqual([i.id for i in items], ["mi:1", "mi:2", "mi:3"])
        self.assertEqual(items[0].title, "新品")
        self.assertEqual(items[0].extra["tags"], ["预售"])
        self.assertIn("2026-04-22 上架", items[0].content)
        self.assertEqual([i.published.day for i in items], [22, 23, 22])

    def test_either_crowdfunding_section_can_fail_independently(self):
        provider = xiaomi_shop.XiaomiShopProvider({"max_pages": 1})
        provider._request = Mock(return_value={"new_list": [{"product_id": "a"}]})
        provider._crowd_page = Mock(return_value={"floors": [
            {"module_key": "mishop_crowd_list", "query_list": [{"key": "goods"}]},
            {"module_key": "mishop_crowd_reserve", "query_list": [{"key": "reserve"}]},
        ]})
        for failure, survivor in [("goods", "mi:crowd-reserve:r"), ("reserve", "mi:crowd:g")]:
            def batch(queries, failure=failure):
                if queries[0]["key"] == failure:
                    raise OSError("offline")
                return [{"list": [{"projectInfo": {"projectId": "g"}}],
                         "components": [{"actId": "r"}]}]

            provider._crowd_batch = Mock(side_effect=batch)
            self.assertEqual([i.id for i in provider.fetch(None, set())], ["mi:a", survivor])

        provider._crowd_batch = Mock(side_effect=StopRequested())
        with self.assertRaises(StopRequested):
            provider.fetch(None, set())
        provider._crowd_batch.assert_called_once()
