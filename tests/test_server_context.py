"""切服上下文要同时吃老 schema（default）和 3.8 新 schema（resourcePacks）。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.core import WGameManager
from ww_manager.game.servers import pick_cdn_node

CDN = "https://cdn.example/"
INDEX_PATH = "launcher/game/G152/10003/x/common/indexFile.json"

NEW_SCHEMA = {
    "cdnList": [
        {"K1": 1, "K2": 1, "P": 5, "url": "https://slow.example/"},
        {"K1": 1, "K2": 1, "P": 9, "url": CDN},
        {"K1": 0, "K2": 1, "P": 99, "url": "https://closed.example/"},
    ],
    "resourcePacks": {
        "common": {
            "version": "3.8.0",
            "baseUrl": "launcher/game/G152/10003/x/zip/",
            "indexFile": INDEX_PATH,
            "patchConfig": [],
        }
    },
    "bundles": {},
}

LEGACY = {
    "default": {
        "version": "3.7.1",
        "cdnList": [{"K1": 1, "K2": 1, "P": 9, "url": CDN}],
        "baseUrl": "launcher/game/G152/10003/3.7.1/abc/",
        "config": {"indexFile": INDEX_PATH},
    }
}

MANIFEST = {"resource": [{"dest": "Client/Content/Paks/pakchunk0.pak", "md5": "0" * 32, "size": 1}]}


class ServerContextTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _fetch(self, index):
        def fake(url, *_args, **_kwargs):
            # 只让 P=9 的 CDN 返回有效清单，避免并发竞速的完成顺序让断言抖动。
            return MANIFEST if INDEX_PATH in url and CDN in url else index

        mgr = WGameManager(Path(self.tmp.name), "cn")
        with patch.object(WGameManager, "_http_get_json", side_effect=fake):
            return mgr._fetch_server_context("cn")

    def test_new_schema_context(self):
        ctx = self._fetch(NEW_SCHEMA)
        self.assertEqual(ctx["version"], "3.8.0")
        self.assertEqual(ctx["cdn"], CDN)
        self.assertEqual(ctx["res_base"], "launcher/game/G152/10003/x/zip")
        self.assertEqual(len(ctx["resource"]), 1)

    def test_legacy_schema_context(self):
        ctx = self._fetch(LEGACY)
        self.assertEqual(ctx["version"], "3.7.1")
        self.assertEqual(ctx["res_base"], "launcher/game/G152/10003/3.7.1/abc")

    def test_index_file_is_normalized_once(self):
        mgr = WGameManager(Path(self.tmp.name), "cn")
        with patch.object(WGameManager, "_http_get_json", return_value=NEW_SCHEMA):
            self.assertEqual(mgr.launcher_info["default"]["version"], "3.8.0")


if __name__ == "__main__":
    unittest.main()


class PickCdnNodeTests(unittest.TestCase):
    """节点字段缺失时不能抛 KeyError：官方配置随时可能加/少字段。"""

    def test_highest_priority_wins(self):
        info = {
            "default": {
                "cdnList": [
                    {"K1": 1, "K2": 1, "P": 1, "url": "https://low.example/"},
                    {"K1": 1, "K2": 1, "P": "7", "url": "https://high.example/"},
                ]
            }
        }
        self.assertEqual(pick_cdn_node(info), "https://high.example/")

    def test_node_without_priority_is_treated_as_zero(self):
        info = {"default": {"cdnList": [{"K1": 1, "K2": 1, "url": "https://plain.example/"}]}}
        self.assertEqual(pick_cdn_node(info), "https://plain.example/")

    def test_node_without_url_is_skipped(self):
        info = {
            "default": {
                "cdnList": [
                    {"K1": 1, "K2": 1, "P": 9},
                    {"K1": 1, "K2": 1, "P": 1, "url": "https://ok.example/"},
                ]
            }
        }
        self.assertEqual(pick_cdn_node(info), "https://ok.example/")

    def test_no_usable_node(self):
        self.assertIsNone(pick_cdn_node({"default": {"cdnList": [{"K1": 0, "K2": 0, "P": 1}]}}))
        self.assertIsNone(pick_cdn_node({}))
