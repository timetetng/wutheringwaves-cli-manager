"""启动期的两件杂事：PyPI 版本探测与补全脚本自装。

两者都在「每次跑 ww 时」执行，出错必须静默——所以这里主要断言失败不冒泡。
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from ww_manager import cli


class PyPiCheckTests(unittest.TestCase):
    def setUp(self):
        self.config: dict = {}
        load = patch("ww_manager.cli.load_app_config", return_value=self.config)
        updater = patch("ww_manager.cli.update_app_config", side_effect=self._apply)
        notifier = patch("ww_manager.cli.update_reminder.notify_desktop_update")
        load.start()
        self.update: MagicMock = updater.start()
        self.notify: MagicMock = notifier.start()
        self.addCleanup(load.stop)
        self.addCleanup(updater.stop)
        self.addCleanup(notifier.stop)

    def _apply(self, **changes: object) -> None:
        for key, value in changes.items():
            if value is None:
                self.config.pop(key, None)
            else:
                self.config[key] = value

    def test_newer_version_is_cached(self):
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "9.9.9"}}):
            cli.check_pypi_version_silent()
        self.assertEqual(self.config["latest_available_version"], "9.9.9")
        self.update.assert_called_once_with(latest_available_version="9.9.9")
        self.notify.assert_called_once_with("9.9.9", None)

    def test_known_older_marker_is_passed_to_notification(self):
        self.config["latest_available_version"] = "0.0.1"
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "9.9.9"}}):
            cli.check_pypi_version_silent()
        self.notify.assert_called_once_with("9.9.9", "0.0.1")

    def test_same_or_older_version_clears_the_marker(self):
        self.config["latest_available_version"] = "0.0.1"
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "0.0.1"}}):
            cli.check_pypi_version_silent()
        self.assertNotIn("latest_available_version", self.config)
        self.notify.assert_not_called()

    def test_nothing_cached_when_already_current(self):
        with patch("ww_manager.cli.request_json", return_value={"info": {"version": "0.0.1"}}):
            cli.check_pypi_version_silent()
        self.update.assert_not_called()

    def test_empty_response_is_ignored(self):
        with patch("ww_manager.cli.request_json", return_value=None):
            cli.check_pypi_version_silent()
        self.update.assert_not_called()
        self.notify.assert_not_called()

    def test_network_failure_is_silent(self):
        with patch("ww_manager.cli.request_json", side_effect=OSError("断网")):
            cli.check_pypi_version_silent()
        self.update.assert_not_called()
        self.notify.assert_not_called()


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
