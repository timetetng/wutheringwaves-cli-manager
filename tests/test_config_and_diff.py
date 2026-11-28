"""两处纯判断：版本号解析（决定差异缓存要不要重置）与两服文件集对比。"""

import unittest

from ww_manager.config import parse_major_minor
from ww_manager.game.manifests import compute_diff_sets


class ParseMajorMinorTests(unittest.TestCase):
    def test_normal_versions(self):
        self.assertEqual(parse_major_minor("3.6.0"), (3, 6))
        self.assertEqual(parse_major_minor("3.4"), (3, 4))
        self.assertEqual(parse_major_minor("  3.5.1  "), (3, 5))

    def test_unparsable_versions(self):
        for raw in ("", None, "3", "abc", "3.x", "v3.5"):
            self.assertIsNone(parse_major_minor(raw), msg=raw)

    def test_patch_level_is_ignored(self):
        self.assertEqual(parse_major_minor("3.6.0"), parse_major_minor("3.6.9"))


class ComputeDiffSetsTests(unittest.TestCase):
    def test_partition_of_two_manifests(self):
        src = [
            {"dest": "Client/shared.pak", "md5": "a"},
            {"dest": "Client/changed.pak", "md5": "b"},
            {"dest": "Client/cn-only.pak", "md5": "c"},
        ]
        dst = [
            {"dest": "Client/shared.pak", "md5": "a"},
            {"dest": "Client/changed.pak", "md5": "b2"},
            {"dest": "Client/bili-only.pak", "md5": "d"},
        ]
        same, diff_or_new, only_src = compute_diff_sets(src, dst)
        self.assertEqual(same, ["Client/shared.pak"])
        self.assertEqual(sorted(diff_or_new), ["Client/bili-only.pak", "Client/changed.pak"])
        self.assertEqual(only_src, ["Client/cn-only.pak"])

    def test_order_is_deterministic(self):
        """集合遍历顺序不能漏进结果：日志与排队顺序要能对照两次运行。"""
        src = [{"dest": f"Client/{name}.pak", "md5": "a"} for name in ("c", "a", "b")]
        dst = [{"dest": f"Client/{name}.pak", "md5": "a"} for name in ("b", "a", "c")]
        expected = compute_diff_sets(src, dst)
        for _ in range(5):
            self.assertEqual(compute_diff_sets(src, dst), expected)

    def test_empty_manifests(self):
        self.assertEqual(compute_diff_sets([], []), ([], [], []))

    def test_everything_only_in_source(self):
        same, diff_or_new, only_src = compute_diff_sets([{"dest": "a", "md5": "1"}], [])
        self.assertEqual((same, diff_or_new, only_src), ([], [], ["a"]))


if __name__ == "__main__":
    unittest.main()
