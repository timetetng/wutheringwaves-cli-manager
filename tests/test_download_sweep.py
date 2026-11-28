#!/usr/bin/env python3
"""中间文件清理回归测试：正式文件已存在时，被中断的下载不能一直占着游戏目录。"""

import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ww_manager.base.download import sweep_stale_temp


class SweepStaleTempTests(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.sub = self.root / "Client" / "Content" / "Paks"
        self.sub.mkdir(parents=True)

    def write(self, path: Path, age_seconds: float = 7200, size: int = 4) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * size)
        stamp = time.time() - age_seconds
        os.utime(path, (stamp, stamp))
        return path

    def test_removes_temp_and_segments_when_final_exists(self):
        final = self.write(self.sub / "pakchunk0.pak")
        temp = self.write(self.sub / "pakchunk0.pak.temp", size=2)
        segments = self.write(self.sub / "pakchunk0.pak.temp.segments", size=8)

        self.assertEqual(sweep_stale_temp(self.root), 2)
        self.assertTrue(final.exists())
        self.assertFalse(temp.exists())
        self.assertFalse(segments.exists())

    def test_keeps_resumable_temp_without_final(self):
        temp = self.write(self.sub / "pakchunk1.pak.temp")
        segments = self.write(self.sub / "pakchunk1.pak.temp.segments")

        self.assertEqual(sweep_stale_temp(self.root), 0)
        self.assertTrue(temp.exists())
        self.assertTrue(segments.exists())

    def test_keeps_recent_temp(self):
        self.write(self.sub / "pakchunk2.pak")
        temp = self.write(self.sub / "pakchunk2.pak.temp", age_seconds=10)

        self.assertEqual(sweep_stale_temp(self.root, min_age=3600), 0)
        self.assertTrue(temp.exists())

    def test_removes_orphan_segments(self):
        segments = self.write(self.sub / "pakchunk3.pak.temp.segments")

        self.assertEqual(sweep_stale_temp(self.root), 1)
        self.assertFalse(segments.exists())

    def test_ignores_files_not_matching_suffix(self):
        self.write(self.sub / "pakchunk4.pak")
        self.write(self.sub / "notes.tmp")

        self.assertEqual(sweep_stale_temp(self.root), 0)


if __name__ == "__main__":
    unittest.main()
