"""命令层的三条升级路线、抽卡链接与状态表的分派（不联网、不碰真实游戏目录）。"""

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import ClassVar
from unittest.mock import Mock, patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from typer.testing import CliRunner

from ww_manager.cli import app
from ww_manager.game import schedule

LINK = "https://aki-gm-resources.aki-game.com/aki/gacha/index.html#/record?record_id=abc"


class CommandTestBase(unittest.TestCase):
    def setUp(self):
        self.runner = CliRunner(env={"COLUMNS": "120", "TERM": "dumb", "NO_COLOR": "1"})
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for mock in (
            patch("ww_manager.cli._auto_install_completion"),
            patch("ww_manager.cli.setup_logging"),
            patch("ww_manager.cli.threading.Thread"),
            patch("ww_manager.cli.load_app_config", return_value={}),
            patch("ww_manager.base.settings.set_value"),
        ):
            mock.start()
            self.addCleanup(mock.stop)


class UpdateCommandTests(CommandTestBase):
    # 默认全部打桩成「什么都没有」：漏打一个就会真的去跑 git pull / yay / uv，
    # 那不是测试而是副作用（早先漏打 find_source_repo 时真拉了一次仓库）。
    DEFAULTS: ClassVar[dict] = {
        "find_source_repo": {"return_value": None},
        "installed_by_aur": {"return_value": False},
        "update_source": {"return_value": True},
        "update_aur": {"return_value": True},
        "update_uv_tool": {"return_value": True},
    }

    def invoke(self, **patches):
        for target, value in {**self.DEFAULTS, **patches}.items():
            patcher = patch(f"ww_manager.commands.update.{target}", **value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return self.runner.invoke(app, ["update"])

    def test_source_checkout_wins_over_package_manager(self):
        result = self.invoke(
            find_source_repo={"return_value": Path("/home/someone/ww")},
            update_source={"return_value": True},
            installed_by_aur={"return_value": True},
        )
        self.assertIn("源码更新成功", result.output)
        self.assertIn("/home/someone/ww", result.output)

    def test_source_failure_is_reported_not_hidden(self):
        result = self.invoke(find_source_repo={"return_value": Path("/w")}, update_source={"return_value": False})
        self.assertIn("源码更新失败", result.output)

    def test_aur_update_path(self):
        result = self.invoke(installed_by_aur={"return_value": True}, update_aur={"return_value": True})
        self.assertIn("AUR 更新指令执行完成", result.output)

    def test_aur_without_yay_asks_for_manual_update(self):
        result = self.invoke(installed_by_aur={"return_value": True}, update_aur={"return_value": None})
        self.assertIn("未找到 yay", result.output)

    def test_uv_tool_path(self):
        result = self.invoke(update_uv_tool={"return_value": True})
        self.assertIn("uv 更新指令已执行", result.output)

    def test_unknown_environment(self):
        result = self.invoke(update_uv_tool={"return_value": None})
        self.assertIn("无法识别安装环境", result.output)

    def test_uv_failure_points_at_the_manual_command(self):
        result = self.invoke(update_uv_tool={"return_value": False})
        self.assertIn("uv tool upgrade ww-manager", result.output)


class LogCommandTests(CommandTestBase):
    def setUp(self):
        super().setUp()
        self.log_file = self.root / "Client/Saved/Logs/Client.log"
        patcher = patch("ww_manager.cli.get_game_path", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_missing_log_file(self):
        result = self.runner.invoke(app, ["log"])
        self.assertIn("未找到日志文件", result.output)

    def test_link_is_printed(self):
        self.log_file.parent.mkdir(parents=True)
        self.log_file.write_text(f'[2026.01.02-10.00.00:1] url="{LINK}"\n', encoding="utf-8")
        result = self.runner.invoke(app, ["log"])
        self.assertIn(LINK, result.output)

    def test_open_flag_hands_link_to_browser(self):
        self.log_file.parent.mkdir(parents=True)
        self.log_file.write_text(f'[2026.01.02-10.00.00:1] url="{LINK}"\n', encoding="utf-8")
        with patch("ww_manager.cli.webbrowser.open") as opener:
            self.runner.invoke(app, ["log", "--open"])
        opener.assert_called_once_with(LINK)

    def test_log_without_link_says_how_to_get_one(self):
        self.log_file.parent.mkdir(parents=True)
        self.log_file.write_text("[2026.01.02-10.00.00:1] nothing here\n", encoding="utf-8")
        result = self.runner.invoke(app, ["log"])
        self.assertIn("请先在游戏中打开抽卡记录", result.output)


class StatusCommandTests(CommandTestBase):
    def setUp(self):
        super().setUp()
        patcher = patch("ww_manager.cli.get_game_path", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = Mock()
        self.manager._read_resource_state.return_value = {"active_tier": "hd"}

    def write_launcher_config(self, payload) -> None:
        (self.root / "launcherDownloadConfig.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_status_table_lists_install_facts(self):
        self.write_launcher_config({"appId": "10003", "version": "3.0.1"})
        with patch("ww_manager.cli.WGameManager", return_value=self.manager):
            result = self.runner.invoke(app, ["status"])
        self.assertEqual(result.exit_code, 0, result.output)
        for text in (str(self.root), "cn", "3.0.1", "HD · 高清"):
            self.assertIn(text, result.output)

    def test_newer_cached_version_is_surfaced(self):
        self.write_launcher_config({"appId": "10003", "version": "3.0.1"})
        with (
            patch("ww_manager.cli.WGameManager", return_value=self.manager),
            patch("ww_manager.cli.load_app_config", return_value={"latest_available_version": "2.99.0"}),
        ):
            result = self.runner.invoke(app, ["status"])
        self.assertIn("可更新：ww update", result.output)

    def test_status_shows_schedule_hint(self):
        self.write_launcher_config({"appId": "10003", "version": "3.0.1"})
        start = time.time() + 86400
        hint = schedule.ScheduleHint("3.8", start, start + 3600, start - 100)
        with (
            patch("ww_manager.cli.WGameManager", return_value=self.manager),
            patch("ww_manager.cli.incremental_reminder.load_schedule_hint", return_value=hint),
        ):
            result = self.runner.invoke(app, ["status"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("下一版本", result.output)
        self.assertIn("3.8", result.output)
        self.assertIn("预下载", result.output)
        self.assertIn("维护时间", result.output)
        self.assertIn("3.8 · ", result.output)

    def test_status_without_schedule_hint_omits_schedule_rows(self):
        self.write_launcher_config({"appId": "10003", "version": "3.0.1"})
        with (
            patch("ww_manager.cli.WGameManager", return_value=self.manager),
            patch("ww_manager.cli.incremental_reminder.load_schedule_hint", return_value=None),
        ):
            result = self.runner.invoke(app, ["status"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("更新日程", result.output)
        self.assertNotIn("暂无日程", result.output)

    def test_status_calendar_hint_omits_unknown_fields(self):
        self.write_launcher_config({"appId": "10003", "version": "3.0.1"})
        start = time.time() + 86400
        hint = schedule.ScheduleHint("", start, None, None)
        with (
            patch("ww_manager.cli.WGameManager", return_value=self.manager),
            patch("ww_manager.cli.incremental_reminder.load_schedule_hint", return_value=hint),
        ):
            result = self.runner.invoke(app, ["status"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("下一版本", result.output)
        self.assertNotIn("预下载", result.output)
        self.assertIn("维护时间", result.output)
        self.assertRegex(result.output, r"维护时间\s+\d{4}-\d{2}-\d{2}")

    def test_status_reads_legacy_state_and_migrates(self):
        self.write_launcher_config({"appId": "10003", "version": "3.0.1"})
        (self.root / "Client/Content/SD").mkdir(parents=True)
        (self.root / "Client/Content/SD/data.pak").write_bytes(b"x")
        (self.root / "wwm_resource_state.json").write_text(
            json.dumps({"active_tier": "sd", "versions": {"common": "3.0.1", "sd": "3.0.1"}, "incomplete": []}),
            encoding="utf-8",
        )
        result = self.runner.invoke(app, ["status"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("SD · 流畅", result.output)
        self.assertTrue((self.root / ".ww_manager/state.json").is_file())

    def test_non_object_launcher_config_fails_cleanly(self):
        (self.root / "launcherDownloadConfig.json").write_text("[1, 2]", encoding="utf-8")
        result = self.runner.invoke(app, ["status"])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("读取状态失败", result.output)


class PredownloadHintTests(CommandTestBase):
    def invoke(self, hint, *args, input=None):
        manager = Mock()
        manager.download_incremental.return_value = True
        manager.apply_incremental.return_value = True
        with (
            patch("ww_manager.cli.get_game_path", return_value=self.root),
            patch("ww_manager.cli.detect_server", return_value="cn"),
            patch("ww_manager.cli.WGameManager", return_value=manager),
            patch("ww_manager.cli.incremental_reminder.load_schedule_hint", return_value=hint),
            patch("ww_manager.cli.incremental_reminder.remind_after_command"),
            patch("ww_manager.cli.update_reminder.remind_after_command"),
        ):
            result = self.runner.invoke(app, ["--path", str(self.root), "predownload", *args], input=input)
        return result, manager

    def test_download_prints_schedule_and_predownload_warning(self):
        now = time.time()
        start = now + 86400
        hint = schedule.ScheduleHint("3.8", start, start + 3600, now + 3600)
        result, manager = self.invoke(hint)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("下一版本：3.8", result.output)
        self.assertIn("预下载尚未开启，预计", result.output)
        self.assertNotIn("仍可尝试", result.output)
        manager.download_incremental.assert_called_once()

    def test_apply_prints_maintenance_warning(self):
        now = time.time()
        start = now + 86400
        hint = schedule.ScheduleHint("3.8", start, start + 3600, start - 86400)
        result, manager = self.invoke(hint, "apply", input="y\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("维护尚未开始，预计", result.output)
        manager.apply_incremental.assert_called_once()

    def test_download_without_schedule_hint_omits_schedule_rows(self):
        result, manager = self.invoke(None)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("预下载：未开启", result.output)
        self.assertNotIn("暂无日程", result.output)
        manager.download_incremental.assert_called_once()

    def test_apply_without_schedule_hint_omits_schedule_rows(self):
        result, manager = self.invoke(None, "apply", input="y\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("维护时间：暂无日程", result.output)
        self.assertNotIn("暂无日程", result.output)
        manager.apply_incremental.assert_called_once()


if __name__ == "__main__":
    unittest.main()
