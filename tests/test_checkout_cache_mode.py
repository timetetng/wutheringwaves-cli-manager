"""国际服缓存策略的持久化：默认值、往返、损坏回退和非法值。"""

import tempfile
import unittest
from pathlib import Path

from ww_manager.base.errors import ConfigError
from ww_manager.base.paths import CHECKOUT_CACHE_MODE
from ww_manager.core import WGameManager


class CheckoutCacheModeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-cache-mode-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.manager = WGameManager(self.root, "cn")

    def test_round_trip_and_missing_default(self):
        self.assertIsNone(self.manager.checkout_cache_mode())
        self.manager.save_checkout_cache_mode("patch")
        self.assertEqual(self.manager.checkout_cache_mode(), "patch")
        path = self.root / CHECKOUT_CACHE_MODE
        self.assertEqual(path.read_text(encoding="utf-8").strip(), '{\n    "mode": "patch"\n}')

    def test_corrupt_file_falls_back_to_none_and_can_be_replaced(self):
        path = self.root / CHECKOUT_CACHE_MODE
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{", encoding="utf-8")
        self.assertIsNone(self.manager.checkout_cache_mode())
        self.manager.save_checkout_cache_mode("full")
        self.assertEqual(self.manager.checkout_cache_mode(), "full")

    def test_report_uses_actual_cache_files_and_free_space_delta(self):
        cache = self.root / ".ww_manager/diff_cache/global"
        cache.mkdir(parents=True)
        (cache / "a.pak").write_bytes(b"x" * 1024)
        (cache / "b.pak").write_bytes(b"y" * 2048)
        with self.assertLogs("WW_Manager", level="INFO") as logs:
            self.manager.report_checkout_cache_usage()
        output = "\n".join(logs.output)
        self.assertIn("缓存: 2 个文件", output)
        self.assertIn("占用逻辑空间", output)
        self.assertIn("（global", output)
        self.assertNotIn("非当前服缓存", output)
        self.assertNotIn("btrfs 独占空间", output)

    def test_invalid_mode_is_rejected(self):
        with self.assertRaises(ConfigError):
            self.manager.save_checkout_cache_mode("typo")


if __name__ == "__main__":
    unittest.main()
