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
from ww_manager.game import schedule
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


class ReleasePolicyTests(unittest.TestCase):
    def test_release_kind_classifies_patch_minor_major(self):
        self.assertEqual(reminder.classify_release_kind("4.0.0", "4.0.1"), "patch")
        self.assertEqual(reminder.classify_release_kind("4.0.0", "4.1.0"), "minor")
        self.assertEqual(reminder.classify_release_kind("4.0.0", "5.0.0"), "major")
        self.assertEqual(reminder.classify_release_kind("4.0.0", "4.0.0"), "unknown")
        self.assertEqual(reminder.classify_release_kind("3.8", "3.8.0"), "unknown")
        self.assertEqual(reminder.classify_release_kind("next", "4.0.0"), "unknown")

    def test_apply_policy_wait_only_for_future_predownload(self):
        self.assertEqual(reminder.update_apply_policy(False, None, 10.0), "immediate")
        self.assertEqual(reminder.update_apply_policy(True, None, 10.0), "wait_until_maintenance")
        self.assertEqual(reminder.update_apply_policy(True, 20.0, 10.0), "wait_until_maintenance")
        self.assertEqual(reminder.update_apply_policy(True, 10.0, 10.0), "immediate")
        self.assertEqual(reminder.update_apply_policy(True, 5.0, 10.0), "immediate")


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
        self.schedule_cache_path = self.config_dir / reminder.SCHEDULE_CACHE_FILE_NAME

    def write_schedule(self, calendar_versions=None, notice=None, fetched_at=None, last_attempt_at=None, now=None):
        now = time.time() if now is None else now
        payload = {
            "calendar": {
                "fetched_at": now if fetched_at is None else fetched_at,
                "last_attempt_at": now if last_attempt_at is None else last_attempt_at,
                "versions": calendar_versions or {},
            },
            "notice": notice or {},
        }
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.schedule_cache_path.write_text(json.dumps(payload), encoding="utf-8")

    def read_schedule(self):
        return json.loads(self.schedule_cache_path.read_text(encoding="utf-8"))

    def calendar_versions(self, end, *, next_end=None):
        current = schedule.normalize_version(SOURCE)
        assert current is not None
        versions = {current: {"start": end - 10 * 86400, "end": end}}
        if next_end is not None:
            versions["3.8"] = {"start": next_end - 10 * 86400, "end": next_end}
        return versions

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


class PendingPlanMetadataTests(ReminderTestBase):
    def test_plan_metadata_recomputes_policy_from_current_time(self):
        plan = self.game / ".ww_manager/download/packs/plan.json"
        plan.parent.mkdir(parents=True)
        plan.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "tier": "uhd",
                    "ready": True,
                    "predownload": True,
                    "packs": {
                        "common": {"from_version": SOURCE, "to_version": TARGET},
                        "uhd": {"from_version": SOURCE, "to_version": TARGET},
                    },
                }
            ),
            encoding="utf-8",
        )
        waiting = reminder.plan_update_metadata(self.game, "uhd", 200.0, 100.0)
        self.assertIsNotNone(waiting)
        assert waiting is not None
        self.assertEqual(waiting["target_version"], TARGET)
        self.assertEqual(waiting["release_kind"], "minor")
        self.assertTrue(waiting["predownload"])
        self.assertEqual(waiting["apply_policy"], "wait_until_maintenance")

        ready = reminder.plan_update_metadata(self.game, "uhd", 200.0, 300.0)
        assert ready is not None
        self.assertEqual(ready["apply_policy"], "immediate")
        self.assertIsNone(reminder.plan_update_metadata(self.game, "sd", 200.0, 100.0))


class GameUpdateCheckTests(ReminderTestBase):
    def test_check_game_update_reports_patch_and_immediate(self):
        with (
            stub_settings(**{"lang": "zh-CN"}),
            patch.object(reminder, "_fetch_bundle_config", return_value=formal_bundle("3.7.2")),
            patch.object(reminder, "load_schedule_hint", return_value=None),
        ):
            result = reminder.check_game_update(self.game, "cn")
        self.assertTrue(result["available"])
        self.assertEqual(result["release_kind"], "patch")
        self.assertEqual(result["apply_policy"], "immediate")

    def test_check_game_update_reports_predownload_wait_until_maintenance(self):
        end = time.time() + 3600
        with (
            stub_settings(**{"lang": "zh-CN"}),
            patch.object(reminder, "_fetch_bundle_config", return_value=predownload_bundle()),
            patch.object(
                reminder, "load_schedule_hint", return_value=schedule.ScheduleHint("3.8", end - 3600, end, None)
            ),
        ):
            result = reminder.check_game_update(self.game, "cn")
        self.assertTrue(result["available"])
        self.assertTrue(result["predownload"])
        self.assertEqual(result["release_kind"], "minor")
        self.assertEqual(result["apply_policy"], "wait_until_maintenance")

    def test_check_game_update_promotes_predownload_after_maintenance_end(self):
        end = time.time() - 60
        with (
            stub_settings(**{"lang": "zh-CN"}),
            patch.object(reminder, "_fetch_bundle_config", return_value=predownload_bundle()),
            patch.object(
                reminder, "load_schedule_hint", return_value=schedule.ScheduleHint("3.8", end - 3600, end, None)
            ),
        ):
            result = reminder.check_game_update(self.game, "cn")
        self.assertTrue(result["predownload"])
        self.assertEqual(result["apply_policy"], "immediate")


class CommandReminderTests(ReminderTestBase):
    def test_fresh_available_cache_renders_reminder(self):
        self.write_cache({"checked_at": time.time(), "available": True, "target_version": TARGET})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_called_once_with(TARGET, schedule_lines=[])

    def test_fresh_available_cache_includes_schedule_lines(self):
        now = time.time()
        end = now + 86400
        notice = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": end,
            "maintenance_end": end + 7 * 3600,
            "predownload_at": now - 60,
            "has_predownload": True,
            "fetched_at": now,
            "last_attempt_at": now,
        }
        self.write_schedule(self.calendar_versions(end), notice, now=now)
        self.write_cache({"checked_at": now, "available": True, "target_version": TARGET})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        self.assertEqual(render.call_args.args[0], TARGET)
        lines = render.call_args.kwargs["schedule_lines"]
        self.assertTrue(any("下一版本：3.8" in line for line in lines))
        self.assertTrue(any("预下载：" in line for line in lines))
        self.assertTrue(any("维护时间：" in line for line in lines))

    def test_fresh_available_without_version_still_renders(self):
        self.write_cache({"checked_at": time.time(), "available": True})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_called_once_with("", schedule_lines=[])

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

    def test_outside_window_does_not_read_reminder_cache_or_spawn(self):
        now = time.time()
        end = now + 10 * 86400
        self.write_schedule(self.calendar_versions(end), now=now)
        self.write_cache({"checked_at": now, "available": True, "target_version": TARGET})
        with patch.object(reminder, "_load_cache") as load:
            spawn, render = self.run_remind()
        load.assert_not_called()
        spawn.assert_not_called()
        render.assert_not_called()

    def test_after_maintenance_end_stops_detection(self):
        now = time.time()
        self.write_schedule(self.calendar_versions(now - 60), now=now)
        self.write_cache({"checked_at": now, "available": True})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_not_called()

    def test_future_predownload_suppresses_detection(self):
        now = time.time()
        end = now + 86400
        notice = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": end,
            "maintenance_end": end + 7 * 3600,
            "predownload_at": now + 1800,
            "has_predownload": True,
            "fetched_at": now,
            "last_attempt_at": now,
        }
        self.write_schedule(self.calendar_versions(end), notice, now=now)
        self.write_cache({"checked_at": now, "available": True})
        spawn, render = self.run_remind()
        spawn.assert_not_called()
        render.assert_not_called()

    def test_passed_predownload_invalidates_old_cache(self):
        now = time.time()
        end = now + 86400
        predownload_at = now - 100
        notice = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": end,
            "maintenance_end": end + 7 * 3600,
            "predownload_at": predownload_at,
            "has_predownload": True,
            "fetched_at": now - 3600,
            "last_attempt_at": now - 3600,
        }
        self.write_schedule(self.calendar_versions(end), notice, now=now)
        self.write_cache({"checked_at": now - 200, "attempted_at": now - 400, "available": False})
        spawn, render = self.run_remind()
        spawn.assert_called_once()
        render.assert_not_called()

    def test_notice_without_predownload_falls_back_to_detection(self):
        now = time.time()
        end = now + 86400
        notice = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": end,
            "maintenance_end": end + 7 * 3600,
            "predownload_at": None,
            "has_predownload": False,
            "fetched_at": now,
            "last_attempt_at": now,
        }
        self.write_schedule(self.calendar_versions(end), notice, now=now)
        spawn, render = self.run_remind()
        spawn.assert_called_once()
        render.assert_not_called()


class WorkerTests(ReminderTestBase):
    def refresh(self, bundle=None, error=None, desktop=False, calendar_fetch=None, notice_fetch=None, now=None):
        fetch = Mock(return_value=bundle) if error is None else Mock(side_effect=error)
        send = Mock(return_value=True)
        calendar_fetch = calendar_fetch or Mock(return_value={})
        notice_fetch = notice_fetch or Mock(return_value=None)
        with (
            stub_settings(**{"remind.desktop": desktop}),
            patch.object(reminder, "_fetch_bundle_config", fetch),
            patch.object(reminder, "_fetch_calendar_windows", calendar_fetch),
            patch.object(reminder, "_fetch_notice", notice_fetch),
            patch.object(reminder, "send_desktop_notification", send),
            patch(
                "ww_manager.commands.incremental_reminder.time.time",
                return_value=time.time() if now is None else now,
            ),
        ):
            reminder.refresh_and_notify(self.game, "cn")
        return fetch, send, calendar_fetch, notice_fetch

    def test_refresh_caches_available_and_signature(self):
        fetch, send, _calendar, _notice = self.refresh(formal_bundle())
        fetch.assert_called_once_with("cn")
        send.assert_not_called()
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertTrue(entry["available"])
        self.assertIn(TARGET, entry["signature"])
        self.assertIn("checked_at", entry)
        self.assertFalse(entry["predownload"])
        self.assertEqual(entry["release_kind"], "minor")
        self.assertEqual(entry["apply_policy"], "immediate")

    def test_refresh_failure_does_not_cache_unavailable(self):
        self.refresh(error=NetworkError("断网"))
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertIn("attempted_at", entry)
        self.assertNotIn("checked_at", entry)
        self.assertNotIn("available", entry)

    def test_desktop_notification_sent_once_per_signature(self):
        _, send, _calendar, _notice = self.refresh(formal_bundle(), desktop=True)
        send.assert_called_once_with("[鸣潮] 3.8.0 有可用更新！", "使用 ww predownload 下载")
        entry = next(iter(self.read_cache()["entries"].values()))
        self.assertEqual(entry["notified_signature"], entry["signature"])
        self.assertEqual(entry["target_version"], TARGET)
        _, send_again, _calendar, _notice = self.refresh(formal_bundle(), desktop=True)
        send_again.assert_not_called()

    def test_desktop_notification_disabled_by_setting(self):
        _, send, _calendar, _notice = self.refresh(formal_bundle(), desktop=False)
        send.assert_not_called()

    def test_outside_window_skips_bundle(self):
        now = time.time()
        end = now + 10 * 86400
        self.write_schedule(self.calendar_versions(end), now=now)
        fetch, _send, calendar_fetch, notice_fetch = self.refresh(formal_bundle(), now=now)
        fetch.assert_not_called()
        calendar_fetch.assert_not_called()
        notice_fetch.assert_not_called()

    def test_outside_window_does_not_read_reminder_cache(self):
        now = time.time()
        end = now + 10 * 86400
        self.write_schedule(self.calendar_versions(end), now=now)
        with patch.object(reminder, "_load_cache") as load:
            self.refresh(formal_bundle(), now=now)
        load.assert_not_called()

    def test_calendar_failure_falls_back_and_retries_after_day(self):
        now = time.time()
        calendar_fetch = Mock(return_value={})
        fetch, _send, _calendar, _notice = self.refresh(formal_bundle(), calendar_fetch=calendar_fetch, now=now)
        fetch.assert_called_once()
        calendar_fetch.assert_called_once()
        cached = self.read_schedule()["calendar"]
        self.assertEqual(cached["last_attempt_at"], now)
        self.assertEqual(cached["versions"], {})
        self.refresh(formal_bundle(), calendar_fetch=calendar_fetch, now=now + 60)
        calendar_fetch.assert_called_once()
        self.refresh(formal_bundle(), calendar_fetch=calendar_fetch, now=now + reminder.CALENDAR_RETRY_COOLDOWN + 1)
        self.assertEqual(calendar_fetch.call_count, 2)

    def test_missing_current_version_with_recent_attempt_refreshes_once(self):
        now = time.time()
        self.write_schedule(
            {"3.6": {"start": now - 10 * 86400, "end": now - 86400}},
            fetched_at=now,
            last_attempt_at=now,
            now=now,
        )
        calendar_fetch = Mock(return_value={})
        self.refresh(formal_bundle(), calendar_fetch=calendar_fetch, now=now)
        calendar_fetch.assert_called_once()
        cached = self.read_schedule()["calendar"]
        self.assertEqual(cached["pending_version"], schedule.normalize_version(SOURCE))
        self.refresh(formal_bundle(), calendar_fetch=calendar_fetch, now=now + 60)
        calendar_fetch.assert_called_once()

    def test_calendar_success_writes_windows_and_skips_outside_bundle(self):
        now = time.time()
        end = now + 10 * 86400
        key = schedule.normalize_version(SOURCE)
        assert key is not None
        windows = {key: schedule.VersionWindow(key, end - 10 * 86400, end)}
        fetch, _send, _calendar, _notice = self.refresh(
            formal_bundle(), calendar_fetch=Mock(return_value=windows), now=now
        )
        fetch.assert_not_called()
        cached = self.read_schedule()["calendar"]
        self.assertEqual(cached["last_attempt_at"], now)
        self.assertEqual(cached["versions"][key], {"start": end - 10 * 86400, "end": end})

    def test_in_window_fetches_notice_and_gates_before_predownload(self):
        now = time.time()
        end = now + 86400
        self.write_schedule(self.calendar_versions(end, next_end=end + 30 * 86400), now=now)
        ref = schedule.ArticleRef(22, "3.8", "《鸣潮》3.8版本更新维护预告", now - 3600)
        parsed = schedule.AnnouncementSchedule(end, end + 7 * 3600, now + 3600)
        notice_fetch = Mock(return_value=(ref, parsed))
        fetch, _send, _calendar, _notice = self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now)
        fetch.assert_not_called()
        notice_fetch.assert_called_once_with(SOURCE, "3.8", end, now)
        cached_notice = self.read_schedule()["notice"]
        self.assertEqual(cached_notice["target_version"], "3.8")
        self.assertEqual(cached_notice["article_id"], 22)
        self.assertTrue(cached_notice["has_predownload"])
        self.assertEqual(cached_notice["predownload_at"], now + 3600)
        self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now + 60)
        notice_fetch.assert_called_once()

    def test_notice_failure_falls_back_and_retries_after_six_hours(self):
        now = time.time()
        end = now + 86400
        self.write_schedule(self.calendar_versions(end, next_end=end + 30 * 86400), now=now)
        notice_fetch = Mock(return_value=None)
        fetch, _send, _calendar, _notice = self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now)
        fetch.assert_called_once()
        notice_fetch.assert_called_once()
        self.assertEqual(self.read_schedule()["notice"]["last_attempt_at"], now)
        self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now + 60)
        notice_fetch.assert_called_once()
        self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now + reminder.NOTICE_RETRY_COOLDOWN + 1)
        self.assertEqual(notice_fetch.call_count, 2)

    def test_notice_without_predownload_falls_back_without_refetch(self):
        now = time.time()
        end = now + 86400
        self.write_schedule(self.calendar_versions(end, next_end=end + 30 * 86400), now=now)
        ref = schedule.ArticleRef(22, "3.8", "《鸣潮》3.8版本更新维护预告", now - 3600)
        parsed = schedule.AnnouncementSchedule(end, end + 7 * 3600, None)
        notice_fetch = Mock(return_value=(ref, parsed))
        fetch, _send, _calendar, _notice = self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now)
        fetch.assert_called_once()
        cached_notice = self.read_schedule()["notice"]
        self.assertFalse(cached_notice["has_predownload"])
        self.assertIsNone(cached_notice["predownload_at"])
        self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now + 60)
        notice_fetch.assert_called_once()

    def test_notice_passed_predownload_falls_back_to_bundle(self):
        now = time.time()
        end = now + 86400
        self.write_schedule(self.calendar_versions(end, next_end=end + 30 * 86400), now=now)
        ref = schedule.ArticleRef(22, "3.8", "《鸣潮》3.8版本更新维护预告", now - 3600)
        parsed = schedule.AnnouncementSchedule(end, end + 7 * 3600, now - 60)
        notice_fetch = Mock(return_value=(ref, parsed))
        fetch, _send, _calendar, _notice = self.refresh(formal_bundle(), notice_fetch=notice_fetch, now=now)
        fetch.assert_called_once()
        notice_fetch.assert_called_once()

    def test_fetch_notice_limits_detail_requests_to_two_candidates(self):
        now = time.time()
        end = now + 86400
        menu = [
            {"articleId": 1, "articleTitle": "《鸣潮》3.8版本更新维护预告", "createTime": "2026-11-01 12:00:00"},
            {"articleId": 2, "articleTitle": "《鸣潮》3.9版本更新维护预告", "createTime": "2026-11-01 12:00:00"},
            {"articleId": 3, "articleTitle": "《鸣潮》4.0版本更新维护预告", "createTime": "2026-11-01 12:00:00"},
        ]
        calls = []

        def fake_request(url, **_kwargs):
            calls.append(url)
            if url == reminder.ARTICLE_MENU_URL:
                return menu
            return {}

        with patch.object(reminder, "request_json", side_effect=fake_request):
            result = reminder._fetch_notice(SOURCE, "3.8", end, now)
        self.assertIsNone(result)
        detail_calls = [url for url in calls if url != reminder.ARTICLE_MENU_URL]
        self.assertEqual(len(detail_calls), 2)
        self.assertIn("article/1.json", detail_calls[0])
        self.assertIn("article/2.json", detail_calls[1])

    def test_fetch_calendar_tries_mirrors_until_one_succeeds(self):
        good = {"3.7": {"start": "2026-11-01 04:00", "end": "2026-11-01 11:00"}}
        responses = iter([None, good])
        urls = []

        def fake_request(url, **_kwargs):
            urls.append(url)
            return next(responses)

        with patch.object(reminder, "request_json", side_effect=fake_request):
            windows = reminder._fetch_calendar_windows()
        self.assertIn("3.7", windows)
        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0], reminder.CALENDAR_URLS[0])
        self.assertEqual(urls[1], reminder.CALENDAR_URLS[1])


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
        manager.sync_files.side_effect = WWError("坏状态")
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
        result, remind, update_remind = self.invoke("sync")
        self.assertEqual(result.exit_code, 1)
        remind.assert_called_once_with(self.game, "sync")
        self.assertEqual(update_remind.call_args.args[1], "sync")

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
        self.assertIn("[鸣潮] 3.8.0 有可用更新！", output)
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
        self.assertIn("鸣潮有可用更新", output)
        self.assertIn("使用 ww predownload 下载", output)

    def test_reminder_text_includes_schedule_lines(self):
        from ww_manager.ui.reminder import incremental_reminder_text

        title, body = incremental_reminder_text(TARGET, ["下一版本：3.8", "预下载：2026-12-20 10:00（UTC+8）"])
        self.assertIn(TARGET, title)
        self.assertIn("使用 ww predownload 下载", body)
        self.assertIn("下一版本：3.8", body)
        self.assertIn("预下载：2026-12-20 10:00（UTC+8）", body)


class ScheduleHintTests(ReminderTestBase):
    def test_notice_hint_formats_target_predownload_and_maintenance(self):
        now = time.time()
        end = now + 86400
        notice = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": end,
            "maintenance_end": end + 7 * 3600,
            "predownload_at": end - 2 * 86400,
            "has_predownload": True,
            "fetched_at": now,
            "last_attempt_at": now,
        }
        self.write_schedule(self.calendar_versions(end), notice, now=now)
        hint = reminder.load_schedule_hint(self.game, "cn")
        assert hint is not None
        self.assertEqual(reminder.schedule_target_text(hint), "3.8")
        self.assertIn("（UTC+8）", reminder.schedule_predownload_text(hint))
        self.assertIn("~", reminder.schedule_maintenance_text(hint))
        self.assertTrue(any("下一版本：3.8" in line for line in reminder.schedule_hint_lines(hint)))

    def test_notice_without_predownload_marks_not_open(self):
        now = time.time()
        end = now + 86400
        notice = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": end,
            "maintenance_end": end + 7 * 3600,
            "has_predownload": False,
            "fetched_at": now,
            "last_attempt_at": now,
        }
        self.write_schedule(self.calendar_versions(end), notice, now=now)
        hint = reminder.load_schedule_hint(self.game, "cn")
        assert hint is not None
        self.assertEqual(reminder.schedule_predownload_text(hint), "未开启")
        self.assertIn("预下载：未开启", reminder.schedule_hint_lines(hint))

    def test_calendar_only_hint_omits_unknown_predownload(self):
        now = time.time()
        end = now + 86400
        self.write_schedule(self.calendar_versions(end, next_end=end + 30 * 86400), now=now)
        hint = reminder.load_schedule_hint(self.game, "cn")
        assert hint is not None
        self.assertEqual(reminder.schedule_target_text(hint), "3.8")
        self.assertEqual(reminder.schedule_predownload_text(hint), "")
        lines = reminder.schedule_hint_lines(hint)
        self.assertTrue(any("下一版本：3.8" in line for line in lines))
        self.assertFalse(any("预下载" in line for line in lines))
        self.assertIsNone(hint.maintenance_end)

    def test_missing_hint_produces_no_schedule_lines(self):
        self.assertIsNone(reminder.load_schedule_hint(self.game, "cn"))
        self.assertEqual(reminder.schedule_target_text(None), "")
        self.assertEqual(reminder.schedule_predownload_text(None), "")
        self.assertEqual(reminder.schedule_maintenance_text(None), "")
        self.assertEqual(reminder.schedule_hint_lines(None), [])


class DesktopNotificationToolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-notify-")
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / "desktop_notify.json"
        patcher = patch("ww_manager.base.notify._state_path", return_value=self.state)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_notify_send_command_uses_title_and_body(self):
        completed = Mock(returncode=0)
        with (
            patch("ww_manager.base.notify.platform.system", return_value="Linux"),
            patch("ww_manager.base.notify.shutil.which", return_value="/usr/bin/notify-send"),
            patch("ww_manager.base.notify.subprocess.run", return_value=completed) as run,
            patch("ww_manager.base.notify.time.time", return_value=1000.0),
        ):
            self.assertTrue(send_desktop_notification("[鸣潮] 3.8.0 有可用更新！", "使用 ww predownload 下载"))
        args = run.call_args.args[0]
        self.assertEqual(args[0], "/usr/bin/notify-send")
        self.assertIn("[鸣潮] 3.8.0 有可用更新！", args)
        self.assertIn("使用 ww predownload 下载", args)

    def test_desktop_notification_has_five_minute_cooldown(self):
        completed = Mock(returncode=0)
        with (
            patch("ww_manager.base.notify.platform.system", return_value="Linux"),
            patch("ww_manager.base.notify.shutil.which", return_value="/usr/bin/notify-send"),
            patch("ww_manager.base.notify.subprocess.run", return_value=completed) as run,
            patch("ww_manager.base.notify.time.time", side_effect=[1000.0, 1299.0, 1301.0]),
        ):
            self.assertTrue(send_desktop_notification("标题", "正文"))
            self.assertFalse(send_desktop_notification("标题", "正文"))
            self.assertTrue(send_desktop_notification("标题", "正文"))
        self.assertEqual(run.call_count, 2)

    def test_failed_notification_does_not_start_cooldown(self):
        with (
            patch("ww_manager.base.notify.platform.system", return_value="Linux"),
            patch("ww_manager.base.notify.shutil.which", return_value="/usr/bin/notify-send"),
            patch("ww_manager.base.notify.subprocess.run", return_value=Mock(returncode=1)) as run,
            patch("ww_manager.base.notify.time.time", return_value=1000.0),
        ):
            self.assertFalse(send_desktop_notification("标题", "正文"))
            self.assertFalse(send_desktop_notification("标题", "正文"))
        self.assertEqual(run.call_count, 2)

    def test_non_linux_skips_notification(self):
        with patch("ww_manager.base.notify.platform.system", return_value="Windows"):
            self.assertFalse(send_desktop_notification("标题", "正文"))


if __name__ == "__main__":
    unittest.main()
