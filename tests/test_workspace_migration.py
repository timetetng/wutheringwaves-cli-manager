"""托管文件布局迁移：旧版散在游戏根目录的文件搬进 .ww_manager/。

迁移的约束（对应 layout.LEGACY_PATHS 与 workspace.Workspace.migrate）：
1. 只搬本工具写过的文件，游戏原生 launcherDownloadConfig.json 一律不动；
2. 目标已存在时保留目标、跳过源，不覆盖也不删除；
3. 幂等，重复构造管理器不产生额外副作用；
4. 旧目录只有在搬空后才删除；
5. 旧路径若是软链接则跳过，避免把目录外的东西搬进来或写出去。
"""

import json
import tempfile
import unittest
from pathlib import Path

from ww_manager.base.paths import (
    CACHE_DIR,
    INCREMENTAL_DIR,
    MD5_CACHE,
    SERVER_DIFF_CACHE_DIR,
    STATE,
    TIERS_DIR,
    md5_cache_for_tier,
)
from ww_manager.core import WGameManager


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-migrate-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.write("launcherDownloadConfig.json", json.dumps({"appId": "10003", "bundles": {}}))

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def read(self, relative):
        return json.loads((self.root / relative).read_text(encoding="utf-8"))

    def test_legacy_files_move_into_tool_dir(self):
        self.write("wwm_resource_state.json", json.dumps({"active_tier": "uhd", "versions": {"common": "3.8.0"}}))
        self.write("wwm_md5_cache.json", "{}")
        self.write("wwm_md5_cache_resource_hd.json", "{}")
        self.write("wwm_server_diff_cache/manifest.json", json.dumps({"version": 1}))
        self.write(".ww_manager_cache/packs/plan.json", json.dumps({"schema": 1}))
        self.write(".incremental_download/packs/common/indexFile.json", "{}")

        manager = WGameManager(self.root, "cn")

        # 根目录只剩游戏原生配置和工具目录
        leftovers = sorted(p.name for p in self.root.iterdir())
        self.assertEqual(leftovers, [".ww_manager", "launcherDownloadConfig.json"])

        self.assertEqual(self.read(STATE)["active_tier"], "uhd")
        self.assertEqual(manager.current_resource_tier(), "uhd")
        for relative in (
            MD5_CACHE,
            md5_cache_for_tier("hd"),
            f"{SERVER_DIFF_CACHE_DIR}/manifest.json",
            f"{CACHE_DIR}/packs/plan.json",
            f"{INCREMENTAL_DIR}/packs/common/indexFile.json",
        ):
            with self.subTest(relative=relative):
                self.assertTrue((self.root / relative).is_file(), relative)

    def test_official_pack_markers_are_not_moved(self):
        marker = self.write("launcherDownloadConfig/uhd.json", json.dumps({"packName": "uhd", "version": "3.8.0"}))

        WGameManager(self.root, "cn")

        self.assertTrue(marker.is_file())
        self.assertFalse((self.root / TIERS_DIR / "uhd.json").exists())

    def test_existing_target_wins_and_source_is_kept(self):
        self.write(STATE, json.dumps({"active_tier": "hd", "versions": {}}))
        self.write("wwm_resource_state.json", json.dumps({"active_tier": "sd", "versions": {}}))

        WGameManager(self.root, "cn")

        self.assertEqual(self.read(STATE)["active_tier"], "hd")  # 目标不被覆盖
        self.assertTrue((self.root / "wwm_resource_state.json").exists())  # 源保留，不删用户数据

    def test_migration_is_idempotent(self):
        self.write("wwm_resource_state.json", json.dumps({"active_tier": "sd", "versions": {}}))
        WGameManager(self.root, "cn")
        before = (self.root / STATE).read_text(encoding="utf-8")
        WGameManager(self.root, "cn")
        self.assertEqual((self.root / STATE).read_text(encoding="utf-8"), before)

    def test_symlinked_legacy_source_is_skipped(self):
        outside = Path(tempfile.mkdtemp(prefix="ww-outside-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        victim = outside / "state.json"
        victim.write_text(json.dumps({"active_tier": "uhd"}), encoding="utf-8")
        (self.root / "wwm_resource_state.json").symlink_to(victim)

        WGameManager(self.root, "cn")

        self.assertTrue((self.root / "wwm_resource_state.json").is_symlink())  # 没被搬走
        self.assertFalse((self.root / STATE).exists())
        self.assertEqual(json.loads(victim.read_text(encoding="utf-8"))["active_tier"], "uhd")  # 目录外文件未受影响

    def test_symlinked_legacy_dir_does_not_break_startup(self):
        """遗留目录是指向别处的软链接时只跳过它，不能让管理器初始化整体失败。"""
        outside = Path(tempfile.mkdtemp(prefix="ww-outside-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(outside, ignore_errors=True))
        (self.root / "launcherDownloadConfig").symlink_to(outside, target_is_directory=True)

        WGameManager(self.root, "cn")

        self.assertTrue((self.root / "launcherDownloadConfig").is_symlink())
        self.assertTrue(outside.is_dir())

    def test_non_empty_legacy_dir_is_kept(self):
        self.write("launcherDownloadConfig/uhd.json", json.dumps({"packName": "uhd"}))
        self.write("launcherDownloadConfig/user-note.txt", "自己放的文件")

        WGameManager(self.root, "cn")

        self.assertTrue((self.root / "launcherDownloadConfig/user-note.txt").is_file())
        self.assertTrue((self.root / "launcherDownloadConfig/uhd.json").is_file())


if __name__ == "__main__":
    unittest.main()
