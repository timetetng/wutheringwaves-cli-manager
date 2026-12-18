"""规模统计：逻辑大小、分配块回退、btrfs 独占/共用两列解析。"""

import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ww_manager.base.disk_usage import (
    _allocated_bytes,
    _btrfs_usage,
    directory_usage,
    human_size,
    subtree_usage,
)


class AllocatedBytesTests(unittest.TestCase):
    def test_unix_st_blocks_is_used(self):
        stat = SimpleNamespace(st_size=10, st_blocks=8)
        self.assertEqual(_allocated_bytes(stat), 8 * 512)

    def test_windows_without_st_blocks_falls_back_to_size(self):
        stat = SimpleNamespace(st_size=12345)
        self.assertEqual(_allocated_bytes(stat), 12345)


class DirectoryUsageTests(unittest.TestCase):
    def test_counts_files_and_logical_bytes(self):
        with tempfile.TemporaryDirectory(prefix="ww-usage-") as tmp:
            root = Path(tmp)
            (root / "a").write_bytes(b"x" * 10)
            (root / "b").write_bytes(b"y" * 20)
            with patch("ww_manager.base.disk_usage._btrfs_usage", return_value=None):
                files, logical, actual = directory_usage(root)
        self.assertEqual(files, 2)
        self.assertEqual(logical, 30)
        self.assertGreaterEqual(actual, 0)

    def test_prefers_btrfs_exclusive_size(self):
        with tempfile.TemporaryDirectory(prefix="ww-usage-") as tmp:
            root = Path(tmp)
            (root / "a").write_bytes(b"x")
            with patch("ww_manager.base.disk_usage._btrfs_usage", return_value=(123, 456)):
                files, _logical, actual = directory_usage(root)
                _files, _logical, exclusive, shared = subtree_usage(root)
        self.assertEqual(files, 1)
        self.assertEqual(actual, 123)
        self.assertEqual((exclusive, shared), (123, 456))

    def test_file_usage_uses_btrfs_numbers(self):
        with tempfile.TemporaryDirectory(prefix="ww-usage-") as tmp:
            path = Path(tmp) / "a.bin"
            path.write_bytes(b"x" * 10)
            with patch("ww_manager.base.disk_usage._btrfs_usage", return_value=(7, 3)):
                files, logical, exclusive, shared = subtree_usage(path)
        self.assertEqual((files, logical, exclusive, shared), (1, 10, 7, 3))

    def test_file_usage_falls_back_to_blocks(self):
        with tempfile.TemporaryDirectory(prefix="ww-usage-") as tmp:
            path = Path(tmp) / "a.bin"
            path.write_bytes(b"x" * 10)
            with patch("ww_manager.base.disk_usage._btrfs_usage", return_value=None):
                _files, _logical, exclusive, shared = subtree_usage(path)
        self.assertGreaterEqual(exclusive, 0)
        self.assertEqual(shared, 0)

    def test_missing_path_is_empty(self):
        self.assertEqual(subtree_usage(Path("/nonexistent/ww-usage")), (0, 0, 0, 0))

    def test_btrfs_raw_output_parses_exclusive_and_shared(self):
        completed = subprocess.CompletedProcess(
            args=["btrfs"],
            returncode=0,
            stdout=("Total Exclusive Set shared Filename\n100 40 60 /tmp/cache\n"),
        )
        with (
            patch("ww_manager.base.disk_usage.shutil.which", return_value="/usr/bin/btrfs"),
            patch("ww_manager.base.disk_usage.subprocess.run", return_value=completed),
        ):
            self.assertEqual(_btrfs_usage(Path("/tmp/cache")), (40, 60))

    def test_btrfs_failure_returns_none(self):
        completed = subprocess.CompletedProcess(args=["btrfs"], returncode=1, stdout="", stderr="not btrfs")
        with (
            patch("ww_manager.base.disk_usage.shutil.which", return_value="/usr/bin/btrfs"),
            patch("ww_manager.base.disk_usage.subprocess.run", return_value=completed),
        ):
            self.assertIsNone(_btrfs_usage(Path("/tmp/cache")))

    def test_btrfs_missing_binary_returns_none(self):
        with patch("ww_manager.base.disk_usage.shutil.which", return_value=None):
            self.assertIsNone(_btrfs_usage(Path("/tmp/cache")))

    def test_human_size_switches_units(self):
        self.assertEqual(human_size(512), "512 B")
        self.assertEqual(human_size(2048), "2.00 KiB")
        self.assertEqual(human_size(5 * 1024**3), "5.00 GiB")


if __name__ == "__main__":
    unittest.main()
