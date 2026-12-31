"""ww serve --stdio 协议：信封、配置、状态、各命令分派与事件流。"""

import io
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import lang_default  # noqa: F401  固定界面语言
from typer.testing import CliRunner

from ww_manager import serve
from ww_manager.base import appconfig, settings
from ww_manager.base.errors import CodedError
from ww_manager.commands import runtime as runtime_commands
from ww_manager.config import APPID_TO_SERVER
from ww_manager.ui import progress as progress_ui

LINK = "https://aki-gm-resources.aki-game.com/aki/gacha/index.html#/record?record_id=abc"


def _lines(payloads: list[Any]) -> str:
    out = []
    for item in payloads:
        out.append(item if isinstance(item, str) else json.dumps(item, ensure_ascii=False))
    return "\n".join(out) + "\n"


def _run(payloads: list[Any], default_path: Path | None = None) -> list[dict]:
    out = io.StringIO()
    serve.run_serve(default_path, io.StringIO(_lines(payloads)), out)
    objects = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert objects and objects[0]["event"] == "ready", objects[:1]
    return objects[1:]


def _responses(objects: list[dict]) -> dict[Any, dict]:
    return {obj["id"]: obj for obj in objects if "ok" in obj}


def _events(objects: list[dict], kind: str) -> list[dict]:
    return [obj for obj in objects if obj.get("event") == kind]


class ServeTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ww-serve-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config_file = self.root / "config.json"
        self.game = self.root / "game"
        self.game.mkdir()
        for patcher in (
            patch.object(appconfig, "CONFIG_DIR", self.root),
            patch.object(appconfig, "CONFIG_FILE", self.config_file),
            patch.object(settings, "CONFIG_FILE", self.config_file),
            patch.object(serve, "CONFIG_FILE", self.config_file),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        settings._file_cache = None
        self.addCleanup(setattr, settings, "_file_cache", None)
        root = logging.getLogger()
        old_level = root.level
        root.setLevel(logging.INFO)
        self.addCleanup(root.setLevel, old_level)
        saved = {opt.env: os.environ.pop(opt.env) for opt in settings.OPTIONS if opt.env and opt.env in os.environ}
        self.addCleanup(os.environ.update, saved)


class EnvelopeTests(ServeTestBase):
    def test_ping_and_request_validation(self):
        objects = _run(
            [
                {"id": 1, "method": "ping"},
                "{bad json",
                {"method": "ping"},
                {"id": 2, "method": "ping", "params": []},
                {"id": 3, "method": "nope"},
            ]
        )
        responses = _responses(objects)
        self.assertEqual(responses[1]["result"]["protocol"], serve.PROTOCOL_VERSION)
        self.assertEqual(responses[1]["result"]["version"], serve.__version__)
        self.assertEqual(responses[2]["error"]["code"], "invalid_params")
        self.assertEqual(responses[3]["error"]["code"], "method_not_found")
        bad_lines = [obj for obj in objects if obj.get("id") is None and "ok" in obj]
        codes = {obj["error"]["code"] for obj in bad_lines}
        self.assertIn("invalid_request", codes)

    def test_malformed_action_is_rejected_without_stopping_server(self):
        objects = _run(
            [
                {"id": 1, "method": "resource", "params": {"action": []}},
                {"id": 2, "method": "clean", "params": {"action": {}}},
                {"id": 3, "method": "ping"},
            ]
        )
        responses = _responses(objects)
        self.assertEqual(responses[1]["error"]["code"], "invalid_params")
        self.assertEqual(responses[2]["error"]["code"], "invalid_params")
        self.assertTrue(responses[3]["ok"])

    def test_config_roundtrip(self):
        responses = _responses(
            _run(
                [
                    {"id": 1, "method": "config"},
                    {"id": 2, "method": "config", "params": {"key": "download.workers"}},
                ]
            )
        )
        keys = {item["key"] for item in responses[1]["result"]["items"]}
        self.assertIn("download.workers", keys)
        self.assertEqual(responses[2]["result"]["items"][0]["value"], 8)

        responses = _responses(
            _run([{"id": 3, "method": "config", "params": {"key": "download.workers", "value": 12}}])
        )
        self.assertEqual(responses[3]["result"]["items"][0]["value"], 12)
        self.assertTrue(responses[3]["result"]["changed"])

        responses = _responses(_run([{"id": 4, "method": "config", "params": {"key": "download.workers"}}]))
        self.assertEqual(responses[4]["result"]["items"][0]["value"], 12)
        self.assertEqual(responses[4]["result"]["items"][0]["source"], "config")

        responses = _responses(
            _run([{"id": 5, "method": "config", "params": {"key": "download.workers", "unset": True}}])
        )
        self.assertEqual(responses[5]["result"]["items"][0]["value"], 8)
        self.assertEqual(responses[5]["result"]["items"][0]["source"], "default")

        responses = _responses(_run([{"id": 6, "method": "config", "params": {"key": "no.such.key"}}]))
        self.assertEqual(responses[6]["error"]["code"], "config_error")


class StatusTests(ServeTestBase):
    def test_status_uses_structured_fields(self):
        app_id = next(iter(APPID_TO_SERVER))
        (self.game / "launcherDownloadConfig.json").write_text(
            json.dumps({"appId": app_id, "version": "3.8.0"}), encoding="utf-8"
        )
        state_file = self.game / ".ww_manager" / "state.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text(
            json.dumps({"active_tier": "hd", "versions": {"common": "3.8.0"}, "incomplete": ["common"]}),
            encoding="utf-8",
        )
        with patch.object(serve, "load_app_config", return_value={"latest_available_version": "9.9.9"}):
            objects = _run(
                [
                    {"id": 1, "method": "status"},
                    {"id": 2, "method": "status", "params": {"game_path": str(self.game)}},
                ],
                default_path=self.game,
            )
        responses = _responses(objects)
        result = responses[1]["result"]
        self.assertEqual(result["server"], APPID_TO_SERVER[app_id])
        self.assertEqual(result["game_version"], "3.8.0")
        self.assertEqual(result["active_tier"], "hd")
        self.assertEqual(result["incomplete"], ["common"])
        self.assertEqual(result["latest_tool_version"], "9.9.9")
        self.assertTrue(result["update_available"])
        self.assertIsInstance(result["disk_free_bytes"], int)
        self.assertIsInstance(result["cache_bytes"], int)
        self.assertEqual(result["game_dir"], str(self.game.resolve()))
        self.assertEqual(responses[2]["result"]["game_version"], "3.8.0")
        with patch.object(serve, "load_app_config", return_value={"latest_available_version": serve.__version__}):
            current = _responses(_run([{"id": 1, "method": "status", "params": {"game_path": str(self.game)}}]))[1][
                "result"
            ]
        self.assertEqual(current["latest_tool_version"], serve.__version__)
        self.assertFalse(current["update_available"])

    def test_status_detects_official_directory_without_launcher_fields(self):
        sdk = self.game / "Client/Binaries/Win64/ThirdParty/KrPcSdk_Mainland/KRSDKRes/KRSDKConfig.json"
        sdk.parent.mkdir(parents=True)
        sdk.write_text(
            json.dumps({"KR_GameVersion": "4.0.0", "KR_ChannelName": "official_PC"}),
            encoding="utf-8",
        )
        (self.game / "launcherDownloadConfig.json").write_text(
            json.dumps({"bundles": {"SD": {"version": "4.0.0"}}}),
            encoding="utf-8",
        )
        (self.game / "Client/Content/SD").mkdir(parents=True)
        (self.game / "Client/Content/SD/data.pak").write_bytes(b"x")
        result = _responses(_run([{"id": 1, "method": "status", "params": {"game_path": str(self.game)}}]))[1]["result"]
        self.assertEqual(result["game_version"], "4.0.0")
        self.assertEqual(result["server"], "cn")
        self.assertEqual(result["active_tier"], "sd")

    def test_check_updates_uses_current_version_without_update(self):
        app_id = next(iter(APPID_TO_SERVER))
        (self.game / "launcherDownloadConfig.json").write_text(
            json.dumps({"appId": app_id, "version": "4.0.0"}), encoding="utf-8"
        )
        with (
            patch.object(
                serve.incremental_reminder,
                "check_game_update",
                return_value={"available": False, "target_version": None},
            ),
            patch.object(serve.update_reminder, "refresh_latest_version", return_value=serve.__version__),
        ):
            result = _responses(_run([{"id": 1, "method": "check_updates", "params": {"game_path": str(self.game)}}]))[
                1
            ]["result"]
        self.assertFalse(result["game_update_available"])
        self.assertEqual(result["game_latest_version"], "4.0.0")
        self.assertEqual(result["game_update_release_kind"], "unknown")
        self.assertEqual(result["game_update_apply_policy"], "none")

    def test_check_updates_keeps_available_target_version(self):
        app_id = next(iter(APPID_TO_SERVER))
        (self.game / "launcherDownloadConfig.json").write_text(
            json.dumps({"appId": app_id, "version": "4.0.0"}), encoding="utf-8"
        )
        with (
            patch.object(
                serve.incremental_reminder,
                "check_game_update",
                return_value={
                    "available": True,
                    "target_version": "4.1.0",
                    "predownload": True,
                    "cached": True,
                    "release_kind": "patch",
                    "apply_policy": "wait_until_maintenance",
                },
            ),
            patch.object(serve.update_reminder, "refresh_latest_version", return_value=serve.__version__),
        ):
            result = _responses(_run([{"id": 1, "method": "check_updates", "params": {"game_path": str(self.game)}}]))[
                1
            ]["result"]
        self.assertTrue(result["game_update_available"])
        self.assertEqual(result["game_latest_version"], "4.1.0")
        self.assertTrue(result["game_update_predownload"])
        self.assertTrue(result["game_update_cached"])
        self.assertEqual(result["game_update_release_kind"], "patch")
        self.assertEqual(result["game_update_apply_policy"], "wait_until_maintenance")

    def test_missing_game_path(self):
        objects = _run([{"id": 1, "method": "status"}])
        self.assertEqual(_responses(objects)[1]["error"]["code"], "game_path_missing")
        objects = _run([{"id": 1, "method": "status", "params": {"game_path": str(self.root / "nope")}}])
        self.assertEqual(_responses(objects)[1]["error"]["code"], "path_not_found")


class FakeManager:
    def __init__(self, path: Path, server: str):
        self.game_folder = path
        self.server_type = server
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        self.tier_status = [{"tier": "hd", "version": "3.8.0", "state": "installed", "present": True, "active": True}]
        self.resource_state: dict[str, Any] = {"active_tier": "hd", "incomplete": []}
        self.written_json: list[tuple[Any, dict[str, Any]]] = []

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((name, args, kwargs))

    def _read_resource_state(self):
        return dict(self.resource_state)

    def _write_local_json(self, target: Any, data: dict[str, Any]) -> None:
        self.resource_state = dict(data)
        self.written_json.append((target, data))

    def resource_tier_status(self):
        return self.tier_status

    def download_resource_tier(self, *args, **kwargs):
        self._record("download_resource_tier", *args, **kwargs)

    def use_resource_tier(self, tier):
        self._record("use_resource_tier", tier)
        row = next((item for item in self.tier_status if item["tier"] == tier), None)
        if row is None or row.get("state") != "installed":
            raise CodedError("tier_not_installed", f"tier is not fully installed: {tier}")
        state = self._read_resource_state()
        state["active_tier"] = tier
        self._write_local_json(".ww_manager/state.json", state)

    def remove_resource_tier(self, *args, **kwargs):
        self._record("remove_resource_tier", *args, **kwargs)

    def download_full(self, *args, **kwargs):
        self._record("download_full", *args, **kwargs)
        logging.getLogger("WW_Manager").info("download full called")
        progress = progress_ui.create_download_progress()
        with progress:
            task = progress.add_task("Total Download", total=100)
            progress.update(task, completed=40)
            progress.remove_task(task)

    def remind_resource_tiers(self):
        self._record("remind_resource_tiers")

    def report_checkout_cache_usage(self):
        self._record("report_checkout_cache_usage")

    def checkout_cache_usage(self):
        return (1, 2, 3)

    def checkout(self, *args, **kwargs):
        self._record("checkout", *args, **kwargs)

    def sync_files(self, *args, **kwargs):
        self._record("sync_files", *args, **kwargs)

    def verify_new_version(self, *args, **kwargs):
        self._record("verify_new_version", *args, **kwargs)
        return False

    def download_incremental(self, *args, **kwargs):
        self._record("download_incremental", *args, **kwargs)
        return True

    def apply_incremental(self, *args, **kwargs):
        self._record("apply_incremental", *args, **kwargs)
        return True


class OperationTests(ServeTestBase):
    def use_fake_manager(self) -> FakeManager:
        manager = FakeManager(self.game, "cn")
        patcher = patch.object(serve, "WGameManager", return_value=manager)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.manager = manager
        return manager

    def test_resource_actions_and_confirmation(self):
        manager = self.use_fake_manager()
        with patch.object(serve, "detect_server", return_value="cn"):
            objects = _run(
                [
                    {"id": 1, "method": "resource", "params": {"game_path": str(self.game)}},
                    {
                        "id": 2,
                        "method": "resource",
                        "params": {
                            "game_path": str(self.game),
                            "action": "install",
                            "tier": "HD",
                            "force_md5": True,
                            "config_url": "https://x",
                            "force": True,
                        },
                    },
                    {
                        "id": 3,
                        "method": "resource",
                        "params": {"game_path": str(self.game), "action": "remove", "tier": "hd"},
                    },
                    {
                        "id": 4,
                        "method": "resource",
                        "params": {"game_path": str(self.game), "action": "remove", "tier": "hd", "confirmed": True},
                    },
                    {"id": 5, "method": "resource", "params": {"game_path": str(self.game), "action": "bad"}},
                ]
            )
        responses = _responses(objects)
        self.assertEqual(responses[1]["result"]["tiers"][0]["tier"], "hd")
        self.assertEqual(responses[2]["result"]["installed"], True)
        self.assertEqual(responses[3]["error"]["code"], "confirmation_required")
        self.assertEqual(responses[4]["result"]["removed"], True)
        self.assertEqual(responses[5]["error"]["code"], "invalid_params")
        self.assertIn(
            (
                "download_resource_tier",
                ("hd",),
                {"config_url": "https://x", "force_check_md5": True, "force_space": True},
            ),
            manager.calls,
        )
        self.assertIn(("remove_resource_tier", ("hd",), {}), manager.calls)

    def test_resource_use_requires_installed_tier_and_persists_selection(self):
        manager = self.use_fake_manager()
        manager.tier_status.append(
            {"tier": "sd", "version": "", "state": "unverified", "present": True, "active": False}
        )
        with patch.object(serve, "detect_server", return_value="cn"):
            objects = _run(
                [
                    {
                        "id": 1,
                        "method": "resource",
                        "params": {"game_path": str(self.game), "action": "use", "tier": "SD"},
                    },
                    {
                        "id": 2,
                        "method": "resource",
                        "params": {"game_path": str(self.game), "action": "use", "tier": "HD"},
                    },
                ]
            )
        responses = _responses(objects)
        self.assertEqual(responses[1]["error"]["code"], "tier_not_installed")
        self.assertEqual(responses[2]["result"], {"tier": "hd", "active": True})
        self.assertEqual(manager.resource_state["active_tier"], "hd")
        self.assertEqual(manager.written_json[-1][1]["active_tier"], "hd")

    def test_launch_uses_run_ww_and_reports_process(self):
        script = self.root / "fake_run_ww"
        script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
        env = {
            "WW_RUN_WW": str(script),
            "XDG_DATA_HOME": str(self.root / "data"),
        }
        with patch.dict(os.environ, env, clear=False):
            objects = _run(
                [{"id": 1, "method": "launch", "params": {"game_path": str(self.game)}}],
                default_path=self.game,
            )
        response = _responses(objects)[1]
        self.assertTrue(response["ok"], response)
        self.assertTrue(response["result"]["started"])
        self.assertIsInstance(response["result"]["pid"], int)
        self.assertEqual(response["result"]["launcher"], str(script.resolve()))
        self.assertTrue((self.root / "data" / "ww-linux" / "logs").is_dir())

    def test_launch_reports_missing_run_ww(self):
        with (
            patch.dict(os.environ, {"WW_RUN_WW": "", "HOME": str(self.root)}, clear=False),
            patch.object(runtime_commands.shutil, "which", return_value=None),
        ):
            objects = _run(
                [{"id": 1, "method": "launch", "params": {"game_path": str(self.game)}}],
                default_path=self.game,
            )
        self.assertEqual(_responses(objects)[1]["error"]["code"], "runtime_not_found")

    def test_setup_linux_check_and_run(self):
        setup_script = self.root / "setup-linux.sh"
        setup_script.write_text("#!/bin/sh\necho setup line\n", encoding="utf-8")
        fake_run_ww = self.root / "run_ww"
        fake_run_ww.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_run_ww.chmod(0o755)
        env = {
            "WW_SETUP_LINUX_SCRIPT": str(setup_script),
            "WW_RUN_WW": str(fake_run_ww),
        }
        requests = [
            {"id": 1, "method": "setup_linux", "params": {"action": "check", "game_path": str(self.game)}},
            {
                "id": 2,
                "method": "setup_linux",
                "params": {"action": "run", "game_path": str(self.game), "yes": True, "check_only": True},
            },
        ]
        with patch.dict(os.environ, env, clear=False):
            objects = _run(requests, default_path=self.game)
        responses = _responses(objects)
        check = responses[1]["result"]
        self.assertTrue(check["script_exists"])
        self.assertTrue(check["run_ww_exists"])
        self.assertTrue(check["game_exists"])
        self.assertEqual(check["script"], str(setup_script.resolve()))
        self.assertTrue(responses[2]["ok"], responses[2])
        self.assertEqual(responses[2]["result"]["success"], True)
        logs = [event for event in _events(objects, "log") if event["message"] == "setup line"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["id"], 2)

    def test_unknown_handler_error_returns_internal_error(self):
        manager = self.use_fake_manager()
        with (
            patch.object(serve, "detect_server", return_value="cn"),
            patch.object(manager, "download_full", side_effect=RuntimeError("boom")),
        ):
            objects = _run([{"id": 7, "method": "download", "params": {"game_path": str(self.game), "server": "cn"}}])
        self.assertEqual(_responses(objects)[7]["error"], {"code": "internal_error", "message": "boom"})

    def test_download_emits_log_and_progress_events(self):
        self.use_fake_manager()
        objects = _run(
            [
                {
                    "id": 9,
                    "method": "download",
                    "params": {"game_path": str(self.game), "server": "cn", "tier": "hd"},
                }
            ]
        )
        self.assertTrue(_responses(objects)[9]["ok"])
        logs = [event for event in _events(objects, "log") if event["message"] == "download full called"]
        self.assertTrue(logs)
        self.assertEqual(logs[0]["id"], 9)
        progress = _events(objects, "progress")
        labels = {event["label"] for event in progress}
        self.assertIn("Total Download", labels)
        removed = [event for event in progress if event["state"] == "removed"]
        self.assertTrue(removed)
        self.assertEqual(removed[0]["completed"], 40.0)
        self.assertEqual(removed[0]["total"], 100.0)
        self.assertEqual(removed[0]["id"], 9)

    def test_checkout_and_predownload_and_download_validation(self):
        manager = self.use_fake_manager()
        with (
            patch.object(serve, "detect_server", return_value="cn"),
            patch.object(serve, "resolve_checkout_cache_mode", return_value="full"),
            patch.object(serve.incremental_reminder, "load_schedule_hint", return_value=None),
        ):
            objects = _run(
                [
                    {
                        "id": 1,
                        "method": "checkout",
                        "params": {
                            "game_path": str(self.game),
                            "server": "bilibili",
                            "force_sync": True,
                            "force": True,
                        },
                    },
                    {
                        "id": 2,
                        "method": "predownload",
                        "params": {"game_path": str(self.game), "action": "apply"},
                    },
                    {
                        "id": 3,
                        "method": "predownload",
                        "params": {"game_path": str(self.game), "action": "apply", "confirmed": True, "force": True},
                    },
                    {
                        "id": 4,
                        "method": "predownload",
                        "params": {"game_path": str(self.game), "config_url": "https://cfg"},
                    },
                    {"id": 5, "method": "download", "params": {"game_path": str(self.game)}},
                    {
                        "id": 6,
                        "method": "checkout",
                        "params": {"game_path": str(self.game), "server": "cn", "cache_mode": "bad"},
                    },
                    {
                        "id": 7,
                        "method": "predownload",
                        "params": {"game_path": str(self.game), "action": []},
                    },
                ]
            )
        responses = _responses(objects)
        self.assertEqual(responses[1]["result"]["cache_mode"], "full")
        self.assertEqual(responses[1]["result"]["cache_usage"], {"files": 1, "logical": 2, "exclusive": 3})
        self.assertEqual(responses[2]["error"]["code"], "confirmation_required")
        self.assertEqual(responses[3]["result"], {"success": True, "action": "apply"})
        self.assertEqual(responses[4]["result"], {"success": True, "action": "download"})
        self.assertEqual(responses[5]["error"]["code"], "invalid_params")
        self.assertEqual(responses[6]["error"]["code"], "invalid_params")
        self.assertEqual(responses[7]["error"]["code"], "invalid_params")
        self.assertIn(
            ("checkout", ("bilibili",), {"force_sync": True, "force_space": True, "cache_mode": "full"}),
            manager.calls,
        )
        self.assertIn(("report_checkout_cache_usage", (), {}), manager.calls)

    def test_sync_verify_and_update(self):
        manager = self.use_fake_manager()
        with patch.object(serve, "detect_server", return_value="cn"):
            objects = _run(
                [
                    {
                        "id": 1,
                        "method": "sync",
                        "params": {"game_path": str(self.game), "recheck": True},
                    },
                    {
                        "id": 2,
                        "method": "sync",
                        "params": {"game_path": str(self.game), "new": True},
                    },
                ]
            )
        responses = _responses(objects)
        self.assertTrue(responses[1]["result"]["success"])
        self.assertEqual(responses[2]["error"]["code"], "verify_failed")
        self.assertIn(("sync_files", (), {"force_check_md5": True, "force_space": False}), manager.calls)
        self.assertIn(("verify_new_version", (), {"force_space": False}), manager.calls)

        with (
            patch.object(serve.update_commands, "find_source_repo", return_value=self.root),
            patch.object(serve.update_commands, "update_source", return_value=True),
        ):
            objects = _run([{"id": 1, "method": "update"}])
        self.assertEqual(
            _responses(objects)[1]["result"], {"method": "source", "success": True, "repo": str(self.root)}
        )
        with (
            patch.object(serve.update_commands, "find_source_repo", return_value=None),
            patch.object(serve.update_commands, "installed_by_aur", return_value=False),
            patch.object(serve.update_commands, "update_uv_tool", return_value=None),
        ):
            objects = _run([{"id": 1, "method": "update"}])
        self.assertEqual(_responses(objects)[1]["result"]["method"], "unknown")

    def test_update_emits_log_events_and_reports_uv(self):
        with (
            patch.object(serve.update_commands, "find_source_repo", return_value=None),
            patch.object(serve.update_commands, "installed_by_aur", return_value=False),
            patch.object(serve.update_commands, "update_uv_tool", return_value=True),
        ):
            objects = _run([{"id": 1, "method": "update"}])
        self.assertEqual(_responses(objects)[1]["result"], {"method": "uv", "success": True})
        messages = [event["message"] for event in _events(objects, "log")]
        self.assertIn("开始检测更新环境...", messages)
        self.assertIn("uv 更新指令已执行。", messages)

    def test_log(self):
        log_dir = self.game / "Client" / "Saved" / "Logs"
        log_dir.mkdir(parents=True)
        log_file = log_dir / "Client.log"
        log_file.write_text(f"line {LINK}\n", encoding="utf-8")
        objects = _run(
            [
                {"id": 1, "method": "log", "params": {"game_path": str(self.game)}},
                {"id": 2, "method": "log", "params": {"game_path": str(self.root)}},
            ]
        )
        responses = _responses(objects)
        self.assertEqual(responses[1]["result"], {"found": True, "url": LINK, "reason": None})
        self.assertEqual(responses[2]["result"]["found"], False)
        self.assertEqual(responses[2]["result"]["reason"], "log_missing")


class CleanTests(ServeTestBase):
    def test_clean_list_and_delete_with_confirmation(self):
        game = self.game
        (game / ".ww_manager" / "download").mkdir(parents=True)
        pending = game / ".ww_manager" / "download" / "pending.bin"
        pending.write_text("data", encoding="utf-8")
        with patch.object(serve, "detect_server", side_effect=lambda path, default="cn": default):
            objects = _run(
                [
                    {"id": 1, "method": "clean", "params": {"game_path": str(game)}},
                    {
                        "id": 2,
                        "method": "clean",
                        "params": {"game_path": str(game), "action": "delete", "key": "download:pending"},
                    },
                    {
                        "id": 3,
                        "method": "clean",
                        "params": {
                            "game_path": str(game),
                            "action": "delete",
                            "key": "download:pending",
                            "confirmed": True,
                        },
                    },
                    {
                        "id": 4,
                        "method": "clean",
                        "params": {"game_path": str(game), "action": "delete", "key": "nope", "confirmed": True},
                    },
                ]
            )
        responses = _responses(objects)
        categories = {item["key"]: item for item in responses[1]["result"]["categories"]}
        targets = {item["key"]: item for item in categories["downloads"]["targets"]}
        self.assertIn("download:pending", targets)
        self.assertEqual(targets["download:pending"]["blocked"], None)
        self.assertEqual(responses[2]["error"]["code"], "confirmation_required")
        self.assertTrue(responses[3]["result"]["removed"])
        self.assertFalse(pending.exists())
        self.assertEqual(responses[4]["error"]["code"], "not_found")
        empty = _responses(
            _run(
                [
                    {
                        "id": 1,
                        "method": "clean",
                        "params": {
                            "game_path": str(game),
                            "action": "delete",
                            "key": "download:pending",
                            "confirmed": True,
                        },
                    }
                ]
            )
        )[1]
        self.assertEqual(empty["error"]["code"], "target_blocked")

    def test_uninstall_requires_server_name(self):
        game = self.game
        (game / ".ww_manager" / "diff_cache" / "cn").mkdir(parents=True)
        body = game / "Client"
        body.mkdir()
        (body / "game.exe").write_text("x", encoding="utf-8")
        with patch.object(serve, "detect_server", side_effect=lambda path, default="cn": "cn"):
            objects = _run(
                [
                    {"id": 1, "method": "clean", "params": {"game_path": str(game)}},
                    {
                        "id": 2,
                        "method": "clean",
                        "params": {
                            "game_path": str(game),
                            "action": "delete",
                            "key": "uninstall:cn",
                            "confirmed": True,
                        },
                    },
                    {
                        "id": 3,
                        "method": "clean",
                        "params": {
                            "game_path": str(game),
                            "action": "delete",
                            "key": "uninstall:cn",
                            "confirmed": True,
                            "confirm_server": "cn",
                        },
                    },
                ]
            )
        responses = _responses(objects)
        categories = {item["key"]: item for item in responses[1]["result"]["categories"]}
        keys = {item["key"] for item in categories["servers"]["targets"]}
        self.assertIn("uninstall:cn", keys)
        self.assertEqual(responses[2]["error"]["code"], "confirmation_required")
        self.assertTrue(responses[3]["result"]["removed"])
        self.assertFalse(body.exists())
        self.assertTrue((game / ".ww_manager").exists())

    def test_active_server_target_is_blocked(self):
        game = self.game
        (game / ".ww_manager" / "diff_cache" / "cn").mkdir(parents=True)
        (game / ".ww_manager" / "diff_cache" / "bilibili").mkdir(parents=True)
        with patch.object(serve, "detect_server", side_effect=lambda path, default="cn": "cn"):
            objects = _run(
                [
                    {
                        "id": 1,
                        "method": "clean",
                        "params": {
                            "game_path": str(game),
                            "action": "delete",
                            "key": "server:cn",
                            "confirmed": True,
                        },
                    }
                ]
            )
        self.assertEqual(_responses(objects)[1]["error"]["code"], "target_blocked")


class CliServeTests(ServeTestBase):
    def test_cli_serve_with_path_keeps_stdout_pure_json_and_does_not_persist_path(self):
        from ww_manager.cli import app

        runner = CliRunner(env={"COLUMNS": "120", "TERM": "dumb", "NO_COLOR": "1"})
        with (
            patch("ww_manager.cli._auto_install_completion") as auto,
            patch("ww_manager.cli.check_pypi_version_silent") as check,
            patch("ww_manager.cli.settings.set_value") as set_value,
            patch("ww_manager.cli.load_app_config", return_value={}),
        ):
            result = runner.invoke(
                app,
                ["--path", str(self.game), "serve", "--stdio"],
                input='{"id":1,"method":"ping"}\n',
            )
        self.assertEqual(result.exit_code, 0, result.output)
        lines = [json.loads(line) for line in result.output.splitlines() if line.strip()]
        self.assertEqual(lines[0]["event"], "ready")
        self.assertEqual(lines[1]["id"], 1)
        self.assertTrue(lines[1]["ok"])
        auto.assert_not_called()
        check.assert_not_called()
        set_value.assert_not_called()


class ProgressSinkTests(unittest.TestCase):
    def test_event_progress_emits_lifecycle(self):
        events: list[dict] = []
        progress_ui.set_progress_sink(events.append)
        try:
            progress = progress_ui.EventProgress()
            task = progress.add_task("[cyan]hello[/cyan]", total=10)
            progress.update(task, completed=5)
            progress.remove_task(task)
        finally:
            progress_ui.set_progress_sink(None)
        self.assertEqual([event["state"] for event in events], ["added", "updated", "removed"])
        self.assertEqual(events[0]["label"], "hello")
        self.assertEqual(events[1]["completed"], 5.0)
        self.assertEqual(events[2]["total"], 10.0)


if __name__ == "__main__":
    unittest.main()
