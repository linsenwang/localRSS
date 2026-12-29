"""用最小的本地微信库复现服务号正常、订阅号只剩聚合摘要的情况。"""

import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss.providers import wechat_mp as mp
from localrss.store import Store


def article(biz, mid, idx=1):
    return f"http://mp.weixin.qq.com/s?__biz={biz}&mid={mid}&idx={idx}&sn=abc&chksm=123"


class WechatTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = int(time.time()) - 120
        for folder in ("contact", "session", "message", "_webview"):
            (self.root / folder).mkdir()
        with closing(sqlite3.connect(self.root / "contact/contact.db")) as db, db:
            db.executescript("""
                CREATE TABLE contact(username, nick_name, local_type);
                CREATE TABLE biz_info(username, type, brand_info);
                INSERT INTO contact VALUES ('gh_one','订阅甲',1), ('gh_two','订阅乙',1),
                  ('gh_off','已取消',4), ('gh_svc','服务号',1);
                INSERT INTO biz_info VALUES ('gh_one',0,'?__biz=AAA=='),
                  ('gh_two',0,'?__biz=BBB=='), ('gh_off',0,'?__biz=OFF=='),
                  ('gh_svc',1,'?__biz=SVC==');
            """)
        with closing(sqlite3.connect(self.root / "session/session.db")) as db, db:
            db.executescript("""
                CREATE TABLE Name2Id(user_name);
                CREATE TABLE SessionTable(username,summary);
                INSERT INTO SessionTable VALUES ('brandsessionholder','[4] 订阅甲: 今日头条');
            """)
        with closing(sqlite3.connect(self.root / "_webview/share.db")) as db, db:
            db.execute("CREATE TABLE share_data_table(url, real_url, share_data)")
        self.store = Store(self.root / "wechat.json")
        self.provider = mp.WechatMpProvider(
            {"db_dir": str(self.root), "subscription_albums": True},
            {"state_path": str(self.store.path)},
        )
        self.enterContext(redirect_stdout(StringIO()))
        self.download = self.enterContext(patch.object(mp, "_download"))

    def message(self, user, url, title):
        table = "Msg_" + hashlib.md5(user.encode()).hexdigest()
        with closing(sqlite3.connect(self.root / "message/biz_message_0.db")) as db, db:
            db.execute(f"CREATE TABLE IF NOT EXISTS {table}"
                       "(create_time, local_type, message_content, WCDB_CT_message_content)")
            xml = (f"<appmsg><item><title><![CDATA[{title}]]></title>"
                   f"<url><![CDATA[{url}]]></url></item></appmsg>")
            db.execute(f"INSERT INTO {table} VALUES (?,21474836529,?,NULL)", (self.now, xml))

    def share(self, user, url, title, scene=90):
        data = {"userName": user, "title": title, "enterid": self.now,
                "scene": scene, "subscene": "236"}
        with closing(sqlite3.connect(self.root / "_webview/share.db")) as db, db:
            db.execute("INSERT INTO share_data_table VALUES (NULL,?,?)",
                       (url + "&key=private&pass_ticket=test#rd", json.dumps(data).encode()))

    def refresh(self):
        before = self.store.load()
        self.provider.previous_items = before
        data = self.provider.fetch(None, {i.id for i in before})
        merged, _ = self.store.merge_items(before, data)
        merged = self.provider.prune_superseded(merged)
        result = self.provider.postprocess(merged, None)
        self.store.save(merged)
        return result

    def test_unopened_article_and_service_message_coexist(self):
        self.message("gh_one", article("AAA==", 1), "昨天")
        self.message("gh_svc", article("SVC==", 1), "服务号通知")
        self.share("gh_one", article("AAA==", 2), "旧标题")

        def download(url, **kwargs):
            if "/mp/appmsgalbum?" not in url:
                return """<div id="js_content">正文</div>
                    var album_info_list = [{albumId: '100', albumIdStr: '100'}];"""
            self.assertIn("album_id=100", url)
            return json.dumps({"base_resp": {"ret": 0}, "getalbum_resp": {"article_list": [
                {"url": article(biz, mid, idx), "title": title, "create_time": str(ts)}
                for biz, mid, idx, title, ts in (
                    ("AAA==", 1, 1, "重复", self.now),
                    ("AAA==", 2, 1, "新标题", self.now + 10),
                    ("AAA==", 2, 2, "未打开的次条", self.now + 10),
                    ("BBB==", 3, 1, "其他账号", self.now),
                    ("AAA==", 4, 1, "过期", self.now - 8 * 86400),
                )
            ]}})

        self.download.side_effect = download
        with patch.object(mp.time, "sleep"):
            items = self.refresh()
        self.assertEqual({i.title for i in items}, {"昨天", "服务号通知", "新标题", "未打开的次条"})
        self.assertTrue(all(i.content == "正文" for i in items))
        # 一次列表、四篇正文；用于识别合集的那一篇不再下载第二次。
        self.assertEqual(self.download.call_count, 5)
        old = next(i for i in items if i.title == "新标题")
        self.message("gh_one", article("AAA==", 2).replace("123", "456"), "正式推送")
        self.download.reset_mock()
        items = self.refresh()
        self.download.assert_not_called()
        self.assertEqual(len(items), 4)
        late = next(i for i in items if i.title == "正式推送")
        self.assertEqual((late.id, late.content), (old.id, old.content))
        self.assertFalse(late.extra["via_album"])

    def test_expired_push_only_seeds_album_on_cold_start(self):
        self.provider.options["fulltext"] = False
        self.now -= 10 * 86400
        self.message("gh_one", article("AAA==", 1), "旧消息")
        self.download.side_effect = [
            """<div id="js_content"></div>var album_info_list = [{albumIdStr:'42'}];""",
            json.dumps({"base_resp": {"ret": 0}, "getalbum_resp": {"article_list": [
                {"url": article("AAA==", 2), "title": "今日", "create_time": int(time.time())},
                {"url": article("AAA==", 1), "title": "旧消息", "create_time": self.now},
            ]}}),
        ]
        self.assertEqual([i.title for i in self.refresh()], ["今日"])

    def test_only_followed_feed_or_matching_sender_and_summary(self):
        self.provider.options["subscription_albums"] = False
        self.provider.options["fulltext"] = False
        self.share("gh_one", article("AAA==", 1), "今日头条", scene=1)
        self.share("gh_two", article("BBB==", 2), "今日头条", scene=1)
        self.share("gh_two", article("BBB==", 3), "从列表打开")
        self.share("gh_one", article("AAA==", 4), "搜索", scene=7)
        self.share("gh_off", article("OFF==", 5), "已取消")
        self.share("gh_two", article("AAA==", 6), "账号不匹配")
        self.share("gh_one", article("AAA==", 7).replace("qq.com", "qq.com.example"), "广告")
        self.share("gh_svc", article("SVC==", 8), "非订阅号")
        items = self.refresh()
        self.assertEqual({(i.title, i.author) for i in items},
                         {("今日头条", "订阅甲"), ("从列表打开", "订阅乙")})
        self.assertTrue(all("key=" not in i.link and "pass_ticket=" not in i.link for i in items))
        with closing(sqlite3.connect(self.root / "session/session.db")) as db, db:
            db.execute("UPDATE SessionTable SET summary='订阅乙：另一篇'")
        self.assertEqual([i.id for i in self.refresh()], [i.id for i in items])
        self.download.assert_not_called()

    def test_cached_album_needs_no_message_and_respects_account_filter(self):
        self.provider.options.update(accounts=["订阅乙"], fulltext=False)
        cache = {biz: {"articles": {}, "albums": {"456": 0}} for biz in ("AAA==", "BBB==", "OFF==")}
        (self.root / "wechat.albums.json").write_text(json.dumps(cache))
        self.download.return_value = json.dumps({
            "base_resp": {"ret": 0}, "getalbum_resp": {"article_list": [
                {"url": article("BBB==", 5), "title": "今日", "create_time": self.now}
            ]}})
        self.assertEqual([i.author for i in self.refresh()], ["订阅乙"])
        self.download.assert_called_once()
        self.assertIn("BBB", self.download.call_args.args[0])

    def test_old_article_opened_today_is_not_republished_or_refetched(self):
        self.provider.options["subscription_albums"] = False
        self.share("gh_one", article("AAA==", 9), "旧文")
        self.download.return_value = (
            f'<div id="js_content">正文</div><script>var ct = "{self.now-8*86400}";</script>'
        )
        for _ in range(3):
            self.assertEqual(self.refresh(), [])
        self.download.assert_called_once()

    def test_album_outage_does_not_block_service_or_cache(self):
        self.message("gh_svc", article("SVC==", 1), "服务号通知")
        self.share("gh_one", article("AAA==", 2), "今日头条")
        (self.root / "wechat.albums.json").write_text('{"AAA==":{"albums":{"42":0},"articles":{}}}')

        def download(url, **kwargs):
            if "appmsgalbum" in url:
                raise TimeoutError()
            return f'<div id="js_content">全文</div><script>var ct = "{self.now-7200}";</script>'

        self.download.side_effect = download
        with redirect_stderr(StringIO()), patch.object(mp.time, "sleep"):
            items = self.refresh()
        self.assertEqual([i.title for i in items], ["服务号通知", "今日头条"])
        self.assertEqual(items[1].published.timestamp(), self.now - 7200)

    def test_memory_feed_fills_unstored_article_and_rejects_fragments(self):
        self.provider.options.update(
            subscription_albums=False, webview_cache=False, fulltext=False,
            memory_feed=True, memory_scan=False,
        )
        self.message("gh_one", article("AAA==", 12), "库里已有的")
        cache = {"items": [
            # 同一篇的 JSON 完整副本优先于内存碎片里抓到的串台标题。
            {"url": article("AAA==", 7), "title": "串台的标题", "source": "gh_two",
             "show": "", "datetime": self.now, "appmsgid": 7, "json": False},
            {"url": article("AAA==", 7), "title": "内存里的新文章", "source": "gh_one",
             "show": "订阅甲", "datetime": self.now, "appmsgid": 7, "json": True},
            # 来源与 __biz 对应账号不一致；未关注；过期；碎片且没有来源。
            {"url": article("AAA==", 8), "title": "来源串台", "source": "gh_two",
             "show": "", "datetime": self.now, "appmsgid": 8, "json": True},
            {"url": article("OFF==", 9), "title": "已取消", "source": "gh_off",
             "show": "", "datetime": self.now, "appmsgid": 9, "json": True},
            {"url": article("AAA==", 10), "title": "过期", "source": "gh_one",
             "show": "", "datetime": self.now - 20 * 86400, "appmsgid": 10, "json": True},
            {"url": article("AAA==", 11), "title": "无来源碎片", "source": "",
             "show": "", "datetime": self.now, "appmsgid": 11, "json": False},
            # 消息库里已有同一篇，不能再多出一条。
            {"url": article("AAA==", 12), "title": "库里已有的", "source": "gh_one",
             "show": "订阅甲", "datetime": self.now, "appmsgid": 12, "json": True},
        ]}
        (self.root / "wechat.memory.json").write_text(json.dumps(cache))
        items = self.refresh()
        self.assertEqual({(i.title, i.author) for i in items},
                         {("库里已有的", "订阅甲"), ("内存里的新文章", "订阅甲")})
        new = next(i for i in items if i.title == "内存里的新文章")
        self.assertTrue(new.extra["via_memory"])
        self.assertFalse(next(i for i in items if i.title == "库里已有的").extra["via_memory"])
        self.download.assert_not_called()

    def test_scan_overlaps_database_refresh_and_is_used_this_round(self):
        self.provider.options.update(memory_feed=True, memory_scan=True,
                                     subscription_albums=False, fulltext=False)
        ready = threading.Barrier(2, timeout=3)

        def scan():
            ready.wait()
            (self.root / "wechat.memory.json").write_text(json.dumps({"items": [
                {"title": "补到的文章", "url": article("AAA==", 7), "datetime": self.now},
            ]}))

        with (patch.object(self.provider, "_scan_memory", side_effect=scan),
              patch.object(self.provider, "_trigger_helper", side_effect=ready.wait)):
            self.provider.setup(None)
        self.assertEqual([i.title for i in self.refresh()], ["补到的文章"])

    def test_busy_helper_still_prevents_reading_database(self):
        def busy():
            self.provider.helper_busy = True

        with (patch.object(self.provider, "_trigger_helper", side_effect=busy),
              patch.object(self.provider, "_accounts") as accounts):
            self.provider.setup(None)
            self.assertEqual(self.provider.fetch(None, set()), [])
            accounts.assert_not_called()

    def test_memory_scan_honors_window_and_cache_interval(self):
        self.provider.options.update(memory_feed=True, memory_scan=True, days=21)
        with patch.object(mp.subprocess, "run") as run:
            run.return_value.returncode = 0
            run.return_value.stdout = ""
            self.provider._scan_memory()
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--days") + 1], "21")
            (self.root / "wechat.memory.json").write_text('{"items": []}')
            self.provider._scan_memory()
            run.assert_called_once()
