"""用户级设置文件：目录选择、损坏配置的容错、写失败不抛出。"""

import json
import platform
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.base import appconfig


class ConfigDirTests(unittest.TestCase):
    def test_windows_uses_appdata_when_present(self):
        with (
            patch.object(platform, "system", return_value="Windows"),
            patch.dict("os.environ", {"APPDATA": "/tmp/AppData"}, clear=False),
        ):
            self.assertEqual(appconfig.get_config_dir(), Path("/tmp/AppData") / "ww_manager")

    def test_windows_falls_back_to_home_when_appdata_missing(self):
        with (
            patch.object(platform, "system", return_value="Windows"),
            patch.dict("os.environ", {}, clear=True),
            patch.object(Path, "home", return_value=Path("/home/someone")),
        ):
            self.assertEqual(appconfig.get_config_dir(), Path("/home/someone/AppData/Roaming/ww_manager"))

    def test_posix_uses_xdg_style_dir(self):
        with (
            patch.object(platform, "system", return_value="Linux"),
            patch.object(Path, "home", return_value=Path("/home/someone")),
        ):
            self.assertEqual(appconfig.get_config_dir(), Path("/home/someone/.config/ww_manager"))


class LoadSaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config_file = self.root / "nested" / "config.json"
        for patcher in (
            patch.object(appconfig, "CONFIG_DIR", self.config_file.parent),
            patch.object(appconfig, "CONFIG_FILE", self.config_file),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_missing_file_yields_empty_config(self):
        self.assertEqual(appconfig.load_app_config(), {})

    def test_broken_json_yields_empty_config(self):
        self.config_file.parent.mkdir(parents=True)
        self.config_file.write_text("{not json", encoding="utf-8")
        with self.assertLogs("WW_Manager", level="WARNING"):
            self.assertEqual(appconfig.load_app_config(), {})

    def test_roundtrip_creates_parent_directory(self):
        appconfig.save_app_config({"default_path": "/tmp/game", "latest_available_version": "2.5.0"})
        self.assertEqual(json.loads(self.config_file.read_text(encoding="utf-8"))["default_path"], "/tmp/game")
        self.assertEqual(appconfig.load_app_config()["latest_available_version"], "2.5.0")

    def test_write_failure_is_logged_not_raised(self):
        with patch.object(appconfig.tempfile, "NamedTemporaryFile", side_effect=OSError("只读文件系统")):
            with self.assertLogs("WW_Manager", level="ERROR"):
                appconfig.save_app_config({"x": 1})

    def test_failed_write_keeps_previous_config_readable(self):
        appconfig.save_app_config({"default_path": "/tmp/game"})
        with patch.object(appconfig.tempfile, "NamedTemporaryFile", side_effect=OSError("磁盘满")):
            appconfig.save_app_config({"default_path": "/tmp/other"})
        # 原子替换：写失败时旧文件原封不动，而不是半截 JSON 或空文件。
        self.assertEqual(appconfig.load_app_config(), {"default_path": "/tmp/game"})

    def test_update_merges_instead_of_overwriting(self):
        """后台线程写版本号、主线程写 default_path，两边都不该把对方覆盖掉。"""
        appconfig.save_app_config({"latest_available_version": "9.9.9"})
        appconfig.update_app_config(default_path="/games/ww")
        self.assertEqual(
            appconfig.load_app_config(),
            {"latest_available_version": "9.9.9", "default_path": "/games/ww"},
        )

    def test_update_removes_key_with_none(self):
        appconfig.save_app_config({"latest_available_version": "9.9.9", "default_path": "/games/ww"})
        appconfig.update_app_config(latest_available_version=None)
        self.assertEqual(appconfig.load_app_config(), {"default_path": "/games/ww"})

    def test_update_removes_listed_keys(self):
        appconfig.save_app_config({"a": 1, "b": 2, "c": 3})
        appconfig.update_app_config(remove=("a", "missing"), c=4)
        self.assertEqual(appconfig.load_app_config(), {"b": 2, "c": 4})


if __name__ == "__main__":
    unittest.main()
