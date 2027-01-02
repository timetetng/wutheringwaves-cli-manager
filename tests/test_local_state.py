"""游戏目录原生文件识别：不依赖 .ww_manager 也能得到版本、服务器与档位。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from ww_manager.cli import app
from ww_manager.core import WGameManager
from ww_manager.game.local_state import detect_local_state


class LocalStateTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-local-state-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, relative, payload):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, bytes):
            path.write_bytes(payload)
        elif isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def sdk(self, version, channel, package, global_server=False):
        folder = "KrPcSdk_Global" if global_server else "KrPcSdk_Mainland"
        self.write(
            f"Client/Binaries/Win64/ThirdParty/{folder}/KRSDKRes/KRSDKConfig.json",
            {"KR_GameVersion": version, "KR_ChannelName": channel, "KR_PackageName": package},
        )

    def launcher_config(self, version, app_id, tier=None):
        payload = {"version": version, "appId": app_id}
        if tier:
            payload["bundles"] = {
                tier.upper(): {"version": version, "resourcePacks": ["common", tier]},
            }
        self.write("launcherDownloadConfig.json", payload)

    def test_official_sd_bilibili_latest(self):
        self.sdk("4.0.0", "bilibili_PC", "com.kurogame.mingchao.bilibili")
        self.launcher_config("4.0.0", "10004", "sd")
        self.write("launcherDownloadConfig/sd.json", {"packName": "sd", "version": "4.0.0"})
        self.write("Client/Content/SD/pakchunk1-SD-WindowsNoEditor.pak", b"x")

        state = detect_local_state(self.root)

        self.assertEqual(state.version, "4.0.0")
        self.assertEqual(state.server, "bilibili")
        self.assertEqual(state.active_tier, "sd")
        self.assertEqual(state.installed_tiers, {"sd": "4.0.0"})

    def test_official_hd_cn_older_version(self):
        self.sdk("3.9.0", "official_PC", "com.kurogame.mingchao")
        self.launcher_config("3.9.0", "10003", "hd")
        self.write("Client/Content/HD/pakchunk1-HD-WindowsNoEditor.pak", b"x")

        state = detect_local_state(self.root)

        self.assertEqual(state.version, "3.9.0")
        self.assertEqual(state.server, "cn")
        self.assertEqual(state.active_tier, "hd")
        self.assertEqual(state.installed_tiers, {"hd": "3.9.0"})

    def test_official_global_older_version(self):
        self.sdk("3.8.0", "global_PC", "com.kurogame.mingchao.global", global_server=True)
        self.write("Client/Content/HD/pakchunk1-HD-WindowsNoEditor.pak", b"x")

        state = detect_local_state(self.root)

        self.assertEqual(state.version, "3.8.0")
        self.assertEqual(state.server, "global")
        self.assertEqual(state.active_tier, "hd")

    def test_empty_directory_has_no_version_or_server(self):
        state = detect_local_state(self.root)

        self.assertIsNone(state.version)
        self.assertIsNone(state.server)
        self.assertEqual(state.active_tier, "hd")
        self.assertEqual(state.installed_tiers, {})

    def test_version_falls_back_to_resource_directories(self):
        self.write("Client/Saved/Resources/Video/sd/4.0.0/VideoManifest.json", "{}")
        self.write("Client/Saved/Resources/4.0.0/ResManifest/a.txt", "x")
        self.write("Client/Content/SD/pakchunk1-SD-WindowsNoEditor.pak", b"x")

        state = detect_local_state(self.root)

        self.assertEqual(state.version, "4.0.0")
        self.assertEqual(state.active_tier, "sd")

    def test_launcher_config_version_precedes_sdk_version(self):
        self.sdk("4.0.2", "official_PC", "com.kurogame.mingchao")
        self.launcher_config("4.0.3", "10003", "hd")
        self.write("Client/Content/HD/pakchunk1-HD-WindowsNoEditor.pak", b"x")

        state = detect_local_state(self.root)

        self.assertEqual(state.version, "4.0.3")

    def test_server_falls_back_to_app_id(self):
        self.write("launcherDownloadConfig.json", {"version": "4.0.0", "appId": "50004"})

        state = detect_local_state(self.root)

        self.assertEqual(state.server, "global")

    def test_manager_without_state_uses_detected_tier_and_versions(self):
        self.sdk("4.0.0", "bilibili_PC", "com.kurogame.mingchao.bilibili")
        self.launcher_config("4.0.0", "10004", "sd")
        self.write("launcherDownloadConfig/sd.json", {"packName": "sd", "version": "4.0.0"})
        self.write("Client/Content/SD/pakchunk1-SD-WindowsNoEditor.pak", b"x")

        manager = WGameManager(self.root, "bilibili")

        self.assertEqual(manager.current_resource_tier(), "sd")
        self.assertEqual(manager.resource_pack_version("common"), "4.0.0")
        self.assertEqual(manager.resource_pack_version("sd"), "4.0.0")
        self.assertIsNone(manager.resource_pack_version("hd"))
        self.assertFalse((self.root / ".ww_manager").exists())

    def test_status_reads_native_files_without_creating_tool_dir(self):
        self.sdk("4.0.0", "bilibili_PC", "com.kurogame.mingchao.bilibili")
        self.launcher_config("4.0.0", "10004", "sd")
        self.write("launcherDownloadConfig/sd.json", {"packName": "sd", "version": "4.0.0"})
        self.write("Client/Content/SD/pakchunk1-SD-WindowsNoEditor.pak", b"x")

        with (
            patch("ww_manager.cli.get_game_path", return_value=self.root),
            patch("ww_manager.cli._auto_install_completion"),
            patch("ww_manager.cli.setup_logging"),
            patch("ww_manager.cli.threading.Thread"),
            patch("ww_manager.cli.load_app_config", return_value={}),
            patch("ww_manager.cli.settings.set_value"),
            patch("ww_manager.cli.incremental_reminder.load_schedule_hint", return_value=None),
        ):
            result = CliRunner().invoke(app, ["status"])

        self.assertEqual(result.exit_code, 0, result.output)
        for text in ("4.0.0", "bilibili", "SD · 流畅"):
            self.assertIn(text, result.output)
        self.assertFalse((self.root / ".ww_manager").exists())
