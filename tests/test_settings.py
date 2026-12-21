"""用户级设置的读取优先级、校验与写入：环境变量、配置文件、默认值三级回退。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.base import appconfig, settings
from ww_manager.base.errors import ConfigError
from ww_manager.base.settings import Option


class SettingsTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-settings-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_file = self.root / "config.json"
        for patcher in (
            patch.object(appconfig, "CONFIG_DIR", self.root),
            patch.object(appconfig, "CONFIG_FILE", self.config_file),
            patch.object(settings, "CONFIG_FILE", self.config_file),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        settings._file_cache = None
        self.addCleanup(setattr, settings, "_file_cache", None)
        saved = {opt.env: os.environ.pop(opt.env) for opt in settings.OPTIONS if opt.env and opt.env in os.environ}
        self.addCleanup(os.environ.update, saved)

    def write_config(self, data: dict) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(json.dumps(data), encoding="utf-8")

    def read_config(self) -> dict:
        return json.loads(self.config_file.read_text(encoding="utf-8"))


class DefaultsTests(SettingsTestBase):
    def test_unconfigured_key_uses_declared_default(self):
        self.assertEqual(settings.get("download.segments"), 16)
        self.assertEqual(settings.source("download.segments"), "default")
        self.assertTrue(settings.get("remind.desktop"))

    def test_keys_follow_declaration_order(self):
        self.assertEqual(settings.keys(), tuple(opt.key for opt in settings.OPTIONS))

    def test_rows_cover_every_declared_key(self):
        rows = settings.rows()
        self.assertEqual([opt.key for opt, _value, _source in rows], list(settings.keys()))

    def test_unknown_key_is_rejected(self):
        for call in (
            lambda: settings.get("nope"),
            lambda: settings.option("nope"),
            lambda: settings.set_value("nope", "1"),
            lambda: settings.unset_value("nope"),
            lambda: settings.source("nope"),
        ):
            with self.subTest(call=call):
                with self.assertRaises(ConfigError):
                    call()


class PriorityTests(SettingsTestBase):
    def test_config_file_overrides_default(self):
        self.write_config({"download": {"segments": 8}})
        self.assertEqual(settings.get("download.segments"), 8)
        self.assertEqual(settings.source("download.segments"), "config")

    def test_env_overrides_config_file(self):
        self.write_config({"download": {"segments": 8}})
        os.environ["WW_DL_SEGMENTS"] = "4"
        self.assertEqual(settings.get("download.segments"), 4)
        self.assertEqual(settings.source("download.segments"), "env")

    def test_env_scale_multiplies_the_unit(self):
        os.environ["WW_DL_STALL_RATE_KB"] = "16"
        self.assertEqual(settings.get("download.stall_rate"), 16 * 1024)

    def test_invalid_env_value_warns_and_falls_back(self):
        self.write_config({"download": {"segments": 8}})
        os.environ["WW_DL_SEGMENTS"] = "many"
        with self.assertLogs("WW_Manager", level="WARNING"):
            self.assertEqual(settings.get("download.segments"), 8)

    def test_out_of_range_env_value_warns_and_falls_back(self):
        os.environ["WW_DL_SEGMENTS"] = "999"
        with self.assertLogs("WW_Manager", level="WARNING"):
            self.assertEqual(settings.get("download.segments"), 16)

    def test_invalid_config_value_warns_and_uses_default(self):
        self.write_config({"download": {"segments": 999}, "lang": "fr"})
        with self.assertLogs("WW_Manager", level="WARNING"):
            self.assertEqual(settings.get("download.segments"), 16)
            self.assertEqual(settings.get("lang"), "zh")

    def test_file_value_is_reread_after_change(self):
        self.write_config({"download": {"segments": 8}})
        self.assertEqual(settings.get("download.segments"), 8)
        self.write_config({"download": {"segments": 12}})
        self.assertEqual(settings.get("download.segments"), 12)


class WriteTests(SettingsTestBase):
    def test_set_value_writes_parsed_value_and_is_read_back(self):
        self.assertEqual(settings.set_value("download.workers", "12"), 12)
        self.assertEqual(self.read_config(), {"download": {"workers": 12}})
        self.assertEqual(settings.get("download.workers"), 12)
        self.assertEqual(settings.source("download.workers"), "config")

    def test_size_suffix_is_parsed(self):
        self.assertEqual(settings.set_value("download.segment_threshold", "64M"), 64 * 1024 * 1024)
        self.assertEqual(self.read_config(), {"download": {"segment_threshold": 64 * 1024 * 1024}})

    def test_out_of_range_value_is_rejected_without_writing(self):
        for raw in ("0", "999"):
            with self.subTest(raw=raw):
                with self.assertRaises(ConfigError):
                    settings.set_value("download.workers", raw)
        self.assertFalse(self.config_file.exists())

    def test_enum_value_is_checked(self):
        with self.assertRaises(ConfigError):
            settings.set_value("lang", "fr")
        self.assertFalse(self.config_file.exists())

    def test_float_value_accepts_string(self):
        self.assertEqual(settings.set_value("http.timeout", "12.5"), 12.5)

    def test_undeclared_keys_are_kept(self):
        self.write_config({"foo": {"bar": 1}, "download": {"workers": 12}})
        settings.set_value("download.segments", 4)
        self.assertEqual(self.read_config(), {"foo": {"bar": 1}, "download": {"workers": 12, "segments": 4}})

    def test_unset_removes_key_and_empty_parent(self):
        settings.set_value("download.workers", 12)
        settings.unset_value("download.workers")
        self.assertEqual(self.read_config(), {})
        self.assertEqual(settings.get("download.workers"), 8)

    def test_unset_keeps_sibling_keys(self):
        self.write_config({"download": {"workers": 12, "segments": 4}})
        settings.unset_value("download.workers")
        self.assertEqual(self.read_config(), {"download": {"segments": 4}})

    def test_write_is_verified(self):
        """写入被丢弃时不能报成功。"""
        with patch.object(appconfig, "save_app_config"):
            with self.assertRaises(ConfigError):
                settings.set_value("download.workers", 12)


class OptionTests(unittest.TestCase):
    def test_limit_text_uses_unit_for_sizes(self):
        opt = Option("x", settings.SIZE, 1024, minimum=1024)
        self.assertEqual(settings._fmt_limit(opt, 1024 * 1024), "1 MiB")

    def test_human_size_stops_at_gib(self):
        self.assertEqual(settings._human_size(2048), "2 KiB")
        self.assertEqual(settings._human_size(3 * 1024**3), "3 GiB")


if __name__ == "__main__":
    unittest.main()
