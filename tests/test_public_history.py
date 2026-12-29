"""直连源跨窗口、待发队列和切换合集的离线回归。"""

import xml.etree.ElementTree as ET
from unittest.mock import Mock, patch

from localrss.archive import Archive
from localrss.providers import ithome, latepost, xiaomi_shop
from localrss.store import Store
from tests.test_public_feeds import PublicFeedTests


class LatepostHistoryTests(PublicFeedTests):
    def run_page(self, ids, failed, *, exclude=(), same_day=False):
        provider = latepost.LatepostProvider(
            {"limit": 1, "max_pages": 2, "delay_s": 0},
            {"exclude_keywords": exclude},
        )

        def page(n):
            return [
                {"id": i, "release_time": f"2020年1月{1 if same_day else i}日",
                 "abstract": f"摘要{i}"}
                for i in ids[n - 1:n]
            ]

        def detail(news_id):
            if int(news_id) in failed:
                raise OSError("offline")
            return f'<div id="select-main"><p>正文{news_id}</p></div>'

        provider._list_page = Mock(side_effect=page)
        provider._detail = Mock(side_effect=detail)
        return self.refresh(provider, history=2), provider

    def test_detail_retry_survives_eviction_and_publishes_once(self):
        archive = Archive(self.root / "archive", "news")
        first, _ = self.run_page([2, 1], {1})
        self.assertEqual((first["held"], self.rss_ids()), (1, ["latepost:2"]))
        second, _ = self.run_page([3, 2], {1})
        self.assertEqual((second["held"], second["archived"]), (1, 0))
        self.assertEqual(self.rss_ids(), ["latepost:3", "latepost:2"])

        third, provider = self.run_page([3, 2], set())
        provider._list_page.assert_called_once_with(1)
        provider._detail.assert_called_once_with("1")
        self.assertEqual((third["new_visible"], third["released"], third["held"]), (1, 1, 0))
        self.assertEqual(self.rss_ids(), ["latepost:3", "latepost:2", "latepost:1"])

        fourth, provider = self.run_page([3, 2], set())
        provider._detail.assert_not_called()
        self.assertEqual((fourth["new_visible"], fourth["archived"]), (0, 1))
        archived, = archive.iter_items()
        self.assertEqual(archived.id, "latepost:1")
        self.assertIn("正文1", archived.content)
        self.assertNotIn("held", archived.extra)

    def test_prolonged_outage_does_not_grow_the_queue_without_limit(self):
        store = Store(self.root / "state/news.json")
        for n in range(1, 10):
            result, _ = self.run_page([n], set(range(1, n + 1)))
            self.assertEqual(result["held"], min(n, 2))
            self.assertLessEqual(len(store.load()), 4)
            if n > 2:
                self.assertEqual(result["new_visible"], 1)
                self.assertIn(f"latepost:{n - 2}", self.rss_ids())
        result, _ = self.run_page([9], set())
        self.assertEqual((result["held"], result["released"]), (0, 2))
        self.assertEqual(self.run_page([9], set())[0]["new_visible"], 0)

    def test_filtered_recovery_does_not_keep_a_stale_hold(self):
        self.run_page([2, 1], {1})
        result, _ = self.run_page([3, 2], set(), exclude=["正文1"])
        self.assertEqual((result["dropped"], result["held"]), (1, 0))
        self.assertFalse(any(i.extra.get("held") for i in Store(self.root / "state/news.json").load()))
        self.assertEqual(self.run_page([3, 2], set())[0]["archived"], 1)

    def test_same_day_queue_releases_oldest_failure_first(self):
        self.run_page([2, 1], {1, 2}, same_day=True)
        self.run_page([3, 2], {1, 2, 3}, same_day=True)
        self.assertEqual(self.rss_ids(), ["latepost:1"])


class XiaomiHistoryTests(PublicFeedTests):
    def run_page(self, rows, *, undated=(), force=False):
        provider = xiaomi_shop.XiaomiShopProvider({"crowdfunding": False}, {"history": 2})
        data = {
            "new_list": [{"product_id": pid} for pid in undated],
            "history_date_list": [
                {"date": f"202001{pid:02d}", "product_list": [{"product_id": pid}]}
                for pid in rows
            ],
        }
        provider._request = Mock(side_effect=lambda n: data if n == 1 else {})
        return self.refresh(provider, history=2, force=force), provider

    def test_undated_product_enters_full_window_then_gets_date_without_reposting(self):
        self.run_page([2, 1])
        with patch("localrss.providers.xiaomi_shop.time.time", return_value=1577980800):
            result, _ = self.run_page([2], undated=[3])
        self.assertEqual(result["new_visible"], 1)
        self.assertEqual(self.rss_ids(), ["mi:3", "mi:2"])
        first = ET.parse(self.root / "output/news.xml").find("channel/item")
        self.assertIsNone(first.find("pubDate"))

        result, provider = self.run_page([2], undated=[3])
        provider._request.assert_called_once_with(1)
        self.assertFalse(result["changed"])
        result, provider = self.run_page([3, 2], undated=[3])
        provider._request.assert_called_once_with(1)
        self.assertEqual((result["added"], result["new_visible"]), (0, 0))
        self.assertTrue(result["changed"])
        first = ET.parse(self.root / "output/news.xml").find("channel/item")
        self.assertIsNotNone(first.find("pubDate"))
        self.assertIn("2020-01-03 上架", first.findtext("description"))

    def test_first_seen_time_survives_refresh_but_does_not_pin_old_products(self):
        with patch("localrss.providers.xiaomi_shop.time.time", return_value=1577980800):
            self.run_page([2], undated=[3])
        self.run_page([4], undated=[3], force=True)
        self.assertEqual(self.rss_ids(), ["mi:4", "mi:3"])
        self.run_page([5, 4])
        self.assertEqual(self.rss_ids(), ["mi:5", "mi:4"])
        self.assertEqual(len(Store(self.root / "state/news.json").load()), 2)

    def test_full_window_skips_only_a_strictly_older_calendar_tail(self):
        self.run_page([2, 1])
        self.run_page([2, 1], undated=[3])
        result, provider = self.run_page([2, 1], undated=[3])
        provider._request.assert_called_once_with(1)
        self.assertFalse(result["changed"])
        self.assertEqual(result["archived"], 0)
        for rows, pinned, force in (([1, 2], [3], False), ([2, 1], [3, 1], False),
                                    ([3, 1], [2, 3], False), ([2, 1], [3], True)):
            with self.subTest(rows=rows, pinned=pinned, force=force):
                _, provider = self.run_page(rows, undated=pinned, force=force)
                self.assertEqual(provider._request.call_count, 2)


class IthomeHistoryTests(PublicFeedTests):
    def run_page(self, size, ids):
        provider = ithome.IthomeProvider({
            "max_pages": 1, "digest_size": size, "digest_max_age_hours": 0,
        })
        provider.http.get = Mock(return_value="".join(
            f'<li data-ot="2020-01-{n:02d}T12:00:00">'
            f'<a href="/0/900/{n:03d}.htm" class="title">文章{n}</a></li>'
            for n in ids
        ))
        return self.refresh(provider, history=4)

    @staticmethod
    def article(n):
        return f"ithome:https://www.ithome.com/0/900/{n:03d}.htm"

    def test_switching_digest_off_hides_indexes_without_evicting_articles(self):
        ids = [4, 3, 2, 1]
        self.assertEqual(self.run_page(2, ids)["new_visible"], 2)
        guids = self.rss_ids()
        self.assertEqual(len(guids), 2)
        result = self.run_page(0, ids)
        self.assertEqual(self.rss_ids(), [self.article(i) for i in ids])
        self.assertEqual((result["archived"], result["grouped"]), (0, 0))
        self.assertFalse(self.run_page(0, ids)["changed"])
        result = self.run_page(2, ids)
        self.assertEqual((result["new_visible"], result["derived"]), (0, 0))
        self.assertEqual(self.rss_ids(), guids)

    def test_switching_off_releases_a_pending_article_just_once(self):
        self.assertEqual(self.run_page(2, [1])["total"], 0)
        self.assertEqual(self.run_page(0, [1])["released"], 1)
        self.assertEqual(self.run_page(2, [1])["new_visible"], 0)
        self.assertEqual(self.rss_ids(), [self.article(1)])

    def test_standalone_releases_stay_single_and_old_digests_archive_once(self):
        self.run_page(2, [4, 3, 2, 1])
        newer, older = self.rss_ids()
        self.run_page(0, [6, 5, 4, 3])
        result = self.run_page(2, [6, 5, 4, 3])
        self.assertEqual(result["new_visible"], 0)
        self.assertEqual(self.rss_ids(), [self.article(6), self.article(5), newer])
        self.run_page(2, [8, 7, 6, 5])
        archived = list(Archive(self.root / "archive", "news").iter_items())
        self.assertCountEqual([item.id for item in archived], [older, newer])
