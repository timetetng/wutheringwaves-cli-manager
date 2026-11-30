"""摘要缓存的命中条件、写入路径与失效行为（临时目录，不访问网络）。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.game.hashes import MD5Cache


class MD5CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cache_file = self.root / ".ww_manager" / "md5_cache.json"
        self.file = self.root / "Client/Content/a.pak"
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"payload")

    def make_cache(self) -> MD5Cache:
        return MD5Cache(self.cache_file, self.root)

    def test_missing_file_has_no_digest(self):
        self.assertIsNone(self.make_cache().get(self.root / "nope.pak"))

    def test_first_read_computes_and_second_read_hits_cache(self):
        cache = self.make_cache()
        first = cache.get(self.file)
        self.assertIsNotNone(first)
        with patch.object(MD5Cache, "_calculate_md5", side_effect=AssertionError("不该重算")):
            self.assertEqual(cache.get(self.file), first)

    def test_touching_the_file_invalidates_the_entry(self):
        cache = self.make_cache()
        first = cache.get(self.file)
        self.file.write_bytes(b"payload-changed")
        self.assertNotEqual(cache.get(self.file), first)

    def test_progress_callback_is_forwarded(self):
        seen: list = []
        self.make_cache().get(self.file, on_bytes=seen.append)
        self.assertEqual(sum(seen), len(b"payload"))

    def test_set_records_known_digest_without_reading(self):
        cache = self.make_cache()
        cache.set(self.file, "ABCDEF")
        with patch.object(MD5Cache, "_calculate_md5", side_effect=AssertionError("不该重算")):
            self.assertEqual(cache.get(self.file), "abcdef")
        self.assertTrue(cache._updated)

    def test_set_on_missing_file_is_ignored(self):
        cache = self.make_cache()
        cache.set(self.root / "gone.pak", "abc")
        self.assertFalse(cache._updated)

    def test_file_outside_root_is_keyed_by_name(self):
        outside = self.root.parent / "outside.pak"
        outside.write_bytes(b"x")
        self.addCleanup(outside.unlink, missing_ok=True)
        cache = self.make_cache()
        self.assertIsNotNone(cache.get(outside))
        self.assertIn("outside.pak", cache.cache)

    def test_clear_forgets_entry(self):
        cache = self.make_cache()
        cache.get(self.file)
        cache.clear(self.file)
        self.assertNotIn("Client/Content/a.pak", cache.cache)

    def test_clear_on_foreign_path_is_harmless(self):
        cache = self.make_cache()
        cache.clear(self.root.parent / "elsewhere.pak")

    def test_drop_subtree_removes_prefix_entries_only(self):
        cache = self.make_cache()
        cache.cache["Client/Content/HD/a.pak"] = {"md5": "x"}
        cache.cache["Client/Content/HD/sub/b.pak"] = {"md5": "x"}
        cache.cache["Client/Content/HDR/c.pak"] = {"md5": "x"}

        dropped = cache.drop_where(lambda key: key == "Client/Content/HD" or key.startswith("Client/Content/HD/"))

        self.assertEqual(dropped, 2)
        self.assertNotIn("Client/Content/HD/a.pak", cache.cache)
        self.assertIn("Client/Content/HDR/c.pak", cache.cache)
        cache.save()
        self.assertIn("HDR", self.cache_file.read_text(encoding="utf-8"))

    def test_drop_where_without_match_keeps_cache_unchanged(self):
        cache = self.make_cache()
        cache.cache["Client/Content/HD/a.pak"] = {"md5": "x"}

        self.assertEqual(cache.drop_where(lambda key: key.startswith("nope")), 0)

        self.assertIn("Client/Content/HD/a.pak", cache.cache)

    def test_save_writes_only_when_updated(self):
        cache = self.make_cache()
        cache.save()
        self.assertFalse(self.cache_file.exists())
        cache.get(self.file)
        cache.save()
        self.assertIn("a.pak", self.cache_file.read_text(encoding="utf-8"))

    def test_save_failure_is_logged(self):
        cache = self.make_cache()
        cache.get(self.file)
        with patch("builtins.open", side_effect=OSError("只读")), self.assertLogs("WW_Manager", level="ERROR"):
            cache.save()

    def test_corrupt_cache_file_starts_empty(self):
        self.cache_file.parent.mkdir(parents=True)
        self.cache_file.write_text("{oops", encoding="utf-8")
        self.assertEqual(self.make_cache().cache, {})

    def test_non_dict_cache_content_starts_empty(self):
        self.cache_file.parent.mkdir(parents=True)
        self.cache_file.write_text("[1, 2, 3]", encoding="utf-8")
        self.assertEqual(self.make_cache().cache, {})

    def test_unreadable_file_yields_none(self):
        cache = self.make_cache()
        with (
            patch("ww_manager.game.hashes.safe_file_md5", return_value=None),
            self.assertLogs("WW_Manager", level="ERROR"),
        ):
            self.assertIsNone(cache.get(self.file))


if __name__ == "__main__":
    unittest.main()
