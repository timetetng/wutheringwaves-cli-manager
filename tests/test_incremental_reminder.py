"""增量包提醒：判定规则、缓存、后台刷新与桌面通知。"""

import json
import sys
import tempfile
import time
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from settings_stub import stub_settings
from typer.testing import CliRunner

from ww_manager.base import appconfig
from ww_manager.base.errors import NetworkError
from ww_manager.base.notify import send_desktop_notification
from ww_manager.cli import app
from ww_manager.commands import incremental_reminder as reminder
from ww_manager.game.official import pack_version_update_available, select_incremental_bundle
from ww_manager.ui.reminder import render_incremental_reminder

SOURCE = "3.7.1"
TARGET = "3.8.0"


def pack_config(version, patches=None):
    if patches is None:
        patches = [{"version": SOURCE, "indexFile": "p.json"}]
    return {"version": version, "patchConfig": patches}


def formal_bundle(version=TARGET):
    return {
        "resourcePacks": {
            "common": pack_config(version),
            "uhd": pack_config(version),
        },
        "cdnList": [{"url": "https://cdn.example/"}],
    }


def predownload_bundle():
    bundle = formal_bundle(SOURCE)
    bundle["predownload"] = {
        "bundles": {"UHD": {"resourcePacks": ["common", "uhd"]}},
        "resourcePacks": {
            "common": pack_config(TARGET),
            "uhd": pack_config(TARGET),
        },
    }
    return bundle


class AvailabilityRuleTests(unittest.TestCase):
    def test_formal_update_requires_matching_patch(self):
        self.assertTrue(pack_version_update_available(SOURCE, pack_config(TARGET)))
        self.assertFalse(pack_version_update_available(SOURCE, pack_config(TARGET, [])))
        self.assertFalse(pack_version_update_available(SOURCE, pack_config(SOURCE)))

    def test_downgrade_is_not_available(self):
        self.assertFalse(pack_version_update_available(TARGET, pack_config(SOURCE)))

    def test_formal_update_wins_over_predownload(self):
        versions = {"common": SOURCE, "uhd": SOURCE}
        selected = select_incremental_bundle(formal_bundle(), versions, "uhd")
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertFalse(selected[1])
        self.assertEqual(selected[0]["resourcePacks"]["common"]["version"], TARGET)

    def test_predownload_used_only_when_formal_is_current(self):
        versions = {"common": SOURCE, "uhd": SOURCE}
        bundle = formal_bundle(SOURCE)
        bundle["predownload"] = predownload_bundle()["predownload"]
        selected = select_incremental_bundle(bundle, versions, "uhd")
        self.assertIsNotNone(selected)
        assert selected is not None
        self.assertTrue(selected[1])
        self.assertEqual(selected[0]["resourcePacks"]["uhd"]["version"], TARGET)

    def test_no_update_returns_none(self):
        bundle = formal_bundle(SOURCE)
        bundle["predownload"] = None
        self.assertIsNone(select_incremental_bundle(bundle, {"common": SOURCE, "uhd": SOURCE}, "uhd"))


class ReminderTestBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-reminder-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.game = self.root / "game"
        self.game.mkdir()
        (self.game / "launcherDownloadConfig.json").write_text(
            json.dumps({"appId": "10003", "version": SOURCE}), encoding="utf-8"
        )
        state = self.game / ".ww_manager/state.json"
        state.parent.mkdir(parents=True)
        state.write_text(
            json.dumps(
                {
                    "active_tier": "uhd",
                    "versions": {"common": SOURCE, "uhd": SOURCE},
                    "common_server": "cn",
                    "incomplete": [],
                }
            ),
            encoding="utf-8",
        )
        self.config_dir = self.root / "config"
        config_dir = patch.object(appconfig, "CONFIG_DIR", self.config_dir)
        config_dir.start()
        self.addCleanup(config_dir.stop)
        self.cache_path = self.config_dir / reminder.CACHE_FILE_NAME

    def write_cache(self, entry):
        key = "|".join((str(self.game.resolve()), "cn", "uhd", SOURCE, SOURCE))
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(
            json.dumps({"version": 1, "entries": {key: entry}}),
            encoding="utf-8",
        )

    def read_cache(self):
        return json.loads(self.cache_path.read_text(encoding="utf-8"))

    def run_remind(self, *, command="status", tty=True, enabled=True, desktop=False):
        with (
            stub_settings(**{"remind.incremental": enabled, "remind.desktop": desktop}),
            patch("ww_manager.commands.incremental_reminder.sys.stderr.isatty", return_value=tty),
            patch("ww_manager.commands.incremental_reminder._spawn_worker") as spawn,
            patch("ww_manager.commands.incremental_reminder.render_incremental_reminder") as render,
        ):
            reminder.remind_after_command(self.game, command)
        return spawn, render


class CommandReminderTests(ReminderTestBase):
    def test_fresh_available_cache_renders_reminder(self):
        self.write_cache({"checked_at": time.time(), "available": True, "target_version": TARGET})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_called_once_with(TARGET)

    def test_fresh_available_without_version_still_renders(self):
        self.write_cache({"checked_at": time.time(), "available": True})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_called_once_with("")

    def test_fresh_unavailable_cache_is_silent(self):
        self.write_cache({"checked_at": time.time(), "available": False})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_not_called()

    def test_missing_cache_spawns_worker_without_blocking_output(self):
        spawn, render = self.run_remind()
        spawn.assert_called_once()
        render.assert_not_called()
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertIn("attempted_at", entry)

    def test_recent_attempt_suppresses_repeated_spawn(self):
        self.write_cache({"attempted_at": time.time()})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_not_called()

    def test_stale_available_cache_spawns_refresh(self):
        self.write_cache({"checked_at": time.time() - reminder.CHECK_TTL - 1, "available": True})
        spawn, render = self.run_remind()
        spawn.assert_called_once()
        render.assert_not_called()

    def test_non_tty_config_and_skipped_commands_do_nothing(self):
        cases = (
            (False, True, "status"),
            (True, False, "status"),
            (True, True, "predownload"),
            (True, True, "incremental"),
        )
        for tty, enabled, command in cases:
            with self.subTest(tty=tty, enabled=enabled, command=command):
                spawn, render = self.run_remind(tty=tty, enabled=enabled, command=command)
                spawn.assert_not_called()
                render.assert_not_called()

    def test_pending_plan_suppresses_reminder_and_refresh(self):
        plan = self.game / ".ww_manager/download/packs/plan.json"
        plan.parent.mkdir(parents=True)
        plan.write_text("{}", encoding="utf-8")
        self.write_cache({"checked_at": time.time(), "available": True})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_not_called()


class WorkerTests(ReminderTestBase):
    def refresh(self, bundle=None, error=None, desktop=False):
        fetch = Mock(return_value=bundle) if error is None else Mock(side_effect=error)
        send = Mock(return_value=True)
        with (
            stub_settings(**{"remind.desktop": desktop}),
            patch.object(reminder, "_fetch_bundle_config", fetch),
            patch.object(reminder, "send_desktop_notification", send),
        ):
            reminder.refresh_and_notify(self.game, "cn")
        return fetch, send

    def test_refresh_caches_available_and_signature(self):
        fetch, send = self.refresh(formal_bundle())
        fetch.assert_called_once_with("cn")
        send.assert_not_called()
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertTrue(entry["available"])
        self.assertIn(TARGET, entry["signature"])
        self.assertIn("checked_at", entry)

    def test_refresh_failure_does_not_cache_unavailable(self):
        self.refresh(error=NetworkError("断网"))
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertIn("attempted_at", entry)
        self.assertNotIn("checked_at", entry)
        self.assertNotIn("available", entry)

    def test_desktop_notification_sent_once_per_signature(self):
        _, send = self.refresh(formal_bundle(), desktop=True)
        send.assert_called_once_with("[鸣潮] 3.8.0 可下载增量包！", "使用 ww predownload 下载")
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertEqual(entry["notified_signature"], entry["signature"])
        self.assertEqual(entry["target_version"], TARGET)
        _, send_again = self.refresh(formal_bundle(), desktop=True)
        send_again.assert_not_called()

    def test_desktop_notification_disabled_by_default(self):
        _, send = self.refresh(formal_bundle(), desktop=False)
        send.assert_not_called()


class SpawnTests(unittest.TestCase):
    def test_spawn_worker_runs_module_detached(self):
        context = reminder.ReminderContext(Path("/tmp/game"), "cn", "uhd", SOURCE, SOURCE)
        with patch("ww_manager.commands.incremental_reminder.subprocess.Popen") as popen:
            reminder._spawn_worker(context)
        args = popen.call_args.args[0]
        self.assertEqual(args[:3], [sys.executable, "-m", "ww_manager.commands.incremental_reminder"])
        self.assertEqual(args[3:], ["refresh", "/tmp/game", "cn"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])


class CliHookTests(ReminderTestBase):
    def invoke(self, *args):
        from ww_manager.core import WWError

        manager = Mock()
        manager._read_resource_state.side_effect = WWError("坏状态")
        with (
            patch("ww_manager.cli._auto_install_completion"),
            patch("ww_manager.cli.setup_logging"),
            patch("ww_manager.cli.threading.Thread"),
            patch("ww_manager.cli.load_app_config", return_value={}),
            patch("ww_manager.cli.settings.set_value"),
            patch("ww_manager.cli.WGameManager", return_value=manager),
            patch("ww_manager.cli.incremental_reminder.remind_after_command") as remind,
            patch("ww_manager.cli.update_reminder.remind_after_command") as update_remind,
        ):
            result = CliRunner().invoke(app, ["--path", str(self.game), *args])
        return result, remind, update_remind

    def test_close_hook_runs_after_failed_command(self):
        result, remind, update_remind = self.invoke("status")
        self.assertEqual(result.exit_code, 1)
        remind.assert_called_once_with(self.game, "status")
        self.assertEqual(update_remind.call_args.args[1], "status")

    def test_help_without_command_does_not_remind(self):
        with (
            patch("ww_manager.cli._auto_install_completion"),
            patch("ww_manager.cli.setup_logging"),
            patch("ww_manager.cli.threading.Thread"),
            patch("ww_manager.cli.load_app_config", return_value={}),
            patch("ww_manager.cli.settings.set_value"),
            patch("ww_manager.cli.incremental_reminder.remind_after_command") as remind,
            patch("ww_manager.cli.update_reminder.remind_after_command"),
        ):
            CliRunner().invoke(app, ["--path", str(self.game)])
        remind.assert_not_called()


class RenderTests(unittest.TestCase):
    def test_reminder_uses_rich_panel_and_matches_notification(self):
        from rich.console import Console

        buffer = StringIO()
        console = Console(file=buffer, force_terminal=True, color_system="standard", width=120)
        render_incremental_reminder(TARGET, console)
        output = buffer.getvalue()
        self.assertIn("[鸣潮] 3.8.0 可下载增量包！", output)
        self.assertIn("使用 ww predownload 下载", output)
        self.assertIn("╭", output)
        self.assertIn("╰", output)
        self.assertIn("33m", output)

    def test_reminder_without_version_uses_fallback_title(self):
        from rich.console import Console

        buffer = StringIO()
        console = Console(file=buffer, force_terminal=True, color_system="standard", width=120)
        render_incremental_reminder("", console)
        output = buffer.getvalue()
        self.assertIn("鸣潮有可下载的增量包", output)
        self.assertIn("使用 ww predownload 下载", output)


class DesktopNotificationToolTests(unittest.TestCase):
    def test_notify_send_command_uses_title_and_body(self):
        completed = Mock(returncode=0)
        with (
            patch("ww_manager.base.notify.platform.system", return_value="Linux"),
            patch("ww_manager.base.notify.shutil.which", return_value="/usr/bin/notify-send"),
            patch("ww_manager.base.notify.subprocess.run", return_value=completed) as run,
        ):
            self.assertTrue(send_desktop_notification("[鸣潮] 3.8.0 可下载增量包！", "使用 ww predownload 下载"))
        args = run.call_args.args[0]
        self.assertEqual(args[0], "/usr/bin/notify-send")
        self.assertIn("[鸣潮] 3.8.0 可下载增量包！", args)
        self.assertIn("使用 ww predownload 下载", args)

    def test_non_linux_skips_notification(self):
        with patch("ww_manager.base.notify.platform.system", return_value="Windows"):
            self.assertFalse(send_desktop_notification("标题", "正文"))


if __name__ == "__main__":
    unittest.main()
