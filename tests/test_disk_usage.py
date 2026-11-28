"""缓存目录统计：逻辑大小、分配块回退与 btrfs 独占大小解析。"""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.base.disk_usage import _btrfs_exclusive_size, directory_usage


class DirectoryUsageTests(unittest.TestCase):
    def test_counts_files_and_logical_bytes(self):
        with tempfile.TemporaryDirectory(prefix="ww-usage-") as tmp:
            root = Path(tmp)
            (root / "a").write_bytes(b"x" * 10)
            (root / "b").write_bytes(b"y" * 20)
            with patch("ww_manager.base.disk_usage._btrfs_exclusive_size", return_value=None):
                files, logical, actual = directory_usage(root)
        self.assertEqual(files, 2)
        self.assertEqual(logical, 30)
        self.assertGreaterEqual(actual, 0)

    def test_prefers_btrfs_exclusive_size(self):
        with tempfile.TemporaryDirectory(prefix="ww-usage-") as tmp:
            root = Path(tmp)
            (root / "a").write_bytes(b"x")
            with patch("ww_manager.base.disk_usage._btrfs_exclusive_size", return_value=123):
                files, _logical, actual = directory_usage(root)
        self.assertEqual(files, 1)
        self.assertEqual(actual, 123)

    def test_btrfs_raw_output_parses_exclusive_column(self):
        completed = subprocess.CompletedProcess(
            args=["btrfs"],
            returncode=0,
            stdout=("Total Exclusive Set shared Filename\n100 40 60 /tmp/cache\n"),
        )
        with (
            patch("ww_manager.base.disk_usage.shutil.which", return_value="/usr/bin/btrfs"),
            patch("ww_manager.base.disk_usage.subprocess.run", return_value=completed),
        ):
            self.assertEqual(_btrfs_exclusive_size(Path("/tmp/cache")), 40)

    def test_btrfs_failure_returns_none(self):
        completed = subprocess.CompletedProcess(args=["btrfs"], returncode=1, stdout="", stderr="not btrfs")
        with (
            patch("ww_manager.base.disk_usage.shutil.which", return_value="/usr/bin/btrfs"),
            patch("ww_manager.base.disk_usage.subprocess.run", return_value=completed),
        ):
            self.assertIsNone(_btrfs_exclusive_size(Path("/tmp/cache")))


if __name__ == "__main__":
    unittest.main()
