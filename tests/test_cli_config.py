"""ww config 命令：列表、单查、写入、删除与错误退出码。"""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from rich.console import Console
from typer.testing import CliRunner

from ww_manager.base import appconfig, settings
from ww_manager.cli import app
from ww_manager.ui import config as config_ui


class ConfigCommandTests(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner(env={"COLUMNS": "120", "TERM": "dumb", "NO_COLOR": "1"})
        tmp = tempfile.TemporaryDirectory(prefix="ww-cli-config-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_file = self.root / "config.json"
        for patcher in (
            patch("ww_manager.cli._auto_install_completion"),
            patch("ww_manager.cli.setup_logging"),
            patch("ww_manager.cli.threading.Thread"),
            patch("ww_manager.cli.load_app_config", return_value={}),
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

    def read_config(self) -> dict:
        return json.loads(self.config_file.read_text(encoding="utf-8"))

    def test_list_shows_every_declared_key(self):
        result = self.runner.invoke(app, ["config"])
        self.assertEqual(result.exit_code, 0, result.output)
        for opt in settings.OPTIONS:
            self.assertIn(opt.key, result.output)
        self.assertIn("default", result.output)

    def test_list_is_plain_text_when_not_a_terminal(self):
        result = self.runner.invoke(app, ["config"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("download.workers\t8\tdefault", result.output)
        self.assertNotIn("配置项  ", result.output)

    def test_json_output_is_structured(self):
        payload = json.loads(self.runner.invoke(app, ["config", "--json"]).output)
        self.assertEqual(payload["config_file"], str(self.config_file))
        items = {item["key"]: item for item in payload["items"]}
        self.assertEqual(set(items), set(settings.keys()))
        self.assertEqual(items["download.segments"]["value"], 16)
        self.assertEqual(items["download.segments"]["source"], "default")

    def test_single_key_json_is_structured(self):
        settings.set_value("download.workers", 12)
        payload = json.loads(self.runner.invoke(app, ["config", "download.workers", "--json"]).output)
        self.assertEqual(len(payload["items"]), 1)
        item = payload["items"][0]
        self.assertEqual(item["key"], "download.workers")
        self.assertEqual(item["value"], 12)
        self.assertEqual(item["source"], "config")

    def test_empty_text_value_has_placeholder(self):
        result = self.runner.invoke(app, ["config"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("proxy\t—\tdefault", result.output)

    def test_single_key_shows_value_and_source(self):
        settings.set_value("download.workers", 12)
        result = self.runner.invoke(app, ["config", "download.workers"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("download.workers\t12\tconfig", result.output)

    def test_set_writes_file(self):
        result = self.runner.invoke(app, ["config", "lang", "en"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("lang = en", result.output)
        self.assertEqual(self.read_config(), {"lang": "en"})

    def test_set_size_value_accepts_suffix(self):
        result = self.runner.invoke(app, ["config", "download.segment_threshold", "64M"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.read_config(), {"download": {"segment_threshold": 64 * 1024 * 1024}})

    def test_unknown_key_exits_with_error(self):
        result = self.runner.invoke(app, ["config", "nope", "1"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("未知配置项", result.output)

    def test_out_of_range_value_exits_with_error(self):
        result = self.runner.invoke(app, ["config", "download.workers", "0"])
        self.assertEqual(result.exit_code, 1, result.output)
        self.assertIn("不能小于", result.output)
        self.assertFalse(self.config_file.exists())

    def test_unset_restores_default(self):
        settings.set_value("lang", "en")
        result = self.runner.invoke(app, ["config", "--unset", "lang"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("已删除 lang", result.output)
        self.assertEqual(self.read_config(), {})
        self.assertIn("zh", result.output)

    def test_unset_without_key_is_rejected(self):
        result = self.runner.invoke(app, ["config", "--unset"])
        self.assertEqual(result.exit_code, 2, result.output)

    def test_table_has_borders_and_footer(self):
        buffer = io.StringIO()
        with patch.object(config_ui, "console", Console(file=buffer, width=140)):
            config_ui.render_rows(settings.rows(), output="table")
        rendered = buffer.getvalue()
        self.assertIn("配置项", rendered)
        self.assertIn("─", rendered)
        self.assertIn(f"配置文件: {self.config_file}", rendered)

    def test_env_source_is_reported_and_noted_on_write(self):
        os.environ["WW_DL_SEGMENTS"] = "4"
        shown = self.runner.invoke(app, ["config", "download.segments"])
        self.assertEqual(shown.exit_code, 0, shown.output)
        self.assertIn("download.segments\t4\tenv", shown.output)
        written = self.runner.invoke(app, ["config", "download.segments", "6"])
        self.assertEqual(written.exit_code, 0, written.output)
        self.assertIn("WW_DL_SEGMENTS 会覆盖该值", written.output)
        self.assertEqual(self.read_config(), {"download": {"segments": 6}})


if __name__ == "__main__":
    unittest.main()
