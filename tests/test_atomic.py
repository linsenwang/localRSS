"""并发写入、替换失败和权限不变式。"""

import stat
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from localrss.atomic import atomic_write_bytes, atomic_write_text


class AtomicTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "out" / "中文.xml"

    def test_create_overwrite_and_private_modes(self):
        atomic_write_text(self.path, "中文\n")
        self.assertEqual(self.path.read_bytes(), "中文\n".encode())
        self.path.chmod(0o640)
        atomic_write_text(self.path, "替换")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o640)
        atomic_write_text(self.path, "仅自己可读", mode=0o600)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)

    def test_no_corruption_or_leftovers_on_error(self):
        atomic_write_bytes(self.path, b"old")
        for name in ("fsync", "replace"):
            with self.subTest(name=name), patch(
                f"localrss.atomic.os.{name}", side_effect=OSError("out of space")
            ), self.assertRaises(OSError):
                atomic_write_text(self.path, "new")
            self.assertEqual(self.path.read_bytes(), b"old")
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_concurrent_writers_get_independent_files(self):
        import os
        replace = os.replace
        barrier = threading.Barrier(4, timeout=5)
        def together(src, dst):
            barrier.wait()
            replace(src, dst)

        payloads = [bytes([i]) * 100_000 for i in range(4)]
        with (patch("localrss.atomic.os.replace", side_effect=together),
              ThreadPoolExecutor(max_workers=4) as pool):
            list(pool.map(lambda data: atomic_write_bytes(self.path, data), payloads))
        self.assertIn(self.path.read_bytes(), payloads)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
