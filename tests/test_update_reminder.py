"""工具自身更新提醒：命令结束面板、桌面通知去重与渲染。"""

import unittest
from io import StringIO
from typing import Optional
from unittest.mock import patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from settings_stub import stub_settings

from ww_manager.commands import update_reminder
from ww_manager.ui.reminder import render_update_reminder

CURRENT = "0.8.0"
LATEST = "0.9.0"


class CommandReminderTests(unittest.TestCase):
    def run_remind(self, *, command: Optional[str] = "status", tty: bool = True, enabled: bool = True, config=None):
        with (
            stub_settings(**{"remind.incremental": enabled}),
            patch("ww_manager.commands.update_reminder.sys.stderr.isatty", return_value=tty),
            patch("ww_manager.commands.update_reminder.load_app_config", return_value=config or {}),
            patch("ww_manager.commands.update_reminder.render_update_reminder") as render,
        ):
            update_reminder.remind_after_command(CURRENT, command)
        return render

    def test_newer_cached_version_renders_panel(self):
        render = self.run_remind(command="download", config={"latest_available_version": LATEST})
        render.assert_called_once_with(LATEST)

    def test_same_older_or_invalid_version_is_silent(self):
        for latest in (CURRENT, "0.7.9", "", "bad", 123, None):
            with self.subTest(latest=latest):
                render = self.run_remind(command="download", config={"latest_available_version": latest})
                render.assert_not_called()

    def test_disabled_non_tty_and_skipped_commands_do_nothing(self):
        cases = (
            (False, True, "download"),
            (True, False, "download"),
            (True, True, "update"),
            (True, True, "status"),
            (True, True, None),
        )
        for tty, enabled, command in cases:
            with self.subTest(tty=tty, enabled=enabled, command=command):
                render = self.run_remind(
                    command=command, tty=tty, enabled=enabled, config={"latest_available_version": LATEST}
                )
                render.assert_not_called()

    def test_config_read_failure_is_silent(self):
        with (
            stub_settings(**{"remind.incremental": True}),
            patch("ww_manager.commands.update_reminder.sys.stderr.isatty", return_value=True),
            patch("ww_manager.commands.update_reminder.load_app_config", side_effect=OSError("坏配置")),
            patch("ww_manager.commands.update_reminder.render_update_reminder") as render,
        ):
            update_reminder.remind_after_command(CURRENT, "download")
        render.assert_not_called()


class DesktopUpdateNotificationTests(unittest.TestCase):
    def notify(self, *, previous=None, enabled=True, desktop=True):
        with (
            stub_settings(**{"remind.incremental": enabled, "remind.desktop": desktop}),
            patch("ww_manager.commands.update_reminder.send_desktop_notification") as send,
        ):
            send.return_value = True
            result = update_reminder.notify_desktop_update(LATEST, previous)
        return result, send

    def test_first_discovery_notifies_with_version_in_title(self):
        result, send = self.notify(previous=None)
        self.assertTrue(result)
        send.assert_called_once_with("[ww-manager] 0.9.0 可更新！", "使用 ww update 更新")

    def test_same_version_is_not_notified_again(self):
        result, send = self.notify(previous=LATEST)
        self.assertFalse(result)
        send.assert_not_called()

    def test_older_cached_version_notifies_for_new_version(self):
        result, send = self.notify(previous="0.8.5")
        self.assertTrue(result)
        send.assert_called_once()

    def test_switches_gate_desktop_notification(self):
        for enabled, desktop in ((False, True), (True, False)):
            with self.subTest(enabled=enabled, desktop=desktop):
                result, send = self.notify(enabled=enabled, desktop=desktop)
                self.assertFalse(result)
                send.assert_not_called()


class RenderUpdateTests(unittest.TestCase):
    def test_update_reminder_uses_rich_panel(self):
        from rich.console import Console

        buffer = StringIO()
        console = Console(file=buffer, force_terminal=True, color_system="standard", width=120)
        render_update_reminder(LATEST, console)
        output = buffer.getvalue()
        self.assertIn("[ww-manager] 0.9.0 可更新！", output)
        self.assertIn("使用 ww update 更新", output)
        self.assertIn("╭", output)
        self.assertIn("╰", output)
        self.assertIn("33m", output)


if __name__ == "__main__":
    unittest.main()
