"""游戏目录受限视图：越界拒绝、软链接拒绝、原子写入与损坏 JSON 的报错。"""

import os
import tempfile
import unittest
from pathlib import Path

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.base.fs import Workspace, reflink_or_copy
from ww_manager.base.paths import game_path, resource_rel_path


class ReflinkGuardTests(unittest.TestCase):
    def test_same_source_and_target_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "same"
            path.write_bytes(b"data")
            with self.assertRaises(ValueError):
                reflink_or_copy(path, path)
            self.assertEqual(path.read_bytes(), b"data")


class WorkspacePathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = Workspace(self.root)

    def test_relative_path_is_joined_under_root(self):
        self.assertEqual(self.workspace.path("Client/Content/a.pak"), self.root.resolve() / "Client/Content/a.pak")

    def test_outside_paths_are_rejected(self):
        for dest in ("../escape", "Client/../../escape", "C:/Windows/system32", ""):
            with self.assertRaises(ConfigError, msg=dest):
                self.workspace.path(dest)

    def test_symlink_on_any_level_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "linked").symlink_to(outside)
        with self.assertRaises(ConfigError) as caught:
            self.workspace.path("linked/file.json")
        self.assertIn("软链接", str(caught.exception))


class WorkspaceJsonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = Workspace(self.root)

    def test_missing_file_reads_as_none(self):
        self.assertIsNone(self.workspace.read_json(".ww_manager/state.json"))

    def test_roundtrip_writes_nested_directories(self):
        self.workspace.write_json(".ww_manager/state.json", {"tier": "hd", "n": 1})
        self.assertEqual(self.workspace.read_json(".ww_manager/state.json"), {"tier": "hd", "n": 1})

    def test_corrupt_json_raises_config_error(self):
        target = self.root / ".ww_manager" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ConfigError):
            self.workspace.read_json(".ww_manager/state.json")

    def test_unreadable_json_raises_config_error(self):
        target = self.root / ".ww_manager" / "state.json"
        target.parent.mkdir(parents=True)
        target.write_text("{}", encoding="utf-8")
        target.chmod(0o000)
        self.addCleanup(target.chmod, 0o644)
        if os.access(target, os.R_OK):
            # root 和部分文件系统忽略权限位，构造不出不可读文件。
            self.skipTest("当前用户或文件系统忽略 chmod 000")
        with self.assertRaises(ConfigError):
            self.workspace.read_json(".ww_manager/state.json")

    def test_write_failure_keeps_old_file(self):
        self.workspace.write_json(".ww_manager/state.json", {"keep": True})
        # 用目录占住目标路径，replace 必然失败。
        target = self.root / ".ww_manager" / "state.json"
        target.unlink()
        target.mkdir()
        with self.assertRaises(ConfigError):
            self.workspace.write_json(".ww_manager/state.json", {"new": True})
        self.assertEqual(list(target.iterdir()), [])

    def test_non_ascii_is_written_readably(self):
        self.workspace.write_json(".ww_manager/state.json", {"tier": "高清"})
        raw = (self.root / ".ww_manager" / "state.json").read_text(encoding="utf-8")
        self.assertIn("高清", raw)

    def test_boolean_and_list_payloads_are_preserved(self):
        self.workspace.write_json(".ww_manager/a.json", {"ok": True, "items": [1, 2]})
        self.assertEqual(self.workspace.read_json(".ww_manager/a.json"), {"ok": True, "items": [1, 2]})


class ResourceRelPathTests(unittest.TestCase):
    """清单路径规范化：绝对路径报错。"""

    def test_absolute_paths_are_rejected(self):
        for dest in ("/etc/passwd", "//server/share/x", "\\windows\\system32"):
            with self.assertRaises(IncrementalError, msg=dest):
                resource_rel_path(dest)

    def test_traversal_and_drive_letters_are_rejected(self):
        for dest in ("../escape", "Client/../../escape", "C:/Windows/system32", ""):
            with self.assertRaises(IncrementalError, msg=dest):
                resource_rel_path(dest)

    def test_normal_manifest_path_is_kept(self):
        self.assertEqual(resource_rel_path("Client/Content/HD/data.pak").as_posix(), "Client/Content/HD/data.pak")


class GamePathTests(unittest.TestCase):
    """清单路径落到游戏目录：跑出根目录的软链接必须拒绝。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "game"
        self.root.mkdir()
        self.outside = Path(self.tmp.name) / "outside"
        self.outside.mkdir()

    def test_plain_manifest_path_stays_under_root(self):
        path = game_path(self.root, "Client/Content/HD/data.pak")

        self.assertEqual(path, self.root.resolve() / "Client/Content/HD/data.pak")

    def test_symlink_inside_game_dir_is_allowed(self):
        (self.root / "Client").mkdir()
        (self.root / "Paks").mkdir()
        (self.root / "Client" / "Content").symlink_to(self.root / "Paks")

        path = game_path(self.root, "Client/Content/data.pak")

        self.assertEqual(path, self.root.resolve() / "Client/Content/data.pak")

    def test_symlink_escaping_game_dir_is_rejected(self):
        (self.root / "Client").symlink_to(self.outside)

        with self.assertRaises(ConfigError):
            game_path(self.root, "Client/Content/data.pak")

    def test_traversal_is_rejected_before_touching_disk(self):
        with self.assertRaises(IncrementalError):
            game_path(self.root, "../outside/data.pak")


if __name__ == "__main__":
    unittest.main()
