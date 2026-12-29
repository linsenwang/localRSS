"""状态和持续归档，所有数据只写临时目录。"""

import gzip
import json
import os
import stat
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from localrss.archive import Archive
from localrss.models import Item, published_key
from localrss.store import Store


class DiskTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)


class StoreTests(DiskTests):
    def setUp(self):
        super().setUp()
        self.path = self.root / "feed.json"

    def test_legacy_state_fingerprints_and_direct_save(self):
        store = Store(self.path)
        self.assertEqual(store.load(), [])
        self.assertFalse(self.path.exists())
        self.path.write_text('{"items":[{"id":"old","title":null}]}', encoding="utf-8")
        self.assertEqual(store.load(), [Item("old")])
        seen = {"fingerprint": "2026-08-14T12:00:00|old"}
        store.set_seen_content(seen)
        store.seen_content().clear()
        store.save([Item("new", title="正文")])
        Store(self.path).save([Item("latest")])
        self.assertEqual(Store(self.path).seen_content(), seen)
        self.assertEqual(Store(self.path).known_ids(), {"latest"})
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_state_encoding_keeps_legacy_structure_for_empty_and_wide_text_windows(self):
        store = Store(self.path)
        seen = {'指纹\n"': '2026-01-02|文档📝'}
        store.set_seen_content(seen)
        rows = [Item("a", title='大段 "标题"\n', content="正文📝" * 50000,
                     extra={"列表": [True, {"正文": "}],\n☀️"}, None]}),
                Item("b", content="第二篇", published=datetime(2026, 1, 2, tzinfo=timezone.utc))]
        for items in ([], rows[:1], rows):
            data = store._serialize(items)
            self.assertIsInstance(data, bytes)
            doc = json.loads(data.decode("utf-8"))
            self.assertEqual(set(doc), {"updated", "seen_content", "items"})
            self.assertEqual(doc["seen_content"], seen)
            self.assertEqual(doc["items"], [i.to_dict() for i in items])
            store.save(items)
            self.assertEqual(Store(self.path).load(), items)
            self.assertEqual(Store(self.path).seen_content(), seen)
        previous = self.path.read_bytes()
        with self.assertRaises(TypeError):
            store.save([Item("good"), Item("bad", extra={"unsupported": object()})])
        self.assertEqual(self.path.read_bytes(), previous)

    def test_corrupt_state_is_never_treated_as_an_empty_feed(self):
        for raw in (
            b'{"items":[', b'\xff', b"[]", b'{"subscribers":{}}', b'{"items":{}}',
            b'{"items":[null]}', b'{"items":[{"id":[]}]}',
            b'{"items":[{"id":"  "}]}',
            b'{"items":[{"id":"x","content":"full"},{"id":"x","content":"short"}]}',
            b'{"items":[{"id":"x","extra":["bad"]}]}',
            b'{"items":[{"id":"x","published":123}]}',
            b'{"items":[],"seen_content":{"bad":{}}}',
        ):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                with self.assertRaisesRegex(ValueError, self.path.name):
                    Store(self.path).load()
                with self.assertRaises(ValueError):
                    Store(self.path).save([Item("new")])
                self.assertEqual(self.path.read_bytes(), raw)
        self.path.unlink()
        self.path.mkdir()
        with self.assertRaises(IsADirectoryError):
            Store(self.path).load()

    def test_duplicate_ids_cannot_replace_existing_state(self):
        store = Store(self.path)
        store.save([Item("article", content="完整正文")])
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "重复"):
            store.save([Item("article"), Item("article", content="摘要")])
        self.assertEqual(self.path.read_bytes(), original)

    def test_stale_snapshot_does_not_replace_newer_state(self):
        first, stale = Store(self.path), Store(self.path)
        self.assertEqual(stale.load(), [])
        first.save([Item("a")])
        with self.assertRaisesRegex(RuntimeError, "其他进程"):
            stale.save([Item("b")])
        self.assertEqual(stale.load(), [Item("a")])
        first.save([Item("c")])
        with self.assertRaises(RuntimeError):
            stale.save([Item("d")])
        self.assertEqual(Store(self.path).load(), [Item("c")])

    def test_concurrent_merge_retains_every_update(self):
        def merge(n):
            return Store(self.path).merge([Item(str(n))])[1]

        with ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(list(pool.map(merge, range(16))), [1] * 16)
        self.assertEqual(Store(self.path).known_ids(), {str(n) for n in range(16)})

    def test_window_and_filter_changes_do_not_mutate_either_snapshot(self):
        old = Item("1", content="全文", extra={"content_locked": True, "old": [1]})
        incoming = Item("1", content="摘要", extra={"content_locked": False, "new": [2]})

        def trim(items, limit):
            items[0].extra["old"].append(3)
            items[0].extra["new"].append(4)
            return items[:limit]

        items, added = Store(self.path).merge_items([old], [incoming], trim_history=trim)
        self.assertEqual((added, items[0].content), (0, "全文"))
        self.assertTrue(items[0].extra["content_locked"])
        self.assertEqual((old.extra["old"], incoming.extra["new"]), ([1], [2]))
        self.assertEqual(incoming.content, "摘要")
        self.assertNotIn("old", incoming.extra)

    def test_window_uses_actual_instant_for_mixed_local_and_offset_dates(self):
        stamp = 1767225600
        local = datetime.fromtimestamp(stamp)
        offset = datetime.fromtimestamp(stamp + 60, timezone.utc)
        self.assertEqual(published_key(local), stamp)
        self.assertEqual(published_key(offset), stamp + 60)
        kept, _ = Store(self.path, history=1).merge_items(
            [Item("older", published=local)], [Item("newer", published=offset)]
        )
        self.assertEqual([item.id for item in kept], ["newer"])
        self.assertLess(published_key(None), published_key(datetime.min))
        self.assertLess(published_key(datetime.min), published_key(datetime.max))

    def test_detached_item_isolates_deep_collections_and_temporary_fields(self):
        item = Item("id", "标题", "https://example.invalid/", "作者", datetime.now(timezone.utc),
                    "全文" * 1000, {"nested": [{"v": [True, 7, 2.1, None]}], "tags": {"a"}})
        copy = item.detached()
        self.assertEqual(copy, item)
        self.assertIs(copy.content, item.content)
        copy.extra["nested"][0]["v"][1] = 8
        copy.extra["tags"].add("b")
        copy.title = "新版"
        self.assertEqual(item.title, "标题")
        self.assertEqual(item.extra, {"nested": [{"v": [True, 7, 2.1, None]}], "tags": {"a"}})

    def test_invalid_guid_always_falls_back_to_hashable_id(self):
        for guid in ([], ["bad"], {"id": 1}, None, 2, "   "):
            self.assertEqual(Item("id", extra={"rss_guid": guid}).rss_guid, "id")
        self.assertEqual(Item("id", extra={"rss_guid": "stable"}).rss_guid, "stable")


class ArchiveTests(DiskTests):
    def setUp(self):
        super().setUp()
        self.archive = Archive(self.root / "archive", "feed", rotate_bytes=0)

    def ids(self):
        return [item.id for item in self.archive.iter_items()]

    def test_no_side_effects_on_empty_read(self):
        self.assertEqual(self.archive.append([]), 0)
        self.assertEqual(self.archive.summary(), {"files": 0, "bytes": 0, "live_bytes": 0})
        self.assertEqual(self.ids(), [])
        self.assertEqual(self.archive.tail_records(4), [])
        self.assertFalse(self.archive.dir.exists())

    def test_same_second_segment_numbers_and_dotted_sibling_ids(self):
        other = Archive(self.archive.dir, "feed.more", rotate_bytes=1)
        other.append([Item("sibling")])
        self.archive.rotate_bytes = 1
        with patch("localrss.archive.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 24, 12, 0, 0)
            for n in range(12):
                self.archive.append([Item(str(n))])
        self.assertEqual(self.ids(), [str(n) for n in range(12)])
        self.assertEqual(self.archive.summary()["files"], 12)
        self.assertEqual(self.archive.summary()["live_bytes"], 0)
        self.assertTrue(all(p.suffix == ".gz" for p in self.archive.files()))
        self.assertEqual([i.id for i in other.iter_items()], ["sibling"])

    def test_bad_lines_bad_gzip_and_interrupted_append_do_not_hide_good_records(self):
        archive = self.archive
        archive.append([Item("first")])
        (archive.dir / "feed.20261224-120000-1.jsonl.gz").write_bytes(b"not gzip")
        (archive.dir / "feed.20261224-120000-2.jsonl.gz").write_bytes(
            gzip.compress(b"abc")[:10] + b"\xff" * 20
        )
        with archive.live.open("ab") as stream:
            stream.write(b'\xff\n\n{"item":null}\n{"item":{"id":1}}\n{"item":{"id":"x",'
                         b'"published":[]}}\n{"item":')
        archive.append([Item("last")])
        self.assertEqual(self.ids(), ["first", "last"])
        self.assertEqual(archive.tail_records(10), list(archive.iter_records()))
        report = archive.stats()
        self.assertEqual(report["items"], 2)
        self.assertEqual(report["read_errors"], 2)
        self.assertEqual(report["invalid_rows"], 5)

    def test_stats_counts_unreadable_file_without_hiding_healthy_segments(self):
        self.archive.rotate_bytes = 1
        self.archive.append([Item("compressed")])
        self.archive.rotate_bytes = 0
        self.archive.append([Item("live")])
        live = self.archive.live
        original = Path.open

        def deny(path, *args, **kwargs):
            if path == live:
                raise PermissionError("not readable")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", deny):
            stats = self.archive.stats()
        self.assertEqual((stats["items"], stats["read_errors"], stats["invalid_rows"]), (1, 1, 0))

    def test_failed_batch_rolls_back_before_retry(self):
        archive = self.archive
        archive.append([Item("old")])
        original = archive.live.read_bytes()
        with self.assertRaises(TypeError):
            archive.append([Item("new"), Item("bad", extra={"v": object()})])
        self.assertEqual(archive.live.read_bytes(), original)
        with patch("localrss.archive.os.fsync", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                archive.append([Item("new")])
        self.assertEqual(archive.live.read_bytes(), original)
        archive.append([Item("new")])
        self.assertEqual(self.ids(), ["old", "new"])
        self.assertEqual(stat.S_IMODE(archive.live.stat().st_mode), 0o600)

    def test_legacy_rotation_is_visible_before_recovery(self):
        archive = self.archive
        archive.append([Item("legacy")])
        os.replace(archive.live, archive.rotating)
        self.assertEqual(self.ids(), ["legacy"])
        archive.append([Item("current")])
        self.assertFalse(archive.rotating.exists())
        self.assertEqual(self.ids(), ["legacy", "current"])

    def test_failed_compression_is_visible_and_recovers_without_duplicate(self):
        archive = self.archive
        archive.rotate_bytes = 1
        with (patch("localrss.archive.shutil.copyfileobj", side_effect=OSError("disk full")),
              redirect_stderr(StringIO()) as stderr):
            self.assertEqual(archive.append([Item("old")]), 1)
        self.assertIn("下次重试", stderr.getvalue())
        self.assertEqual(self.ids(), ["old"])
        self.assertEqual(list(archive.dir.glob("*.tmp")), [])
        # 被强制终止的进程来不及清理压到一半的临时文件。
        partial = archive.files()[0].with_suffix(".tmp")
        partial.write_bytes(b"partial gzip")
        archive.rotate_bytes = 0
        archive.append([Item("new")])
        self.assertFalse(partial.exists())
        self.assertEqual(self.ids(), ["old", "new"])
        self.assertEqual([p.suffix for p in archive.files()], [".gz", ".jsonl"])

    def test_broken_gzip_cannot_supersede_usable_pending_segment(self):
        archive = self.archive
        archive.append([Item("untouched")])
        target = archive.dir / "feed.20261224-120000-1.jsonl.gz"
        pending = target.with_name(target.name + ".rotating")
        os.replace(archive.live, pending)
        target.write_bytes(b"truncated")
        self.assertEqual(self.ids(), ["untouched"])
        archive.append([Item("latest")])
        self.assertEqual(self.ids(), ["untouched", "latest"])
        self.assertFalse(pending.exists())
        self.assertIn(b"untouched", gzip.decompress(target.read_bytes()))

    def test_interruption_after_publishing_gzip_does_not_duplicate(self):
        archive = self.archive
        archive.rotate_bytes = 1
        unlink = Path.unlink

        def interrupt(path, *args, **kwargs):
            if path.suffix == ".rotating":
                raise OSError("interrupted")
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", interrupt), redirect_stderr(StringIO()):
            archive.append([Item("old")])
        self.assertEqual(len(list(archive.dir.glob("*.rotating"))), 1)
        self.assertEqual(self.ids(), ["old"])
        archive.append([Item("new")])
        self.assertEqual(list(archive.dir.glob("*.rotating")), [])
        self.assertEqual(self.ids(), ["old", "new"])

    def test_concurrent_rotation_writers_share_one_archive(self):
        def append(n):
            return Archive(self.archive.dir, "feed", rotate_bytes=1).append([Item(str(n))])

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(append, range(12))), [1] * 12)
        self.assertCountEqual(self.ids(), [str(n) for n in range(12)])

    def test_recent_dedupe_preserves_revisions_and_ordinary_append(self):
        archive = self.archive
        archive.rotate_bytes = 1
        original = Item("id", content="早期", extra={"nested": ["a"]})
        changed = Item("id", content="新正文", extra={"nested": ["a"]})
        updated = Item("id", content="新正文", extra={"nested": ["b"]})
        self.assertEqual(archive.append([original, original], dedupe_recent=True), 1)
        archive.rotate_bytes = 0
        self.assertEqual(archive.append([original, changed, updated], dedupe_recent=True), 2)
        self.assertEqual(archive.append([original, changed, updated], dedupe_recent=True), 0)
        self.assertEqual(archive.append([original]), 1)
        self.assertEqual(list(archive.iter_items()), [original, changed, updated, original])

    def test_recent_dedupe_only_checks_a_bounded_window(self):
        archive = self.archive
        archive.rotate_bytes = 1
        archive.append([Item("outside")])
        archive.rotate_bytes = 0
        archive.append([Item(str(n)) for n in range(64)])
        with patch("localrss.archive.gzip.open", side_effect=AssertionError("读了旧段")):
            self.assertEqual(archive.append([Item("outside"), Item("1")], dedupe_recent=True), 1)
        self.assertEqual(self.ids().count("outside"), 2)
        self.assertEqual(self.ids().count("1"), 1)

    def test_rotated_tail_avoids_decompressing_unrelated_ids_but_still_checks_versions(self):
        archive = self.archive
        archive.rotate_bytes = 1
        history = [Item(str(n), content="全文") for n in range(72)]
        archive.append(history)
        reader = Archive(archive.dir, "feed", rotate_bytes=0)
        with patch("localrss.archive.gzip.open", side_effect=AssertionError("不需要旧分段")):
            self.assertEqual(reader.append([Item("new")], dedupe_recent=True), 1)
            self.assertEqual(reader.append([Item("new")], dedupe_recent=True), 0)
        changed = Item("70", content="编辑")
        self.assertEqual(reader.append([history[-1], changed], dedupe_recent=True), 1)
        self.assertEqual(list(reader.iter_items()), history + [Item("new"), changed])
        self.assertEqual(stat.S_IMODE(reader.tail_index.stat().st_mode), 0o600)

    def test_tail_index_is_disposable_and_never_trusted_for_a_replaced_segment(self):
        archive = self.archive
        archive.rotate_bytes = 1
        archive.append([Item(str(n)) for n in range(64)])
        archive.rotate_bytes = 0
        segment, = archive.files()
        stamp = segment.stat().st_mtime_ns
        body = gzip.decompress(segment.read_bytes()).replace(b'"id": "63"', b'"id": "xx"')
        temp = segment.with_suffix(".tmp")
        temp.write_bytes(gzip.compress(body))
        os.utime(temp, ns=(stamp, stamp))
        temp.replace(segment)
        self.assertEqual(archive.append([Item("xx")], dedupe_recent=True), 0)
        for broken in (b"bad", b"[]", b'{"ids":[{}]}', b"\xff"):
            archive.tail_index.write_bytes(broken)
            self.assertEqual(archive.append([Item("xx")], dedupe_recent=True), 0)
        archive.tail_index.unlink()
        self.assertEqual(archive.append([Item("xx")], dedupe_recent=True), 0)
        self.assertEqual(len(self.ids()), 64)

    def test_one_small_segment_cannot_hide_duplicates_in_earlier_gzip_files(self):
        archive = self.archive
        archive.rotate_bytes = 1
        archive.append([Item(str(n)) for n in range(64)])
        archive.append([Item("last")])
        self.assertEqual(archive.append([Item("62")], dedupe_recent=True), 0)
        self.assertEqual(archive.append([Item("0")], dedupe_recent=True), 1)

    def test_index_failure_keeps_readable_archive_and_retries_check_full_contents(self):
        archive = self.archive
        archive.rotate_bytes = 1
        items = [Item(str(n)) for n in range(64)]
        with patch("localrss.archive.atomic_write_text", side_effect=OSError("disk full")):
            self.assertEqual(archive.append(items), 64)
        self.assertEqual(list(archive.iter_items()), items)
        self.assertFalse(archive.tail_index.exists())
        self.assertEqual(archive.append(items[-2:], dedupe_recent=True), 0)

    def test_concurrent_retry_dedupe_and_write_are_one_operation(self):
        def append(_):
            return Archive(self.archive.dir, "feed").append([Item("same")], dedupe_recent=True)

        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(sum(pool.map(append, range(8))), 1)
        self.assertEqual(self.ids(), ["same"])

    def test_tail_skips_older_files_and_handles_long_multibyte_lines(self):
        archive = self.archive
        archive.rotate_bytes = 1
        archive.append([Item(str(n)) for n in range(5)])
        archive.append([Item(str(n)) for n in range(5, 8)])
        archive.rotate_bytes = 0
        archive.append([Item(str(n), content="中文🌙" * (n * 2000)) for n in range(8, 12)])
        all_records = list(archive.iter_records())
        with patch("localrss.archive.gzip.open", side_effect=AssertionError("读了旧段")):
            self.assertEqual(archive.tail_records(4), all_records[-4:])

        def even(rec):
            return int(rec["item"]["id"]) % 2 == 0

        for n in (1, 3, 4, 5, 20):
            self.assertEqual(archive.tail_records(n), all_records[-n:])
            self.assertEqual(archive.tail_records(n, predicate=even),
                             [r for r in all_records if even(r)][-n:])
        self.assertEqual(archive.tail_records(0), [])

    def test_stats_mixed_timezone_and_missing_date(self):
        earlier = datetime(2026, 1, 1, 3, tzinfo=timezone(timedelta(hours=2)))
        later = datetime.fromtimestamp(earlier.timestamp() + 3600)
        self.archive.append([Item("a", published=later), Item("b"),
                             Item("c", published=earlier)])
        stats = self.archive.stats()
        self.assertEqual((stats["items"], stats["first"], stats["last"]), (3, earlier, later))


if __name__ == "__main__":
    unittest.main()
