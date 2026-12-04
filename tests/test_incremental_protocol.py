"""增量索引协议的纯函数测试：不需要起管理器，也不需要网络。"""

import unittest

from ww_manager.incremental.protocol import (
    build_index_url,
    build_krpdiff_url,
    group_size,
    join_resource_url,
    merge_patch_configs,
    pick_patch,
    resource_base_for_item,
)

CDN = "https://cdn.example.com"


class MergePatchConfigsTests(unittest.TestCase):
    def test_default_only(self):
        configs = merge_patch_configs({}, {"patchConfig": [{"version": "2.0.0"}]})
        self.assertEqual([p["version"] for p in configs], ["2.0.0"])

    def test_predownload_wins_on_same_version(self):
        prepared = {"patchConfig": [{"version": "3.8.0", "baseUrl": "pre"}]}
        default = {"patchConfig": [{"version": "3.8.0", "baseUrl": "def"}, {"version": "3.7.0"}]}
        configs = merge_patch_configs(prepared, default)
        self.assertEqual([(p["version"], p.get("baseUrl")) for p in configs], [("3.8.0", "pre"), ("3.7.0", None)])

    def test_null_predownload_is_not_a_crash(self):
        # 真实 3.8 渠道把 predownload 写成显式 null。
        self.assertEqual(merge_patch_configs({"predownload": None}, {}), [])


class PickPatchTests(unittest.TestCase):
    def test_exact_version(self):
        configs = [{"version": "3.7.0"}, {"version": "3.8.0"}]
        self.assertEqual(pick_patch(configs, "3.8.0"), {"version": "3.8.0"})

    def test_no_local_version_means_no_guess(self):
        self.assertIsNone(pick_patch([{"version": "3.8.0"}], None))

    def test_unknown_version_returns_none(self):
        self.assertIsNone(pick_patch([{"version": "3.8.0"}], "3.9.0"))


class UrlTests(unittest.TestCase):
    def test_index_url_strips_leading_slash(self):
        self.assertEqual(build_index_url(CDN, {"indexFile": "/3.8/index.json"}), f"{CDN}/3.8/index.json")

    def test_index_url_missing_field(self):
        self.assertIsNone(build_index_url(CDN, {}))

    def test_krpdiff_prefers_patch_base(self):
        url = build_krpdiff_url(
            CDN, "a/b.krpdiff", patch_info={"baseUrl": "/p/3.8/resources"}, default_base_url="3.8/zip"
        )
        self.assertEqual(url, f"{CDN}/p/3.8/resources/a/b.krpdiff")

    def test_krpdiff_falls_back_to_default_base(self):
        url = build_krpdiff_url(CDN, "x.krpdiff", patch_info=None, default_base_url="/3.8/zip/")
        self.assertEqual(url, f"{CDN}/3.8/zip/x.krpdiff")

    def test_krpdiff_falls_back_to_resources(self):
        url = build_krpdiff_url(CDN, "x.krpdiff", patch_info={}, default_base_url="")
        self.assertEqual(url, f"{CDN}/resources/x.krpdiff")

    def test_krpdiff_keeps_slash_escapes_spaces(self):
        url = build_krpdiff_url(CDN, "a b/c.krpdiff", patch_info={}, default_base_url="")
        self.assertEqual(url, f"{CDN}/resources/a%20b/c.krpdiff")

    def test_resource_url_quote(self):
        self.assertEqual(
            join_resource_url(CDN, "3.8/zip", "Client/Content/Paks/a b.pak"),
            f"{CDN}/3.8/zip/Client/Content/Paks/a%20b.pak",
        )


class GroupSizeTests(unittest.TestCase):
    def test_explicit_size_wins(self):
        self.assertEqual(group_size({"size": 10, "dstFiles": [{"size": 99}]}), 10)

    def test_sums_dst_then_src(self):
        self.assertEqual(group_size({"dstFiles": [{"size": 3}, {"size": 4}], "srcFiles": [{"size": 100}]}), 7)

    def test_empty_group_is_zero(self):
        self.assertEqual(group_size({}), 0)


class ResourceBaseTests(unittest.TestCase):
    def test_item_from_folder_wins(self):
        self.assertEqual(resource_base_for_item({"fromFolder": "a/b/"}, "fallback"), "a/b")

    def test_fallback_used_when_item_has_none(self):
        self.assertEqual(resource_base_for_item({}, "/c/d/"), "/c/d")

    def test_nothing_available(self):
        self.assertIsNone(resource_base_for_item({}, None))


if __name__ == "__main__":
    unittest.main()
