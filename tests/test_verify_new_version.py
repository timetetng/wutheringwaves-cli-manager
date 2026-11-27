"""`verify_new_version`（`ww sync --new`）：增量更新应用后的校验与修复。

这条命令是 apply 的收尾：应用完补丁、退出游戏后再跑一遍，确认目录里确实是新
版本、把缺的坏的文件补回来，然后登记版本号。这里用本地小文件覆盖校验成功、
缺失、损坏、修复失败四种结果，下载与 URL 拼装用桩替换。
"""

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.base.paths import INDEX_FILE, LAUNCHER_CONFIG, VERSION_INFO
from ww_manager.incremental import _resource_rel_path
from ww_manager.incremental.engine import IncrementalManager

A = "Client/Content/HD/a.pak"
B = "Client/Content/HD/b.pak"
PATCH = "3.7.0_3.8.0_group_1.krpdiff"  # 补丁包本身，不在校验范围内（is_diff_resource）


def item(dest: str, payload: bytes) -> dict:
    return {"dest": dest, "size": len(payload), "md5": hashlib.md5(payload, usedforsecurity=False).hexdigest()}


class VerifyNewVersionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-verify-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.game = self.root / "game"
        self.game.mkdir()
        self.manager = IncrementalManager(self.game, "cn", {}, "http://127.0.0.1:1/")

        self.payloads = {A: b"alpha" * 100, B: b"beta" * 100}
        self.index = {
            "resource": [item(A, self.payloads[A])],
            "groupInfos": [{"dest": PATCH, "dstFiles": [item(B, self.payloads[B]), item(PATCH, b"patch")]}],
            "deleteFiles": [],
        }
        # 正常路径：索引留在缓存里（apply 成功后下载目录已删）
        self.manager.cache_dir.mkdir(parents=True, exist_ok=True)
        (self.manager.cache_dir / INDEX_FILE).write_text(json.dumps(self.index), encoding="utf-8")
        (self.manager.cache_dir / VERSION_INFO).write_text(
            json.dumps({"server": "cn", "to_version": "3.8.0"}), encoding="utf-8"
        )
        (self.game / LAUNCHER_CONFIG).write_text(json.dumps({"version": "3.7.0"}), encoding="utf-8")

        url = patch.object(IncrementalManager, "_build_resource_url", autospec=True, return_value="http://cdn/x")
        url.start()
        self.addCleanup(url.stop)
        # 默认禁止真实下载：需要修复的用例自己覆盖这个桩，否则测试会打到 CDN。
        offline = patch("ww_manager.incremental.engine.download_single_file", return_value=False)
        self.download = offline.start()
        self.addCleanup(offline.stop)

    def write_game_file(self, dest: str, payload: bytes) -> None:
        target = self.game / _resource_rel_path(dest)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)

    def game_file(self, dest: str) -> Path:
        return self.game / _resource_rel_path(dest)

    def index_payload(self, **overrides) -> dict:
        data = dict(self.index)
        data.update(overrides)
        (self.manager.cache_dir / INDEX_FILE).write_text(json.dumps(data), encoding="utf-8")
        return data

    def launcher_version(self) -> str:
        return json.loads((self.game / LAUNCHER_CONFIG).read_text(encoding="utf-8"))["version"]

    # --- 前置检查 ---

    def test_missing_index_is_reported(self):
        (self.manager.cache_dir / INDEX_FILE).unlink()
        with self.assertLogs("WW_Manager", level="ERROR") as logs:
            self.assertFalse(self.manager.verify_new_version())
        self.assertTrue(any("未找到增量更新的 indexFile.json" in line for line in logs.output))

    def test_corrupt_index_is_reported(self):
        (self.manager.cache_dir / INDEX_FILE).write_text("{oops", encoding="utf-8")
        with self.assertLogs("WW_Manager", level="ERROR") as logs:
            self.assertFalse(self.manager.verify_new_version())
        self.assertTrue(any("无法解析 indexFile.json" in line for line in logs.output))

    def test_index_with_only_patch_outputs_has_nothing_to_check(self):
        self.index_payload(resource=[], groupInfos=[{"dest": PATCH, "dstFiles": [item(PATCH, b"patch")]}])
        with self.assertLogs("WW_Manager", level="ERROR") as logs:
            self.assertFalse(self.manager.verify_new_version())
        self.assertTrue(any("没有可校验的新版本游戏文件" in line for line in logs.output))

    # --- 校验结果 ---

    def test_all_files_ok_registers_version(self):
        for dest, payload in self.payloads.items():
            self.write_game_file(dest, payload)
        self.assertTrue(self.manager.verify_new_version())
        self.assertEqual(self.launcher_version(), "3.8.0")

    def test_all_files_ok_also_cleans_obsolete_files(self):
        obsolete = self.game / _resource_rel_path("Client/Content/HD/old.pak")
        obsolete.parent.mkdir(parents=True, exist_ok=True)
        obsolete.write_bytes(b"stale")
        self.index_payload(deleteFiles=["Client/Content/HD/old.pak"])
        for dest, payload in self.payloads.items():
            self.write_game_file(dest, payload)
        self.assertTrue(self.manager.verify_new_version())
        self.assertFalse(obsolete.exists())

    def test_missing_file_is_repaired_by_download(self):
        self.write_game_file(A, self.payloads[A])  # 只缺 B

        def fake_download(url, dest, size, progress=None, expected_md5=None, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.payloads[B])
            return True

        with patch("ww_manager.incremental.engine.download_single_file", side_effect=fake_download) as download:
            self.assertTrue(self.manager.verify_new_version())
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.game_file(B).read_bytes(), self.payloads[B])
        self.assertEqual(self.launcher_version(), "3.8.0")

    def test_corrupt_file_is_repaired(self):
        self.write_game_file(A, b"broken")
        self.write_game_file(B, self.payloads[B])

        def fake_download(url, dest, size, progress=None, expected_md5=None, **kwargs):
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(self.payloads[A])
            return True

        with patch("ww_manager.incremental.engine.download_single_file", side_effect=fake_download):
            self.assertTrue(self.manager.verify_new_version())
        self.assertEqual(self.game_file(A).read_bytes(), self.payloads[A])

    def test_already_staged_repair_file_is_reused(self):
        self.write_game_file(B, self.payloads[B])
        staged = self.manager._get_repair_download_path(A)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(self.payloads[A])
        with patch("ww_manager.incremental.engine.download_single_file") as download:
            self.assertTrue(self.manager.verify_new_version())
        download.assert_not_called()
        self.assertEqual(self.game_file(A).read_bytes(), self.payloads[A])

    def test_failed_download_is_reported_and_version_not_registered(self):
        self.write_game_file(A, self.payloads[A])
        with patch("ww_manager.incremental.engine.download_single_file", return_value=False):
            self.assertFalse(self.manager.verify_new_version())
        self.assertEqual(self.launcher_version(), "3.7.0", "修复没完成就不该把版本号改成新版本")

    def test_missing_url_fails_that_file(self):
        self.write_game_file(A, self.payloads[A])
        with patch.object(IncrementalManager, "_build_resource_url", return_value=None):
            self.assertFalse(self.manager.verify_new_version())
        self.download.assert_not_called()

    def test_download_exception_is_contained(self):
        self.write_game_file(A, self.payloads[A])
        with patch("ww_manager.incremental.engine.download_single_file", side_effect=OSError("断网")):
            self.assertFalse(self.manager.verify_new_version())
        staged = self.manager._get_repair_download_path(B)
        self.assertFalse(staged.exists(), "失败后不留半截临时文件")

    # --- 索引来源 ---

    def test_download_dir_index_wins_over_cache(self):
        for dest, payload in self.payloads.items():
            self.write_game_file(dest, payload)
        self.manager.download_dir.mkdir(parents=True, exist_ok=True)
        download_index = dict(self.index, resource=[], groupInfos=[])  # 无可校验文件
        (self.manager.download_dir / INDEX_FILE).write_text(json.dumps(download_index), encoding="utf-8")
        self.assertFalse(self.manager.verify_new_version(), "下载目录里的索引优先于缓存")

    def test_version_falls_back_to_index_payload(self):
        for dest, payload in self.payloads.items():
            self.write_game_file(dest, payload)
        (self.manager.cache_dir / VERSION_INFO).unlink()
        self.index_payload(to_version="3.8.5")
        self.assertTrue(self.manager.verify_new_version())
        self.assertEqual(self.launcher_version(), "3.8.5")


if __name__ == "__main__":
    unittest.main()
