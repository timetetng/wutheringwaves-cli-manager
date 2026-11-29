"""启动期的两件杂事：PyPI 版本探测与补全脚本自装。

两者都在「每次跑 ww 时」执行，出错必须静默——所以这里主要断言失败不冒泡。
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager import cli


class PyPiCheckTests(unittest.TestCase):
    def setUp(self):
        self.config: dict = {}
        load = patch("ww_manager.cli.load_app_config", return_value=self.config)
        save = patch("ww_manager.cli.save_app_config")
        load.start()
        self.save = save.start()
        self.addCleanup(load.stop)
        self.addCleanup(save.stop)

    def test_newer_version_is_cached(self):
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "9.9.9"}}):
            cli.check_pypi_version_silent()
        self.assertEqual(self.config["latest_available_version"], "9.9.9")
        self.save.assert_called_once()

    def test_same_or_older_version_clears_the_marker(self):
        self.config["latest_available_version"] = "0.0.1"
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "0.0.1"}}):
            cli.check_pypi_version_silent()
        self.assertNotIn("latest_available_version", self.config)

    def test_nothing_cached_when_already_current(self):
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "0.0.1"}}):
            cli.check_pypi_version_silent()
        self.save.assert_not_called()

    def _store(self, initial: dict) -> dict:
        stored = dict(initial)

        def save(config):
            stored.clear()
            stored.update(config)

        patcher_load = patch("ww_manager.cli.load_app_config", side_effect=lambda: dict(stored))
        patcher_save = patch("ww_manager.cli.save_app_config", side_effect=save)
        patcher_load.start()
        patcher_save.start()
        self.addCleanup(patcher_load.stop)
        self.addCleanup(patcher_save.stop)
        return stored

    def test_update_merges_instead_of_overwriting(self):
        """后台线程写版本号、主线程写 default_path，两边都不该把对方覆盖掉。"""
        stored = self._store({"latest_available_version": "9.9.9"})
        cli._update_app_config(default_path="/games/ww")
        self.assertEqual(stored, {"latest_available_version": "9.9.9", "default_path": "/games/ww"})

    def test_update_removes_key_with_none(self):
        stored = self._store({"latest_available_version": "9.9.9", "default_path": "/games/ww"})
        cli._update_app_config(latest_available_version=None)
        self.assertEqual(stored, {"default_path": "/games/ww"})

    def test_empty_response_is_ignored(self):
        with patch("ww_manager.cli.request_json", return_value=None):
            cli.check_pypi_version_silent()
        self.save.assert_not_called()

    def test_network_failure_is_silent(self):
        with patch("ww_manager.cli.request_json", side_effect=OSError("断网")):
            cli.check_pypi_version_silent()
        self.save.assert_not_called()


class AutoCompletionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        for patcher in (
            patch.object(Path, "home", return_value=self.home),
            patch.dict(os.environ, {"SHELL": "/usr/bin/fish"}, clear=False),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop("_WW_NO_AUTO_COMPLETION", None)

    def test_opt_out_env_disables_it(self):
        with (
            patch.dict(os.environ, {"_WW_NO_AUTO_COMPLETION": "1"}),
            patch("typer._completion_shared.install") as install,
        ):
            cli._auto_install_completion()
        install.assert_not_called()

    def test_unsupported_shell_is_skipped(self):
        with patch.dict(os.environ, {"SHELL": "/bin/tcsh"}), patch("typer._completion_shared.install") as install:
            cli._auto_install_completion()
        install.assert_not_called()

    def test_existing_completion_is_left_alone(self):
        target = self.home / ".config" / "fish" / "completions" / "ww.fish"
        target.parent.mkdir(parents=True)
        target.write_text("# 用户自己写的", encoding="utf-8")
        with patch("typer._completion_shared.install") as install:
            cli._auto_install_completion()
        install.assert_not_called()

    def test_install_is_attempted_for_fish(self):
        with patch("typer._completion_shared.install") as install, patch("sys.stdin.isatty", return_value=True):
            cli._auto_install_completion()
        install.assert_called_once()
        self.assertEqual(install.call_args.kwargs["shell"], "fish")

    def test_install_failure_is_silent(self):
        with patch("typer._completion_shared.install", side_effect=OSError("权限不足")):
            cli._auto_install_completion()


if __name__ == "__main__":
    unittest.main()
