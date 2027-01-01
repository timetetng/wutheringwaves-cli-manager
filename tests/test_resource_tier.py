#!/usr/bin/env python3
"""档位生命周期与通用下载器回归测试；仅访问本地 HTTP，所有文件位于临时目录。

运行：uv run python -m unittest discover -s tests -p test_resource_tier.py -v
"""

import copy
import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from typer.testing import CliRunner

from ww_manager.base.download import download_single_file
from ww_manager.base.errors import CodedError
from ww_manager.base.paths import TIER_CONTENT_DIRS, tier_content_dir
from ww_manager.base.verify import check_files
from ww_manager.cli import app
from ww_manager.commands import resource as resource_cmd
from ww_manager.commands.resource_updates import ResourceUpdater
from ww_manager.config import resource_config_urls
from ww_manager.core import ConfigError, DiskSpaceError, NetworkError, WGameManager
from ww_manager.game import hashes
from ww_manager.game.hashes import MD5Cache
from ww_manager.game.tiers import (
    DEFAULT_TIER,
    RESOURCE_TIERS,
    TIER_INSTALLED,
    TIER_MENU_ORDER,
    TIER_MISSING,
    TIER_NAMES,
    TIER_STATE_LABELS,
    TIER_UNFINISHED,
    TIER_UNVERIFIED,
    tier_state_label,
)
from ww_manager.ui.menu import MenuOption
from ww_manager.ui.progress import create_download_progress

GOOD = b"official-resource-content"
DEST = "Client/Content/UHD/test.pak"


def md5(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def item(dest=DEST, data=GOOD):
    return {"dest": dest, "size": len(data), "md5": md5(data)}


class CDNServer(ThreadingHTTPServer):
    resources: list
    requests: list


class LocalCDN(BaseHTTPRequestHandler):
    """支持 Range、忽略 Range、错误 Range、错误数据与 404。"""

    def log_message(self, format: str, *args):
        pass

    def do_GET(self):
        assert isinstance(self.server, CDNServer)
        self.server.requests.append((self.path, self.headers.get("Range")))
        if self.path == "/manifest.json":
            payload = json.dumps({"resource": self.server.resources}).encode()
        elif self.path in ("/missing", "/files/Client/Content/UHD/missing.pak"):
            self.send_error(404)
            return
        else:
            payload = b"x" * len(GOOD) if self.path == "/corrupt" else GOOD
        offset = 0
        header = self.headers.get("Range")
        if header and self.path != "/ignore-range":
            offset = int(header.split("=")[1].split("-")[0])
            self.send_response(206)
            start = offset + 1 if self.path == "/wrong-range" else offset
            self.send_header("Content-Range", f"bytes {start}-{len(payload) - 1}/{len(payload)}")
        else:
            self.send_response(200)
        self.send_header("Content-Length", str(len(payload) - offset))
        self.end_headers()
        self.wfile.write(payload[offset:])


class UseResourceTierTests(unittest.TestCase):
    def test_switches_only_to_fully_installed_tier(self):
        state = {"active_tier": "hd", "incomplete": []}
        writes = []

        def write(relative, data):
            writes.append((relative, dict(data)))
            state.clear()
            state.update(data)

        deps = SimpleNamespace(
            _validate_tier=lambda tier: tier.lower(),
            resource_tier_status=lambda: [
                {"tier": "sd", "state": "installed", "version": "3.8.0"},
                {"tier": "hd", "state": "unfinished", "version": "3.8.0"},
            ],
            _read_resource_state=lambda: dict(state),
            _write_local_json=write,
        )
        with self.assertRaises(CodedError) as caught:
            resource_cmd.use_resource_tier(deps, "HD")
        self.assertEqual(caught.exception.code, "tier_not_installed")
        self.assertEqual(writes, [])
        resource_cmd.use_resource_tier(deps, "SD")
        self.assertEqual(state["active_tier"], "sd")
        self.assertEqual(writes[-1][1]["active_tier"], "sd")


class TierTableConsistencyTests(unittest.TestCase):
    """档位集合只该有一处定义：目录表 + 顺序/中文名三张表必须互相相容。"""

    def test_tier_tables_agree(self):
        self.assertEqual(set(TIER_CONTENT_DIRS), set(RESOURCE_TIERS))
        self.assertEqual(set(TIER_MENU_ORDER), set(RESOURCE_TIERS))
        self.assertEqual(set(TIER_NAMES), set(RESOURCE_TIERS))
        self.assertEqual(len(TIER_MENU_ORDER), len(RESOURCE_TIERS), "菜单顺序不能漏项或重复")

    def test_default_tier_is_first_in_resource_tiers(self):
        # 没有任何地方「选过档位」时用的就是 RESOURCE_TIERS[0]。
        self.assertEqual(RESOURCE_TIERS[0], DEFAULT_TIER)

    def test_every_state_code_has_a_label(self):
        # 业务判断只认状态码，文案改动不能影响判断；缺项说明新加了状态却没配文案。
        for code in (TIER_INSTALLED, TIER_UNFINISHED, TIER_UNVERIFIED, TIER_MISSING):
            self.assertIn(code, TIER_STATE_LABELS)
        self.assertEqual(len(TIER_STATE_LABELS), 4)
        self.assertEqual(tier_state_label("weird-code"), "weird-code", "未知状态要原样露出，不能静默成空")

    def test_content_dirs_match_tier_names(self):
        for tier, directory in TIER_CONTENT_DIRS.items():
            self.assertEqual(directory, f"Client/Content/{tier.upper()}")
            self.assertEqual(tier_content_dir(tier), directory)


class ResourceTierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = CDNServer(("127.0.0.1", 0), LocalCDN)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ww-resource-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server.resources = [item()]
        self.server.requests = []
        self.bundle = {
            "resourcePacks": {"uhd": {"version": "3.8.0", "baseUrl": "files", "indexFile": "manifest.json"}},
            "bundles": {"UHD": {"resourcePacks": ["common", "uhd"]}},
            "cdnList": [{"K1": 1, "K2": 1, "P": 1, "url": self.url}],
        }
        self.manager = WGameManager(self.root, "cn")
        self.bundle_patch = patch.object(self.manager, "get_bundle_config", return_value=self.bundle)
        self.bundle_patch.start()
        self.addCleanup(self.bundle_patch.stop)
        # 失败测试仍走真实 HTTP；只省略三次重试之间的等待。
        sleeper = patch("ww_manager.base.download.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        # CLI 回调的补全安装、版本检查和用户配置必须隔离，避免离线测试产生全局副作用。
        for name in ("_auto_install_completion", "setup_logging", "check_pypi_version_silent", "update_app_config"):
            mocked = patch(f"ww_manager.cli.{name}")
            mocked.start()
            self.addCleanup(mocked.stop)
        config = patch("ww_manager.cli.load_app_config", return_value={"latest_available_version": "999.0"})
        config.start()
        self.addCleanup(config.stop)
        schedule = patch("ww_manager.cli.incremental_reminder.load_schedule_hint", return_value=None)
        schedule.start()
        self.addCleanup(schedule.stop)

    def put(self, relative, data):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def read_json(self, relative):
        return json.loads((self.root / relative).read_text(encoding="utf-8"))

    def registered(self):
        cfg = self.read_json("launcherDownloadConfig.json")
        self.assertEqual(
            cfg["bundles"]["UHD"],
            {
                "version": "3.8.0",
                "state": "",
                "resourcePacks": ["common", "uhd"],
            },
        )
        self.assertEqual(self.read_json(".ww_manager/tiers/uhd.json"), {"packName": "uhd", "version": "3.8.0"})

    def invoke(self, *args, input=None):
        with (
            patch("ww_manager.cli.get_game_path", return_value=self.root),
            patch("ww_manager.cli.WGameManager", return_value=self.manager),
        ):
            return CliRunner().invoke(app, list(args), input=input)

    def test_download_register_cache_and_repeat(self):
        self.put("launcherDownloadConfig.json", b'{"appId":"10003","custom":42,"bundles":{"SD":{"version":"old"}}}')
        self.manager.download_resource_tier("UHD")
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()
        cfg = self.read_json("launcherDownloadConfig.json")
        self.assertEqual(cfg["custom"], 42)
        self.assertIn("SD", cfg["bundles"])
        self.assertIn(DEST, self.read_json(".ww_manager/md5_cache.json"))
        self.server.requests.clear()
        self.manager.download_resource_tier("uhd")
        self.assertEqual(self.server.requests, [("/manifest.json", None)])

    def test_same_size_corruption_repaired_by_default(self):
        self.put(DEST, b"x" * len(GOOD))
        self.manager.download_resource_tier("uhd")
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()

    def test_corrupt_tier_file_repaired_by_chunk(self):
        half = len(GOOD) // 2
        chunks = [
            {"start": 0, "end": half - 1, "md5": md5(GOOD[:half])},
            {"start": half, "end": len(GOOD) - 1, "md5": md5(GOOD[half:])},
        ]
        bad = bytearray(GOOD)
        bad[half] ^= 0xFF
        self.put(DEST, bytes(bad))
        self.server.resources = [{**item(), "chunkInfos": chunks}]
        self.server.requests.clear()
        self.manager.download_resource_tier("uhd", force_check_md5=True)
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.assertIn(("/files/" + DEST, f"bytes={half}-{len(GOOD) - 1}"), self.server.requests)

    def test_corrupt_complete_temp_not_promoted(self):
        self.put(DEST + ".temp", b"x" * len(GOOD))
        self.manager.download_resource_tier("uhd", force_check_md5=True)
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.assertFalse((self.root / (DEST + ".temp")).exists())

    def test_no_download_still_saves_cache(self):
        self.put(DEST, GOOD)
        self.manager.download_resource_tier("uhd")
        self.assertTrue((self.root / ".ww_manager/md5_cache.json").exists())
        self.assertEqual(self.server.requests, [("/manifest.json", None)])

    def test_force_md5_ignores_valid_cache(self):
        path = self.put(DEST, GOOD)
        cache = MD5Cache(self.root / ".ww_manager/md5_cache.json", self.root)
        cache.get(path)
        cache.save()
        with patch.object(MD5Cache, "_calculate_md5", return_value=md5(GOOD)) as calc:
            self.manager.download_resource_tier("uhd", force_check_md5=True)
        calc.assert_called_once_with(path, on_bytes=None)  # 不带进度时签名不变，仍然只读一遍

    def test_cache_detects_change_with_restored_mtime(self):
        path = self.put(DEST, GOOD)
        cache = MD5Cache(self.root / "cache.json", self.root)
        self.assertEqual(cache.get(path), md5(GOOD))
        stat = path.stat()
        path.write_bytes(b"x" * len(GOOD))
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertNotEqual(cache.get(path), md5(GOOD))

    def test_failed_download_cli_nonzero_and_unregisters(self):
        self.put("launcherDownloadConfig.json", b'{"bundles":{"UHD":{"version":"old"},"SD":{"version":"keep"}}}')
        self.put(".ww_manager/tiers/uhd.json", b'{"version":"old"}')
        self.server.resources = [item("Client/Content/UHD/missing.pak")]
        result = self.invoke("resource", "uhd")
        self.assertNotEqual(result.exit_code, 0, result.output)
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())
        self.assertNotIn("UHD", self.read_json("launcherDownloadConfig.json")["bundles"])
        self.assertIn("SD", self.read_json("launcherDownloadConfig.json")["bundles"])

    def test_post_download_verification_before_registration(self):
        with patch.object(self.manager, "_batch_download", return_value=0), self.assertRaises(NetworkError):
            self.manager.download_resource_tier("uhd")
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())

    def test_stale_managed_only_cleanup(self):
        old = self.put("Client/Content/UHD/old.pak", b"old")
        self.manager.md5_cache.get(old)
        self.manager.md5_cache.save()
        custom = self.put("Client/Content/UHD/user.pak", b"user")
        other = self.put("Client/Content/SD/keep.pak", b"other")
        self.manager.download_resource_tier("uhd")
        self.assertFalse(old.exists())
        self.assertTrue(custom.exists())
        self.assertTrue(other.exists())
        self.assertNotIn("Client/Content/UHD/old.pak", self.read_json(".ww_manager/md5_cache.json"))

    def test_manifest_errors_do_not_touch_files_or_markers(self):
        old = self.put("Client/Content/UHD/old.pak", GOOD)
        marker = self.put(".ww_manager/tiers/uhd.json", b'{"version":"old"}')
        cases = [
            [],
            [item("../outside")],
            [item("Client/Content/UHD/../escape.pak")],
            [item("/Client/Content/UHD/a.pak")],
            [item("C:\\outside.pak")],
            [item("Client/Content/SD/a.pak")],
            [item(), item()],
            [dict(item(), md5="broken")],
            [dict(item(), size=-1)],
            [item("Client/Content/UHD/a"), item("Client/Content/UHD/a/b")],
        ]
        for resources in cases:
            with self.subTest(resources=resources):
                self.server.resources = resources
                with self.assertRaises(ConfigError):
                    self.manager.download_resource_tier("uhd")
                self.assertTrue(old.exists())
                self.assertEqual(marker.read_bytes(), b'{"version":"old"}')

    def test_windows_separators(self):
        self.server.resources = [item(DEST.replace("/", "\\"))]
        self.manager.download_resource_tier("uhd")
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)

    def test_versioned_saved_resources_allowed(self):
        dest = "Client/Saved/Resources/3.8.0/Option_Pack_DianDaoTa_UHD/Base/pakchunk50-UHD-WindowsNoEditor.pak"
        self.server.resources = [item(DEST), item(dest)]
        self.manager.download_resource_tier("uhd")
        self.assertEqual((self.root / dest).read_bytes(), GOOD)
        self.registered()

    def test_saved_resources_older_version_allowed(self):
        dest = "Client/Saved/Resources/3.7.1/Option_Pack_DianDaoTa_UHD/Base/pakchunk50-UHD-WindowsNoEditor.pak"
        self.server.resources = [item(DEST), item(dest)]
        self.manager.download_resource_tier("uhd")
        self.assertEqual((self.root / dest).read_bytes(), GOOD)
        self.registered()

    def test_saved_resources_newer_version_rejected(self):
        stale = "Client/Saved/Resources/3.9.0/Option_Pack_X_UHD/Base/pakchunk1.pak"
        self.server.resources = [item(stale)]
        with self.assertRaisesRegex(ConfigError, "版本目录"):
            self.manager.download_resource_tier("uhd")
        self.assertFalse((self.root / stale).exists())

    def test_saved_resources_non_numeric_version_rejected(self):
        stale = "Client/Saved/Resources/legacy/Option_Pack_X_UHD/Base/pakchunk1.pak"
        self.server.resources = [item(stale)]
        with self.assertRaisesRegex(ConfigError, "版本目录"):
            self.manager.download_resource_tier("uhd")
        self.assertFalse((self.root / stale).exists())

    def test_saved_resources_other_tier_rejected(self):
        stale = "Client/Saved/Resources/3.8.0/Option_Pack_X_SD/Base/pakchunk1.pak"
        self.server.resources = [item(stale)]
        with self.assertRaisesRegex(ConfigError, "版本目录"):
            self.manager.download_resource_tier("uhd")
        self.assertFalse((self.root / stale).exists())

    def test_saved_video_directory_allowed(self):
        dest = "Client/Saved/Resources/Video/uhd/Paks/518_1/Video_518_1-UHD-WindowsNoEditor.pak"
        self.server.resources = [item(DEST), item(dest)]
        self.manager.download_resource_tier("uhd")
        self.assertEqual((self.root / dest).read_bytes(), GOOD)
        self.registered()

    def test_saved_video_directory_canonicalizes_case(self):
        dest = "Client/Saved/Resources/Video/UHD/Paks/518_1/Video_518_1-UHD-WindowsNoEditor.pak"
        self.server.resources = [item(DEST), item(dest)]
        self.manager.download_resource_tier("uhd")
        canonical = "Client/Saved/Resources/Video/uhd/Paks/518_1/Video_518_1-UHD-WindowsNoEditor.pak"
        self.assertEqual((self.root / canonical).read_bytes(), GOOD)
        self.assertFalse((self.root / dest).exists())
        self.registered()

    def test_manifest_missing_field_includes_cause_and_fix(self):
        self.server.resources = [{"dest": DEST}]
        with self.assertRaises(ConfigError) as caught:
            self.manager.download_resource_tier("uhd")
        self.assertIn("缺少字段", str(caught.exception))
        self.assertIn("原因：", str(caught.exception))
        self.assertIn("解决办法：", str(caught.exception))

    def test_saved_video_other_tier_rejected(self):
        stale = "Client/Saved/Resources/Video/sd/Paks/518_1/Video_518_1-SD-WindowsNoEditor.pak"
        self.server.resources = [item(stale)]
        with self.assertRaisesRegex(ConfigError, "版本目录"):
            self.manager.download_resource_tier("uhd")
        self.assertFalse((self.root / stale).exists())

    def test_symlink_rejected_before_download(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.root / "Client/Content").mkdir(parents=True)
        (self.root / "Client/Content/UHD").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ConfigError):
            self.manager.download_resource_tier("uhd")
        self.assertEqual(list(outside.iterdir()), [])

    def test_bad_config_preserved(self):
        cfg = self.put("launcherDownloadConfig.json", b"not-json")
        with self.assertRaises(ConfigError):
            self.manager.download_resource_tier("uhd")
        self.assertEqual(cfg.read_bytes(), b"not-json")
        self.assertFalse((self.root / DEST).exists())

    def test_malformed_bundle_preflight(self):
        for key, value in (("bundles", []), ("resourcePacks", ["uhd"])):
            with self.subTest(key=key):
                bundle = copy.deepcopy(self.bundle)
                bundle[key] = value
                with patch.object(self.manager, "get_bundle_config", return_value=bundle):
                    with self.assertRaises(ConfigError):
                        self.manager.download_resource_tier("uhd")
                self.assertFalse((self.root / DEST).exists())

    def test_tier_owned_paths_lists_content_saved_packs_and_server_copies(self):
        for relative in (
            "Client/Content/HD/a.pak",
            "Client/Saved/Resources/3.8.0/Option_Pack_MZ_HD/a.pak",
            "Client/Saved/Resources/3.8.0/Resource_HD/a.pak",
            "Client/Saved/Resources/3.8.0/Option_Pack_MZ_SD/a.pak",
            "Client/Saved/Resources/Video/hd/a.pak",
            "Client/Saved/Resources/Video/sd/a.pak",
            ".ww_manager/diff_cache/global/Client/Content/HD/a.pak",
            ".ww_manager/diff_cache/global/Client/Content/UHD/a.pak",
            ".ww_manager/diff_cache/delta/global-cn/Client/Content/HD/patch.bin",
            ".ww_manager/diff_cache/staging/tmp.bin",
        ):
            self.put(relative, b"x")

        paths = resource_cmd.tier_owned_paths(self.root, "hd")

        self.assertEqual(
            sorted(paths),
            sorted(
                [
                    "Client/Content/HD",
                    "Client/Saved/Resources/3.8.0/Option_Pack_MZ_HD",
                    "Client/Saved/Resources/3.8.0/Resource_HD",
                    "Client/Saved/Resources/Video/hd",
                    ".ww_manager/diff_cache/global/Client/Content/HD",
                ]
            ),
        )

    def test_tier_owned_paths_video_directory_case_insensitive(self):
        self.put("Client/Saved/Resources/Video/HD/a.pak", b"x")
        self.assertEqual(resource_cmd.tier_owned_paths(self.root, "hd"), ["Client/Saved/Resources/Video/HD"])
        pattern = resource_cmd._tier_cache_key_pattern("hd")
        self.assertIsNotNone(pattern.match("Client/Saved/Resources/Video/HD/a.pak"))

    def test_remove_clears_saved_packs_and_server_cache_copies(self):
        self.manager.download_resource_tier("uhd")
        saved = "Client/Saved/Resources/3.8.0"
        kept = [
            self.put(f"{saved}/Option_Pack_MZ_SD/a.pak", b"sd"),
            self.put(f"{saved}/Option_Pack_MZ/a.pak", b"common"),
            self.put(".ww_manager/diff_cache/global/Client/Content/SD/a.pak", b"sd-cache"),
        ]
        removed = [
            self.put(f"{saved}/Option_Pack_MZ_UHD/a.pak", b"uhd"),
            self.put(f"{saved}/Resource_UHD/a.pak", b"uhd-manifest"),
            self.put("Client/Saved/Resources/Video/uhd/a.pak", b"uhd-video"),
        ]
        kept.append(self.put("Client/Saved/Resources/Video/sd/a.pak", b"sd-video"))
        for server in ("cn", "bilibili", "global"):
            removed.append(self.put(f".ww_manager/diff_cache/{server}/Client/Content/UHD/a.pak", b"uhd-cache"))
            removed.append(self.put(f".ww_manager/diff_cache/{server}/{saved}/Option_Pack_MZ_UHD/a.pak", b"x"))
        for path in [*removed, *kept]:
            self.manager.md5_cache.set(path, "0" * 32)
        self.manager.md5_cache.save()

        with self.assertLogs("WW_Manager", level="INFO") as logs:
            self.manager.remove_resource_tier("uhd")

        self.assertTrue(any("已移除 UHD 档位" in line for line in logs.output))
        for path in removed:
            self.assertFalse(path.exists(), str(path))
        for path in kept:
            self.assertTrue(path.exists(), str(path))
        entries = self.read_json(".ww_manager/md5_cache.json")
        self.assertFalse([p for p in entries if "UHD" in p])
        self.assertNotIn("Client/Saved/Resources/Video/uhd/a.pak", entries)
        self.assertIn(f"{saved}/Option_Pack_MZ_SD/a.pak", entries)
        self.assertIn("Client/Saved/Resources/Video/sd/a.pak", entries)

    def test_remove_confirmation_and_idempotence(self):
        self.manager.download_resource_tier("uhd")
        other = self.put("Client/Content/SD/keep.pak", b"other")
        result = self.invoke("resource", "uhd", "--remove", input="n\n")
        self.assertNotEqual(result.exit_code, 0)
        self.assertTrue((self.root / DEST).exists())
        self.server.requests.clear()
        result = self.invoke("resource", "uhd", "--remove", input="y\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse((self.root / "Client/Content/UHD").exists())
        entries = self.read_json(".ww_manager/md5_cache.json")
        self.assertFalse([p for p in entries if p.startswith("Client/Content/UHD/")])
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())
        self.assertNotIn("UHD", self.read_json("launcherDownloadConfig.json")["bundles"])
        self.assertTrue(other.exists())
        self.manager.remove_resource_tier("uhd")
        self.assertEqual(self.server.requests, [])

    def test_status_offline_and_unregistered_directory(self):
        self.put(DEST, GOOD)
        with patch.object(self.manager, "_http_get_json", side_effect=AssertionError("状态不应联网")):
            result = self.invoke("resource")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("未登记/不完整", result.output)
        self.assertIn("UHD · 极致", result.output)

    def test_hd_pack_version_matching_base_is_installed(self):
        self.manager._launcher_info = {"default": {"version": "3.8.0"}, "resourcePacks": {"hd": {"version": "3.8.0"}}}
        self.manager._record_tier_version("hd", "3.8.0")
        state = self.manager._read_resource_state()
        self.assertEqual(state["versions"]["hd"], "3.8.0")
        self.assertNotIn("hd", state["incomplete"])

    def test_hd_pack_version_mismatch_is_marked_incomplete(self):
        """HD 版本与基础版本不一致时，登记该版本并标为未完成。"""
        self.manager._launcher_info = {"default": {"version": "3.8.0"}, "resourcePacks": {"hd": {"version": "3.7.1"}}}
        self.manager._record_tier_version("hd", "3.8.0")
        state = self.manager._read_resource_state()
        self.assertEqual(state["versions"]["hd"], "3.7.1")
        self.assertIn("hd", state["incomplete"])

    def test_legacy_schema_without_pack_versions_keeps_base(self):
        self.manager._launcher_info = {"default": {"version": "3.7.1"}}
        self.manager._record_tier_version("hd", "3.7.1")
        state = self.manager._read_resource_state()
        self.assertEqual(state["versions"]["hd"], "3.7.1")
        self.assertNotIn("hd", state["incomplete"])

    def test_status_bad_marker_is_incomplete(self):
        self.put(DEST, GOOD)
        self.put(".ww_manager/tiers/uhd.json", b"[]")
        self.put("launcherDownloadConfig.json", b'{"bundles":{"UHD":{"version":"old"}}}')
        states = self.manager.resource_tier_status()
        self.assertEqual(states[-1]["state"], TIER_UNVERIFIED)

    def test_record_tier_version_refreshes_legacy_marker(self):
        self.put(DEST, GOOD)
        self.put("launcherDownloadConfig.json", b'{"bundles":{"UHD":{"version":"3.9.0"}}}')
        self.put("launcherDownloadConfig/uhd.json", b'{"packName":"uhd","version":"3.9.0"}')
        self.manager._launcher_info = {"resourcePacks": {"uhd": {"version": "4.0.0"}}}
        self.manager._record_tier_version("uhd", "4.0.0")
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["bundles"]["UHD"]["version"], "4.0.0")

    def test_status_accepts_legacy_launcher_tier_marker(self):
        self.put(DEST, GOOD)
        self.put("launcherDownloadConfig.json", b'{"bundles":{"UHD":{"version":"4.0.0"}}}')
        self.put("launcherDownloadConfig/uhd.json", b'{"packName":"uhd","version":"4.0.0"}')
        states = self.manager.resource_tier_status()
        self.assertEqual(states[-1]["state"], TIER_INSTALLED)

    def test_active_tier_version_follows_base_version(self):
        """切服只覆盖当前档位的文件，其它档位的版本记录必须留在源服。"""
        for tier in ("sd", "uhd"):
            self.put(f".ww_manager/tiers/{tier}.json", json.dumps({"packName": tier, "version": "3.7.0"}).encode())
        self.put(
            "launcherDownloadConfig.json",
            json.dumps(
                {"version": "3.7.0", "bundles": {"SD": {"version": "3.7.0"}, "UHD": {"version": "3.7.0"}}}
            ).encode(),
        )
        self.manager._write_local_json(
            ".ww_manager/state.json",
            {
                "active_tier": "sd",
                "versions": {"common": "3.7.0", "sd": "3.7.0", "uhd": "3.7.0"},
                "incomplete": [],
            },
        )
        self.manager._launcher_info = {
            "default": {"version": "3.8.0"},
            "resourcePacks": {"sd": {"version": "3.8.0"}, "uhd": {"version": "3.8.0"}},
            "bundles": {"SD": {"resourcePacks": ["common", "sd"]}},
        }

        self.manager._update_local_config()

        state = self.manager._read_resource_state()
        self.assertEqual(state["versions"]["common"], "3.8.0")
        self.assertEqual(state["versions"]["sd"], "3.8.0")
        self.assertEqual(state["versions"]["uhd"], "3.7.0")
        self.assertEqual(self.read_json(".ww_manager/tiers/sd.json")["version"], "3.8.0")
        cfg = self.read_json("launcherDownloadConfig.json")
        self.assertEqual(cfg["bundles"]["SD"], {"version": "3.8.0", "state": "", "resourcePacks": ["common", "sd"]})
        self.assertEqual(cfg["bundles"]["UHD"], {"version": "3.7.0"})

    def test_unswitched_tier_is_not_reregistered(self):
        self.put(".ww_manager/tiers/sd.json", json.dumps({"packName": "sd", "version": "3.7.0"}).encode())
        self.manager._write_local_json(
            ".ww_manager/state.json", {"active_tier": "sd", "versions": {"sd": "3.7.0"}, "incomplete": []}
        )
        self.manager._launcher_info = {
            "default": {"version": "3.8.0"},
            "resourcePacks": {"sd": {"version": "3.8.0"}},
        }

        self.manager._update_local_config(tier_switched=False)

        state = self.manager._read_resource_state()
        self.assertEqual(state["versions"]["sd"], "3.7.0")
        self.assertEqual(state["versions"]["common"], "3.8.0")
        self.assertEqual(self.read_json(".ww_manager/tiers/sd.json")["version"], "3.7.0")

    def test_base_update_preserves_bundles(self):
        original = {"version": "old", "custom": 42, "bundles": {"UHD": {"version": "old"}}}
        self.put("launcherDownloadConfig.json", json.dumps(original).encode())
        self.manager._launcher_info = {"default": {"version": "new"}}
        self.manager._update_local_config()
        cfg = self.read_json("launcherDownloadConfig.json")
        self.assertEqual(cfg["bundles"], original["bundles"])
        self.assertEqual(cfg["custom"], 42)
        self.assertEqual(cfg["version"], "new")

    def test_base_sync_failure_does_not_update_config(self):
        self.put("launcherDownloadConfig.json", b'{"version":"old"}')
        self.manager._launcher_info = {"default": {"version": "new", "resourcesBasePath": "files"}}
        self.manager._cdn_node = self.url
        self.manager._game_index = {"resource": [item("Client/Content/Paks/common.pak")]}
        with patch.object(self.manager, "_batch_download", return_value=1), self.assertRaises(NetworkError):
            self.manager.sync_files()
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], "old")

    def test_sync_reminds_without_auto_download(self):
        self.put(DEST, GOOD)
        with (
            patch.object(self.manager, "sync_files") as sync,
            patch.object(self.manager, "download_resource_tier") as resource,
            self.assertLogs("WW_Manager", level="WARNING") as logs,
        ):
            result = self.invoke("sync")
        self.assertEqual(result.exit_code, 0, result.output)
        sync.assert_called_once()
        resource.assert_not_called()
        self.assertIn("UHD", "\n".join(logs.output))
        self.assertIn("ww resource <tier>", "\n".join(logs.output))

    def test_cn_and_bilibili_auto_config_without_launcher(self):
        self.assertFalse(list(self.root.rglob("KRApp.conf")))
        for server in ("cn", "bilibili"):
            manager = WGameManager(self.root, server)
            app_id = manager.config["appId"]
            with patch.object(manager, "_http_get_json", return_value=self.bundle) as fetch:
                self.assertEqual(manager.get_bundle_config(), self.bundle)
            fetch.assert_called_once_with(resource_config_urls(server)[0])
            self.assertEqual(manager.config["appId"], app_id)
            self.assertEqual(manager.server_type, server)

    def test_new_schema_index_synthesizes_default(self):
        manager = WGameManager(self.root, "bilibili")
        index = {
            "cdnList": [
                {"P": 7, "url": "http://cdn-a/", "K1": 1, "K2": 1},
                {"P": 1, "url": "http://cdn-b/", "K1": 1, "K2": 1},
            ],
            "resourcePacks": {
                "common": {
                    "version": "3.8.0",
                    "indexFile": "g/common/indexFile.json",
                    "baseUrl": "g/zip/",
                    "patchConfig": [{"version": "3.7.1", "indexFile": "g/common/3.7.1/indexFile.json"}],
                },
                "uhd": {"version": "3.8.0", "indexFile": "g/uhd/indexFile.json", "baseUrl": "g/zip/"},
            },
            "bundles": {"UHD": {"resourcePacks": ["common", "uhd"]}},
        }
        manifest = {"resource": []}

        def fake(url, *_args, **_kwargs):
            if "indexFile" in url:
                return copy.deepcopy(manifest) if "cdn-a" in url else None
            return copy.deepcopy(index)

        with patch.object(manager, "_http_get_json", side_effect=fake) as fetch:
            info = manager.launcher_info
            self.assertEqual(info["default"]["version"], "3.8.0")
            self.assertEqual(info["default"]["config"]["indexFile"], "g/common/indexFile.json")
            # cdn_node 复用 game_index 的并发探测，拿到清单的节点就是下载节点。
            self.assertEqual(manager.cdn_node, "http://cdn-a/")
            # 渠道配置已缓存，画质配置直接复用，不再重复请求。
            self.assertEqual(manager.get_bundle_config(), info)
        channel_calls = [c.args[0] for c in fetch.call_args_list if c.args[0] in resource_config_urls("bilibili")]
        self.assertCountEqual(channel_calls, resource_config_urls("bilibili")[:2])
        self.assertTrue(any("indexFile" in c.args[0] for c in fetch.call_args_list))
        self.assertEqual(info["default"]["cdnList"][0]["url"], "http://cdn-a/")

    def test_launcher_info_falls_back_to_second_host(self):
        manager = WGameManager(self.root, "cn")
        index = {"resourcePacks": {"common": {"version": "3.8.0", "indexFile": "a"}}, "cdnList": []}
        with patch.object(manager, "_http_get_json", side_effect=[None, copy.deepcopy(index)]) as fetch:
            self.assertEqual(manager.launcher_info["default"]["version"], "3.8.0")
        self.assertCountEqual([call.args[0] for call in fetch.call_args_list], resource_config_urls("cn")[:2])

    def test_auto_config_tries_other_official_nodes(self):
        manager = WGameManager(self.root, "cn")
        with patch.object(manager, "_http_get_json", side_effect=[None, {}, self.bundle]) as fetch:
            self.assertEqual(manager.get_bundle_config(), self.bundle)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], list(resource_config_urls("cn")))

    def test_invalid_auto_config_fails_without_writing_files(self):
        manager = WGameManager(self.root, "cn")
        before = sorted(self.root.rglob("*"))
        with patch.object(manager, "_http_get_json", return_value=[]):
            with self.assertRaisesRegex(NetworkError, "官方画质配置"):
                manager.get_bundle_config()
        self.assertEqual(sorted(self.root.rglob("*")), before)

    def test_explicit_config_override_does_not_fallback(self):
        manager = WGameManager(self.root, "cn")
        with patch.object(manager, "_http_get_json", return_value=None) as fetch:
            with self.assertRaises(NetworkError):
                manager.get_bundle_config(self.url)
        fetch.assert_called_once_with(self.url)

    def test_global_defaults_to_hd_and_reads_its_own_quality_config(self):
        manager = WGameManager(self.root, "global")
        self.assertEqual(manager.current_resource_tier(), "hd")
        with patch.object(manager, "_http_get_json", return_value=copy.deepcopy(self.bundle)) as fetch:
            self.assertEqual(manager.get_bundle_config(), self.bundle)
        fetch.assert_called_once_with(resource_config_urls("global")[0])
        self.assertNotIn(resource_config_urls("global")[0], resource_config_urls("cn"))

    def use_global_server(self):
        self.manager.server_type = "global"
        self.manager.config = WGameManager(self.root, "global").config

    def test_global_non_hd_install_needs_no_extra_opt_in(self):
        self.use_global_server()
        self.prepare_full_download("uhd")
        self.manager.download_resource_tier("uhd", force_space=True)
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()

    def test_global_menu_shows_official_tiers(self):
        self.use_global_server()
        self.prepare_full_download("uhd")
        rows = {row["tier"]: row for row in self.manager.resource_menu_data()}
        self.assertIsNone(rows["uhd"]["error"])
        self.assertEqual(self.server.requests, [("/manifest.json", None)])

    def test_global_resource_menu_offers_tiers_without_blocked_reason(self):
        self.use_global_server()
        self.prepare_full_download("uhd")
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.return_value = None
            result = self.invoke("resource", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        options = {option.key: option for option in menu.call_args.args[0]}
        self.assertIsNone(options["uhd"].blocked_reason)
        for option in options.values():
            self.assertNotIn("未验证", option.description)
            self.assertNotIn("未验证", option.blocked_reason or "")

    def test_global_local_resource_listing_has_no_unverified_label(self):
        self.use_global_server()
        self.prepare_full_download("uhd")
        self.put("launcherDownloadConfig.json", json.dumps({"appId": self.manager.config["appId"]}).encode())
        result = self.invoke("resource")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertNotIn("未验证", result.output)
        self.assertIn("UHD · 极致", result.output)

    def test_global_fetches_its_own_bundle_source(self):
        self.use_global_server()
        self.bundle_patch.stop()
        with patch.object(self.manager, "_http_get_json", return_value=self.bundle) as fetch:
            self.assertEqual(self.manager.get_bundle_config(), self.bundle)
        fetch.assert_called_once_with(resource_config_urls("global")[0])
        self.assertNotEqual(resource_config_urls("global")[0], resource_config_urls("cn")[0])

    def test_global_resource_preserves_channel_and_selected_tier(self):
        self.use_global_server()
        self.put(
            "launcherDownloadConfig.json",
            json.dumps(
                {
                    "appId": self.manager.config["appId"],
                    "version": "3.8.0",
                }
            ).encode(),
        )
        result = self.invoke("resource", "uhd")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.manager.current_resource_tier(), "uhd")
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["appId"], self.manager.config["appId"])
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()

    def test_global_full_download_uses_global_base_and_tier_pack(self):
        self.use_global_server()
        self.prepare_full_download("uhd")
        result = self.invoke("download", "global", "uhd")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.manager.current_resource_tier(), "uhd")
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["appId"], self.manager.config["appId"])
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()

    def test_global_tier_install_still_checks_space(self):
        self.use_global_server()
        with patch.object(self.manager, "available_disk_space", return_value=0):
            result = self.invoke("resource", "uhd")
            self.assertNotEqual(result.exit_code, 0, result.output)
            self.assertIn("空间不足", result.output)
            self.assertFalse((self.root / DEST).exists())
            result = self.invoke("resource", "uhd", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        self.registered()

    def test_global_tier_install_still_validates_manifest_and_md5(self):
        self.use_global_server()
        self.server.resources = [item("../escape.pak")]
        with self.assertRaises(ConfigError):
            self.manager.download_resource_tier("uhd")
        self.server.resources = [item()]
        with patch.object(self.manager, "_batch_download", return_value=0):
            with self.assertRaisesRegex(NetworkError, "档位文件校验失败"):
                self.manager.download_resource_tier("uhd")
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())

    def test_global_sync_accepts_non_hd_tier_without_opt_in(self):
        self.use_global_server()
        self.prepare_full_download("uhd")
        self.manager._write_local_json(
            ".ww_manager/state.json",
            {
                "active_tier": "uhd",
                "versions": {"uhd": "3.8.0"},
            },
        )
        result = self.invoke("sync")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.manager.current_resource_tier(), "uhd")

    def test_global_non_hd_incremental_uses_pack_updater(self):
        self.use_global_server()
        with (
            patch("ww_manager.commands.resource_updates.ResourceUpdater.download", return_value=True) as packs,
            patch("ww_manager.commands.incremental.IncrementalManager") as legacy,
        ):
            self.assertTrue(self.manager.download_incremental())
        packs.assert_called_once()
        legacy.assert_not_called()

    def test_allow_untested_flag_is_gone(self):
        self.use_global_server()
        result = self.invoke("resource", "--allow-untested")
        self.assertNotEqual(result.exit_code, 0, result.output)

    def test_download_without_server_requires_interactive_terminal(self):
        with (
            patch("ww_manager.cli.WGameManager") as manager,
            patch("ww_manager.cli.get_game_path", return_value=self.root),
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=False),
        ):
            result = CliRunner().invoke(app, ["download"])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("非交互环境", result.output)
        manager.assert_not_called()

    def test_download_preserves_positional_server_argument(self):
        for server in ("cn", "bilibili", "global"):
            with (
                self.subTest(server=server),
                patch("ww_manager.cli.WGameManager") as manager,
                patch("ww_manager.cli.get_game_path", return_value=self.root),
            ):
                result = CliRunner().invoke(app, ["download", server])
                self.assertEqual(result.exit_code, 0, result.output)
                manager.assert_called_once_with(self.root, server)
                manager.return_value.download_full.assert_called_once_with(tier="hd", force_space=False)

    def prepare_full_download(self, tier="uhd"):
        self.manager._launcher_info = {"default": {"version": "3.8.0", "resourcesBasePath": "channel"}}
        self.manager._cdn_node = self.url
        self.manager._game_index = {
            "resource": [item("Client/Content/Paks/common.pak"), item("Client/Content/HD/hd.pak")]
        }
        if tier != "hd":
            self.bundle["resourcePacks"]["common"] = {"version": "3.8.0"}
            self.bundle["resourcePacks"][tier] = {"version": "3.8.0", "baseUrl": "files", "indexFile": "manifest.json"}
            self.bundle["bundles"][tier.upper()] = {"resourcePacks": ["common", tier]}
            self.server.resources = [item(f"Client/Content/{tier.upper()}/test.pak")]

    def test_full_download_only_selected_tier_and_sync_remembers(self):
        for tier in ("sd", "uhd"):
            with self.subTest(tier=tier), tempfile.TemporaryDirectory() as folder:
                self.manager.game_folder = Path(folder)
                self.manager.md5_cache = MD5Cache(Path(folder) / ".ww_manager/md5_cache.json", Path(folder))
                self.prepare_full_download(tier)
                self.server.requests.clear()
                self.manager.download_full(tier)
                root = Path(folder)
                self.assertEqual((root / "Client/Content/Paks/common.pak").read_bytes(), GOOD)
                self.assertEqual((root / f"Client/Content/{tier.upper()}/test.pak").read_bytes(), GOOD)
                self.assertFalse((root / "Client/Content/HD").exists())
                self.assertEqual(self.manager.current_resource_tier(), tier)
                self.assertNotIn("hd", self.manager._read_resource_state()["versions"])
                self.assertIsNone(self.manager.resource_pack_version("hd"))
                self.assertFalse(any("/HD/" in path for path, _ in self.server.requests))
                self.manager.sync_files(force_check_md5=True)
                self.assertFalse((root / "Client/Content/HD").exists())
                self.assertFalse(any("/HD/" in path for path, _ in self.server.requests))

    def test_default_download_records_hd_without_quality_config(self):
        self.prepare_full_download("hd")
        self.bundle_patch.stop()
        with patch.object(self.manager, "get_bundle_config") as fetch:
            self.manager.download_full()
        fetch.assert_not_called()
        self.assertTrue((self.root / "Client/Content/HD/hd.pak").is_file())
        self.assertEqual(self.manager.current_resource_tier(), "hd")
        self.assertEqual(self.manager.resource_pack_version("hd"), "3.8.0")
        self.assertEqual(self.read_json(".ww_manager/tiers/hd.json"), {"packName": "hd", "version": "3.8.0"})
        states = self.manager.resource_tier_status()
        self.assertEqual(next(s for s in states if s["tier"] == "hd")["state"], TIER_INSTALLED)
        with patch("ww_manager.core.logger.warning") as warning:
            self.manager.remind_resource_tiers()
        warning.assert_not_called()

    def test_hd_bilibili_install_verifies_and_registers(self):
        self.prepare_full_download("hd")
        self.manager.server_type = "bilibili"
        self.manager.config = WGameManager(self.root, "bilibili").config
        self.manager.download_full()
        result = self.invoke("status")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(len(result.output.strip().splitlines()), 6)
        for text in (
            str(self.root),
            "bilibili",
            "3.8.0",
            "当前默认档位",
            "HD · 高清",
            "磁盘",
            "可用",
            ".ww_manager",
        ):
            self.assertIn(text, result.output)
        self.assertNotIn("未校验", result.output)
        self.assertNotIn("SD", result.output)
        self.server.requests.clear()
        self.manager.download_full()
        self.assertEqual(self.server.requests, [])

    def test_status_shows_exclusive_cache_usage(self):
        with (
            patch("ww_manager.commands.status.free_bytes", return_value=10 * 1024**3),
            patch(
                "ww_manager.commands.status.directory_usage",
                return_value=(3, 999 * 1024**3, 5 * 1024**3),
            ),
        ):
            result = self.invoke("status")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("可用 10.00 GiB / .ww_manager 5.00 GiB", result.output)
        self.assertNotIn("999.00 GiB", result.output)

    def test_status_shows_unfinished_tier(self):
        self.prepare_full_download("hd")
        self.manager._record_resource_pack("hd", "3.8.0", incomplete=True)

        result = self.invoke("status")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("HD · 高清（更新未完成，运行 ww sync 补齐）", result.output)

    def test_base_success_without_valid_files_does_not_register(self):
        self.prepare_full_download("hd")
        with patch.object(self.manager, "_batch_download", return_value=0):
            with self.assertRaisesRegex(NetworkError, "基础资源校验失败"):
                self.manager.download_full()
        self.assertFalse((self.root / ".ww_manager/tiers/hd.json").exists())
        self.assertFalse((self.root / "launcherDownloadConfig.json").exists())
        self.assertIn("hd", self.manager._read_resource_state()["incomplete"])

    def test_verified_resource_listing_is_not_unverified(self):
        self.manager.download_resource_tier("uhd")
        result = self.invoke("resource")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("已安装", result.output)
        self.assertNotIn("未校验", result.output)
        self.assertIn("SD · 流畅", result.output)
        self.assertIn("HD · 高清", result.output)
        self.assertIn("UHD · 极致", result.output)

    def test_status_displays_tool_version_and_cached_update_notice(self):
        with (
            patch("ww_manager.cli.__version__", "2.3.1"),
            patch("ww_manager.cli.load_app_config", return_value={"latest_available_version": "2.4.0"}),
        ):
            result = self.invoke("status")
        self.assertEqual(result.exit_code, 0, result.output)
        for text in ("工具版本", "游戏版本", "2.3.1 → 2.4.0", "可更新", "ww update"):
            self.assertIn(text, result.output)
        self.assertEqual(self.server.requests, [])

    def test_status_does_not_claim_update_without_newer_cached_version(self):
        for latest in (None, "", "2.3.1", "2.3.0", "invalid", 123):
            with (
                self.subTest(latest=latest),
                patch("ww_manager.cli.__version__", "2.3.1"),
                patch("ww_manager.cli.load_app_config", return_value={"latest_available_version": latest}),
            ):
                result = self.invoke("status")
                self.assertEqual(result.exit_code, 0, result.output)
                self.assertIn("工具版本", result.output)
                self.assertIn("2.3.1", result.output)
                self.assertNotIn("可更新", result.output)
                self.assertNotIn("已是最新", result.output)
        self.assertEqual(self.server.requests, [])

    def test_status_without_install_or_selection(self):
        result = self.invoke("status")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("未知", result.output)
        self.assertIn("HD · 高清", result.output)
        self.manager._write_local_json(".ww_manager/state.json", {"active_tier": None, "versions": {}})
        result = self.invoke("status")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("未选择", result.output)

    def test_bilibili_download_uses_channel_common_and_shared_quality(self):
        self.prepare_full_download()
        self.manager.server_type = "bilibili"
        self.manager.config = WGameManager(self.root, "bilibili").config
        self.manager.download_full("uhd")
        self.assertIn(("/channel/Client/Content/Paks/common.pak", None), self.server.requests)
        self.assertIn(("/files/Client/Content/UHD/test.pak", None), self.server.requests)
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["appId"], self.manager.config["appId"])
        self.assertEqual(self.manager._read_resource_state()["common_server"], "bilibili")

    def test_failed_install_does_not_select_or_register_target(self):
        self.prepare_full_download()
        self.server.resources = [item("Client/Content/UHD/missing.pak")]
        with self.assertRaises(NetworkError):
            self.manager.download_full("uhd")
        self.assertEqual(self.manager.current_resource_tier(), "hd")
        self.assertFalse((self.root / "launcherDownloadConfig.json").exists())
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())
        self.assertIn("uhd", self.manager._read_resource_state()["incomplete"])
        self.assertNotIn("hd", self.manager._read_resource_state()["versions"])
        self.server.resources = [item()]
        self.manager.download_full("uhd")
        self.assertEqual(self.manager.current_resource_tier(), "uhd")
        self.assertEqual(self.manager._read_resource_state()["incomplete"], [])

    def test_uhd_sync_preserves_previously_managed_hd(self):
        self.prepare_full_download()
        hd = self.put("Client/Content/HD/old.pak", GOOD)
        self.manager.md5_cache.get(hd)
        self.manager.download_full("uhd")
        self.assertEqual(hd.read_bytes(), GOOD)
        self.manager.sync_files()
        self.assertEqual(hd.read_bytes(), GOOD)

    def prepare_split_hd_sync(self):
        """3.8 结构的清单：渠道全量清单不含 HD，HD 走独立 resourcePacks.hd。"""
        self.manager._launcher_info = {"default": {"version": "3.8.0", "resourcesBasePath": "channel"}}
        self.manager._cdn_node = self.url
        self.manager._game_index = {"resource": [item("Client/Content/Paks/common.pak")]}
        self.bundle["resourcePacks"]["common"] = {"version": "3.8.0"}
        self.bundle["resourcePacks"]["hd"] = {"version": "3.8.0", "baseUrl": "files", "indexFile": "manifest.json"}
        self.bundle["bundles"]["HD"] = {"resourcePacks": ["common", "hd"]}

    def test_sync_keeps_tier_paks_absent_from_channel_manifest(self):
        # 3.8 清单不含 Client/Content/HD/*；旧实现会把缓存里登记过的 HD 包当废弃文件删掉。
        self.prepare_split_hd_sync()
        self.put("Client/Content/Paks/common.pak", GOOD)
        hd = self.put("Client/Content/HD/pakchunk101-HD-WindowsNoEditor.pak", GOOD)
        self.manager.md5_cache.get(hd)
        self.manager.md5_cache.save()
        self.server.resources = [item("Client/Content/HD/pakchunk101-HD-WindowsNoEditor.pak")]
        self.manager.sync_files(tier="hd")
        self.assertEqual(hd.read_bytes(), GOOD)

    def test_sync_repairs_missing_tier_files(self):
        # sync 不再整体跳过 hd 档位。
        self.prepare_split_hd_sync()
        self.put("Client/Content/Paks/common.pak", GOOD)
        dest = "Client/Content/HD/test.pak"
        self.server.resources = [item(dest)]
        self.manager.sync_files(tier="hd")
        self.assertEqual((self.root / dest).read_bytes(), GOOD)

    def test_sync_downloads_common_and_tier_in_one_batch(self):
        self.prepare_split_hd_sync()
        dest = "Client/Content/HD/test.pak"
        self.server.resources = [item(dest)]
        calls = []
        original = self.manager._batch_download

        def record(tasks, cache=None):
            calls.append(list(tasks))
            return original(tasks, cache)

        with patch.object(self.manager, "_batch_download", side_effect=record):
            self.manager.sync_files(tier="hd")
        self.assertEqual(len(calls), 1)
        self.assertEqual({task["path"].name for task in calls[0]}, {"common.pak", "test.pak"})
        self.assertEqual((self.root / dest).read_bytes(), GOOD)

    def test_sync_rechecks_common_and_tier_in_one_pass(self):
        self.prepare_split_hd_sync()
        dest = "Client/Content/HD/test.pak"
        self.server.resources = [item(dest)]
        seen = []
        real_check = check_files

        def record(entries, **kwargs):
            entries = list(entries)
            seen.append(len(entries))
            return real_check(entries, **kwargs)

        with (
            patch("ww_manager.commands.sync.check_files", side_effect=record),
            patch("ww_manager.commands.resource.check_files", side_effect=record),
        ):
            self.manager.sync_files(tier="hd")
        self.assertEqual(seen, [2, 2])
        self.assertEqual((self.root / dest).read_bytes(), GOOD)

    def test_sync_repairs_corrupt_file_by_chunk(self):
        # 已装好的公共文件坏了一个分块：--recheck 只重取该分块，不整文件重下。
        # 同大小的损坏不会改变清单指纹，普通 ww sync 按约定跳过复核，所以这里显式要求重查。
        self.prepare_full_download()
        self.manager.download_full("uhd")
        target = "Client/Content/Paks/common.pak"
        half = len(GOOD) // 2
        chunks = [
            {"start": 0, "end": half - 1, "md5": md5(GOOD[:half])},
            {"start": half, "end": len(GOOD) - 1, "md5": md5(GOOD[half:])},
        ]
        self.manager._game_index = {"resource": [{**item(target), "chunkInfos": chunks}]}
        bad = bytearray(GOOD)
        bad[half] ^= 0xFF
        self.put(target, bytes(bad))
        self.manager.md5_cache.clear(self.root / target)
        self.server.requests.clear()
        self.manager.sync_files(force_check_md5=True)
        self.assertEqual((self.root / target).read_bytes(), GOOD)
        ranges = [r for path, r in self.server.requests if r and path.endswith(target)]
        self.assertEqual(ranges, [f"bytes={half}-{len(GOOD) - 1}"])

    def test_corrupt_base_same_size_is_repaired(self):
        self.prepare_full_download("hd")
        self.put("Client/Content/Paks/common.pak", b"x" * len(GOOD))
        self.manager.download_full()
        self.assertEqual((self.root / "Client/Content/Paks/common.pak").read_bytes(), GOOD)

    def test_global_unknown_tier_fails_before_network(self):
        manager = WGameManager(self.root, "global")
        with patch.object(manager, "_http_get_json") as fetch, self.assertRaises(ConfigError):
            manager.download_full("invalid")
        fetch.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_incremental_plan_uses_tier_remembered_by_initial_install(self):
        self.prepare_full_download()
        self.manager.download_full("uhd")
        pack = self.bundle["resourcePacks"]["uhd"]
        pack["version"] = "3.9.0"
        pack["patchConfig"] = [{"version": "3.8.0", "indexFile": "manifest.json"}]
        plan = ResourceUpdater(self.manager)._create_plan(None)
        self.assertEqual(plan["tier"], "uhd")
        self.assertEqual(set(plan["packs"]), {"common", "uhd"})
        self.assertEqual(plan["packs"]["uhd"]["from_version"], "3.8.0")
        self.assertEqual(plan["packs"]["uhd"]["to_version"], "3.9.0")

    def test_bad_base_manifest_rejected_before_writes(self):
        self.prepare_full_download()
        invalid = [
            [item("Client/../escape.pak")],
            [item("/absolute.pak")],
            [item("Client/Content")],
            [item("WWM_resource_state.json")],
            [item("launcherDownloadConfig/uhd.json")],
            [item("Client/a.pak"), item("client/A.pak")],
            [item("Client/a"), item("Client/a/b")],
            [{**item("Client/a.pak"), "md5": "invalid"}],
        ]
        for resources in invalid:
            with self.subTest(resources=resources):
                self.manager._game_index = {"resource": resources}
                with self.assertRaises(ConfigError):
                    self.manager.download_full("uhd")
                self.assertEqual(list(self.root.iterdir()), [])

    def test_global_hd_stays_on_own_channel(self):
        self.prepare_full_download("hd")
        self.manager.server_type = "global"
        self.manager.config = WGameManager(self.root, "global").config
        with patch.object(self.manager, "get_bundle_config") as quality:
            self.manager.download_full("hd")
        quality.assert_not_called()
        self.assertTrue((self.root / "Client/Content/HD/hd.pak").is_file())
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["appId"], self.manager.config["appId"])

    def test_base_failure_preserves_previous_selection(self):
        self.prepare_full_download()
        state = {"active_tier": "sd", "versions": {"common": "3.7.1", "sd": "3.7.1"}, "incomplete": []}
        self.manager._write_local_json(".ww_manager/state.json", state)
        with patch.object(self.manager, "_batch_download", return_value=1), self.assertRaises(NetworkError):
            self.manager.download_full("uhd")
        self.assertEqual(self.manager.current_resource_tier(), "sd")
        self.assertNotIn("uhd", self.manager._read_resource_state()["versions"])
        self.assertFalse((self.root / "launcherDownloadConfig.json").exists())

    def test_channel_metadata_update_with_removed_active_tier(self):
        self.prepare_full_download()
        self.manager._write_local_json(
            ".ww_manager/state.json", {"active_tier": None, "versions": {}, "incomplete": []}
        )
        self.manager._update_local_config()
        self.assertIsNone(self.manager._read_resource_state()["active_tier"])
        self.assertNotIn("hd", self.manager._read_resource_state()["versions"])

    def test_download_cli_passes_explicit_tier(self):
        for tier in ("hd", "sd", "uhd"):
            with self.subTest(tier=tier), patch.object(self.manager, "download_full") as download:
                result = self.invoke("download", "cn", tier)
                self.assertEqual(result.exit_code, 0, result.output)
                download.assert_called_once_with(tier=tier, force_space=False)

    def test_same_version_checkout_does_not_warn_tier_is_outdated(self):
        self.manager.download_resource_tier("uhd")
        cfg = self.read_json("launcherDownloadConfig.json")
        cfg["version"] = self.bundle["resourcePacks"]["uhd"]["version"]
        self.manager._write_local_json("launcherDownloadConfig.json", cfg)
        with patch("ww_manager.core.logger.warning") as warning:
            self.manager.remind_resource_tiers()
        warning.assert_not_called()

    def test_download_progress_counts_resume_once(self):
        for endpoint in ("ok", "ignore-range", "wrong-range"):
            with self.subTest(endpoint=endpoint), create_download_progress() as progress:
                path = self.root / "download.pak"
                self.put("download.pak.temp", GOOD[:5])
                task = progress.add_task("Total", total=len(GOOD))
                self.assertTrue(
                    download_single_file(self.url + endpoint, path, len(GOOD), progress, task, expected_md5=md5(GOOD))
                )
                self.assertEqual(progress.tasks[0].completed, len(GOOD))

    def test_remove_symlink_cannot_delete_outside(self):
        outside = self.root / "outside"
        outside.mkdir()
        keep = outside / "keep"
        keep.write_bytes(GOOD)
        (self.root / "Client/Content").mkdir(parents=True)
        (self.root / "Client/Content/UHD").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ConfigError):
            self.manager.remove_resource_tier("uhd")
        self.assertEqual(keep.read_bytes(), GOOD)

    def test_temp_symlink_rejected(self):
        keep = self.put("outside", GOOD)
        (self.root / "Client/Content/UHD").mkdir(parents=True)
        (self.root / (DEST + ".temp")).symlink_to(keep)
        with self.assertRaises(ConfigError):
            self.manager.download_resource_tier("uhd")
        self.assertEqual(keep.read_bytes(), GOOD)

    def test_missing_tier_cli_does_not_download(self):
        result = self.invoke("resource")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("安装情况", result.output)
        self.assertEqual(self.server.requests, [])

    def test_resource_action_options_require_tier(self):
        for option in ("--remove", "--force-md5", "--config-url"):
            args = ["resource", option]
            if option == "--config-url":
                args.append("https://example.invalid/config.json")
            result = self.invoke(*args)
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("须指定档位", result.output)
        self.assertEqual(self.server.requests, [])

    def test_disk_space_uses_nearest_existing_target_parent(self):
        manager = WGameManager(self.root / "new" / "game", "cn")
        with patch("ww_manager.base.download.shutil.disk_usage", return_value=SimpleNamespace(free=123)) as usage:
            self.assertEqual(manager.available_disk_space(), 123)
        usage.assert_called_once_with(self.root)
        self.assertFalse((self.root / "new").exists())

    def test_disk_space_can_read_real_temporary_filesystem(self):
        free = self.manager.available_disk_space()
        self.assertIsInstance(free, int)
        assert free is not None
        self.assertGreaterEqual(free, 0)

    def test_resource_space_refusal_preserves_existing_files_and_records(self):
        old = self.put(DEST, b"old")
        cfg = self.put("launcherDownloadConfig.json", b'{"bundles":{"UHD":{"version":"old"}}}')
        marker = self.put(".ww_manager/tiers/uhd.json", b'{"packName":"uhd","version":"old"}')
        with patch.object(self.manager, "available_disk_space", return_value=0):
            result = self.invoke("resource", "uhd")
        self.assertNotEqual(result.exit_code, 0, result.output)
        for text in ("空间不足", "差额", "--force"):
            self.assertIn(text, result.output)
        self.assertEqual(old.read_bytes(), b"old")
        self.assertEqual(cfg.read_bytes(), b'{"bundles":{"UHD":{"version":"old"}}}')
        self.assertEqual(marker.read_bytes(), b'{"packName":"uhd","version":"old"}')
        self.assertFalse((self.root / ".ww_manager/state.json").exists())
        self.assertEqual(self.server.requests, [("/manifest.json", None)])

    def test_resource_force_bypasses_space_only(self):
        with patch.object(self.manager, "available_disk_space", return_value=0):
            result = self.invoke("resource", "uhd", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()

    def test_resource_force_does_not_bypass_post_download_verification(self):
        with (
            patch.object(self.manager, "available_disk_space", return_value=0),
            patch.object(self.manager, "_batch_download", return_value=0),
        ):
            result = self.invoke("resource", "uhd", "--force")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("档位文件校验失败", result.output)
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())

    def test_space_exactly_equal_to_pending_files_is_accepted(self):
        self.server.resources = [item(), item("Client/Content/UHD/second.pak")]
        self.put(DEST, GOOD)
        with patch.object(self.manager, "available_disk_space", return_value=len(GOOD)):
            self.manager.download_resource_tier("uhd")
        self.assertEqual((self.root / "Client/Content/UHD/second.pak").read_bytes(), GOOD)
        self.assertNotIn(("/files/" + DEST, None), self.server.requests)

    def test_installed_explicit_verification_needs_no_free_space(self):
        self.manager.download_resource_tier("uhd")
        self.server.requests.clear()
        with patch.object(self.manager, "available_disk_space", return_value=0):
            self.manager.download_resource_tier("uhd")
        self.assertEqual(self.server.requests, [("/manifest.json", None)])

    def test_full_download_checks_combined_size_before_any_payload(self):
        self.prepare_full_download("uhd")
        with patch.object(self.manager, "available_disk_space", return_value=len(GOOD)):
            with self.assertRaises(DiskSpaceError):
                self.manager.download_full("uhd")
        self.assertEqual(self.server.requests, [("/manifest.json", None)])
        self.assertFalse((self.root / "Client").exists())
        self.assertFalse((self.root / ".ww_manager/state.json").exists())

    def test_full_hd_download_checks_space(self):
        self.prepare_full_download("hd")
        with patch.object(self.manager, "available_disk_space", return_value=len(GOOD)):
            result = self.invoke("download", "bilibili")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("空间不足", result.output)
        self.assertEqual(self.server.requests, [])
        self.assertFalse((self.root / "Client").exists())

    def test_full_download_force_propagates_to_combined_install(self):
        self.prepare_full_download("uhd")
        with patch.object(self.manager, "available_disk_space", return_value=0):
            result = self.invoke("download", "bilibili", "uhd", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.registered()

    def test_unknown_disk_space_warns_without_claiming_sufficient(self):
        with (
            patch("ww_manager.base.download.shutil.disk_usage", side_effect=OSError("unavailable")),
            patch("ww_manager.core.logger.warning") as warning,
        ):
            self.manager.download_resource_tier("uhd")
        self.assertTrue(any("无法保证空间充足" in str(call) for call in warning.call_args_list))
        self.registered()

    def test_menu_preview_uses_official_sizes_without_writing(self):
        self.server.resources = [dict(item(), size="24")]
        rows = self.manager.resource_menu_data()
        uhd = next(row for row in rows if row["tier"] == "uhd")
        self.assertEqual(uhd["total_size"], 24)
        self.assertEqual(uhd["download_size"], 24)
        self.assertIsNone(uhd["error"])
        self.assertFalse(uhd["installed"])
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.server.requests, [("/manifest.json", None)])

    def test_menu_select_installed_changes_default_without_hash_or_download(self):
        self.manager.download_resource_tier("uhd")
        state = self.manager._read_resource_state()
        state["active_tier"] = "hd"
        self.manager._write_local_json(".ww_manager/state.json", state)
        self.server.requests.clear()
        prepared = self.manager._prepare_resource_tier("uhd")
        self.server.requests.clear()
        with (
            patch.object(MD5Cache, "get", side_effect=AssertionError("不得重复校验")),
            self.assertLogs("WW_Manager", level="INFO") as logs,
        ):
            self.manager.select_resource_tier("uhd", prepared)
        self.assertEqual(self.manager.current_resource_tier(), "uhd")
        self.assertEqual(self.server.requests, [])
        self.assertTrue(any("-krqlv=uhd" in line and "-krqlv=UHD" not in line for line in logs.output))

    def test_menu_outdated_tier_is_not_treated_as_ready(self):
        self.manager.download_resource_tier("uhd")
        self.bundle["resourcePacks"]["uhd"]["version"] = "3.9.0"
        row = next(row for row in self.manager.resource_menu_data() if row["tier"] == "uhd")
        self.assertFalse(row["installed"])
        self.manager.select_resource_tier("uhd", row["prepared"])
        self.assertEqual(self.manager.resource_pack_version("uhd"), "3.9.0")

    def test_menu_cancel_is_read_only(self):
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.return_value = None
            result = self.invoke("resource")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(list(self.root.iterdir()), [])
        options = menu.call_args.args[0]
        uhd = next(option for option in options if option.key == "uhd")
        self.assertIn("完整包", uhd.details)
        self.assertIn("本次下载", uhd.details)
        self.assertEqual(uhd.description_style, "red bold")

    def test_menu_select_uninstalled_downloads_and_registers(self):
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.return_value = MenuOption("uhd", "UHD")
            with self.assertLogs("WW_Manager", level="INFO") as logs:
                result = self.invoke("resource")
        self.assertEqual(result.exit_code, 0, result.output)
        self.registered()
        self.assertEqual(self.manager.current_resource_tier(), "uhd")
        self.assertTrue(any("-krqlv=uhd" in line and "-krqlv=UHD" not in line for line in logs.output))

    def test_menu_force_unblocks_space_but_not_unavailable_tiers(self):
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch.object(self.manager, "available_disk_space", return_value=0),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.return_value = None
            result = self.invoke("resource")
            self.assertEqual(result.exit_code, 0, result.output)
            options = menu.call_args.args[0]
            self.assertIn("空间不足", next(o for o in options if o.key == "uhd").blocked_reason or "")
            result = self.invoke("resource", "--force")
            self.assertEqual(result.exit_code, 0, result.output)
            options = menu.call_args.args[0]
            self.assertIsNone(next(o for o in options if o.key == "uhd").blocked_reason)
            self.assertIsNotNone(next(o for o in options if o.key == "sd").blocked_reason)

    def test_menu_force_passes_through_to_real_installer(self):
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch.object(self.manager, "available_disk_space", return_value=0),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.return_value = MenuOption("uhd", "UHD")
            result = self.invoke("resource", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        self.registered()

    def test_menu_remove_defaults_to_cancel_even_with_force(self):
        self.manager.download_resource_tier("uhd")
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.side_effect = [MenuOption("uhd", "极致", action="remove"), None]
            result = self.invoke("resource", "--force", input="\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(str(self.root / "Client/Content/UHD"), result.output)
        self.assertIn("自行放置的文件", result.output)
        self.assertIn("[y/N]", result.output)
        self.assertEqual(menu.call_count, 2)
        self.assertEqual(menu.call_args.kwargs["initial_key"], "uhd")
        after = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_menu_remove_confirmed_removes_only_highlighted_tier_and_refreshes(self):
        self.manager.download_resource_tier("uhd")
        self.put("Client/Content/UHD/custom-note.txt", b"custom")
        hd = self.put("Client/Content/HD/keep.pak", b"keep-hd")
        common = self.put("Client/Content/Paks/common.pak", b"keep-common")
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.side_effect = [MenuOption("uhd", "极致", action="remove"), None]
            result = self.invoke("resource", input="y\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse((self.root / "Client/Content/UHD").exists())
        self.assertFalse((self.root / ".ww_manager/tiers/uhd.json").exists())
        self.assertIsNone(self.manager._read_resource_state()["active_tier"])
        self.assertEqual(hd.read_bytes(), b"keep-hd")
        self.assertEqual(common.read_bytes(), b"keep-common")
        self.assertEqual(menu.call_count, 2)
        self.assertIsNone(menu.call_args.args[1])
        uhd = next(option for option in menu.call_args.args[0] if option.key == "uhd")
        self.assertIn("未安装", uhd.description)

    def test_menu_can_remove_local_tier_when_its_remote_manifest_is_unavailable(self):
        self.manager.download_resource_tier("uhd")
        self.bundle["resourcePacks"].clear()
        with (
            patch("ww_manager.commands.interactive.interactive_terminal", return_value=True),
            patch("ww_manager.commands.interactive.build_selection_menu") as menu,
        ):
            menu.return_value.run.side_effect = [MenuOption("uhd", "极致", action="remove"), None]
            result = self.invoke("resource", input="y\n")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertFalse((self.root / "Client/Content/UHD").exists())

    def test_menu_rechecks_space_at_actual_install(self):
        prepared = self.manager._prepare_resource_tier("uhd")
        with patch.object(self.manager, "available_disk_space", return_value=0):
            with self.assertRaises(DiskSpaceError):
                self.manager.select_resource_tier("uhd", prepared)
        self.assertFalse((self.root / "Client").exists())

    def test_unknown_download_size_warns_but_known_shortage_still_refuses(self):
        with (
            patch.object(self.manager, "available_disk_space", return_value=0),
            patch("ww_manager.core.logger.warning") as warning,
        ):
            self.manager._check_download_space([{"size": None}])
            self.assertTrue(any("大小未知" in str(call) for call in warning.call_args_list))
            with self.assertRaises(DiskSpaceError):
                self.manager._check_download_space([{"size": 1}, {"size": None}])

    def test_zero_byte_file_is_not_reported_as_unknown_size(self):
        with (
            patch.object(self.manager, "available_disk_space", return_value=0),
            patch("ww_manager.core.logger.warning") as warning,
        ):
            self.manager._check_download_space([{"size": 0}])
        warning.assert_not_called()

    def test_sync_refuses_space_and_force_can_repair(self):
        self.prepare_full_download("hd")
        with patch.object(self.manager, "available_disk_space", return_value=0):
            result = self.invoke("sync")
            self.assertNotEqual(result.exit_code, 0, result.output)
            self.assertIn("空间不足", result.output)
            self.assertEqual(self.server.requests, [])
            result = self.invoke("sync", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.manager.resource_pack_version("hd"), "3.8.0")

    def test_sync_new_passes_force_to_repair(self):
        with patch.object(self.manager, "verify_new_version", return_value=True) as verify:
            result = self.invoke("sync", "--new", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        verify.assert_called_once_with(force_space=True)

    def hash_calls(self):
        """返回调用期实际算过哈希的文件名列表；调用方负责包 patch。"""
        hashed = []
        real = hashes.safe_file_md5

        def counting(path, on_bytes=None):
            hashed.append(Path(path))
            return real(path, on_bytes=on_bytes)

        return hashed, counting

    def drop_md5_cache(self):
        """删掉摘要缓存，只留清单指纹与文件大小可依据。"""
        cache_path = self.root / ".ww_manager/md5_cache.json"
        cache_path.unlink(missing_ok=True)
        self.manager.md5_cache = MD5Cache(cache_path, self.root)

    def test_sync_skips_hash_when_manifest_and_sizes_unchanged(self):
        self.prepare_full_download("hd")
        self.manager.sync_files()
        self.assertIn("verified", self.manager._read_resource_state())
        self.drop_md5_cache()
        hashed, counting = self.hash_calls()
        with patch("ww_manager.game.hashes.safe_file_md5", counting):
            self.manager.sync_files()
        self.assertEqual(hashed, [], "清单与大小未变时不应再算哈希")

    def test_sync_rechecks_when_a_file_size_changes(self):
        self.prepare_full_download("hd")
        self.manager.sync_files()
        self.drop_md5_cache()
        self.put("Client/Content/Paks/common.pak", GOOD + b"x")
        hashed, counting = self.hash_calls()
        with patch("ww_manager.game.hashes.safe_file_md5", counting):
            self.manager.sync_files()
        self.assertTrue(hashed, "大小变了就应重新校验")
        self.assertEqual((self.root / "Client/Content/Paks/common.pak").read_bytes(), GOOD)

    def test_sync_recheck_flag_bypasses_verification_gate(self):
        with (
            patch("ww_manager.cli.WGameManager") as manager,
            patch("ww_manager.cli.get_game_path", return_value=self.root),
        ):
            result = CliRunner().invoke(app, ["sync"])
            self.assertEqual(result.exit_code, 0, result.output)
            manager.return_value.sync_files.assert_called_once_with(force_check_md5=False, force_space=False)
            result = CliRunner().invoke(app, ["sync", "--recheck"])
            self.assertEqual(result.exit_code, 0, result.output)
            manager.return_value.sync_files.assert_called_with(force_check_md5=True, force_space=False)

    def checkout_contexts(self):
        self.put(DEST, b"old")
        self.put("launcherDownloadConfig.json", b'{"appId":"10003","version":"3.8.0"}')
        source = {"resource": [item(data=b"old")], "version": "3.8.0"}
        target = {
            "resource": [item()],
            "version": "3.8.0",
            "cdn": self.url,
            "res_base": "files",
            "info": {"default": {"version": "3.8.0"}},
        }
        return {"cn": source, "bilibili": target}

    def test_checkout_refuses_before_backups_or_game_changes(self):
        contexts = self.checkout_contexts()
        before = (self.root / "launcherDownloadConfig.json").read_bytes()
        with (
            patch.object(self.manager, "_fetch_server_context", side_effect=lambda server, *_: contexts[server]),
            patch.object(self.manager, "available_disk_space", return_value=0),
        ):
            result = self.invoke("checkout", "bilibili")
        self.assertNotEqual(result.exit_code, 0, result.output)
        self.assertIn("空间不足", result.output)
        self.assertEqual((self.root / DEST).read_bytes(), b"old")
        self.assertEqual((self.root / "launcherDownloadConfig.json").read_bytes(), before)
        self.assertFalse(self.manager.diff_cache_dir.exists())
        self.assertEqual(self.server.requests, [])

    def test_checkout_force_downloads_diff_and_verifies(self):
        contexts = self.checkout_contexts()
        with (
            patch.object(self.manager, "_fetch_server_context", side_effect=lambda server, *_: contexts[server]),
            patch.object(self.manager, "available_disk_space", return_value=0),
        ):
            result = self.invoke("checkout", "bilibili", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["appId"], self.manager.config["appId"])

    def test_checkout_cache_only_does_not_require_download_space(self):
        contexts = self.checkout_contexts()
        cached = self.manager._server_cache_path("bilibili", DEST)
        cached.parent.mkdir(parents=True)
        cached.write_bytes(GOOD)
        with (
            patch.object(self.manager, "_fetch_server_context", side_effect=lambda server, *_: contexts[server]),
            patch.object(self.manager, "available_disk_space", return_value=0),
        ):
            self.manager.checkout("bilibili")
        self.assertEqual((self.root / DEST).read_bytes(), GOOD)
        self.assertEqual(self.server.requests, [])

    def test_checkout_space_refusal_preserves_cache_due_for_reset(self):
        contexts = self.checkout_contexts()
        cached = self.manager._server_cache_path("bilibili", DEST)
        cached.parent.mkdir(parents=True)
        cached.write_bytes(GOOD)
        self.manager._save_cache_manifest({"major_minor": [3, 7]})
        with (
            patch.object(self.manager, "_fetch_server_context", side_effect=lambda server, *_: contexts[server]),
            patch.object(self.manager, "available_disk_space", return_value=0),
            self.assertRaises(DiskSpaceError),
        ):
            self.manager.checkout("bilibili")
        self.assertEqual(cached.read_bytes(), GOOD)
        self.assertEqual(self.manager._load_cache_manifest()["major_minor"], [3, 7])
        self.assertEqual((self.root / DEST).read_bytes(), b"old")

    def test_checkout_force_sync_propagates_space_bypass(self):
        contexts = self.checkout_contexts()
        with (
            patch.object(self.manager, "_fetch_server_context", side_effect=lambda server, *_: contexts[server]),
            patch.object(self.manager, "sync_files") as sync,
        ):
            result = self.invoke("checkout", "bilibili", "--force-sync", "--force")
        self.assertEqual(result.exit_code, 0, result.output)
        sync.assert_called_once_with(force_check_md5=True, force_space=True)

    def test_downloader_range_resume(self):
        path = self.root / "download.pak"
        self.put("download.pak.temp", GOOD[:5])
        self.assertTrue(download_single_file(self.url + "ok", path, len(GOOD), expected_md5=md5(GOOD)))
        self.assertEqual(path.read_bytes(), GOOD)
        self.assertIn(("/ok", "bytes=5-"), self.server.requests)

    def test_downloader_ignored_range_restarts(self):
        path = self.root / "download.pak"
        self.put("download.pak.temp", GOOD[:5])
        self.assertTrue(download_single_file(self.url + "ignore-range", path, len(GOOD), expected_md5=md5(GOOD)))
        self.assertEqual(path.read_bytes(), GOOD)

    def test_downloader_wrong_range_never_corrupts_final(self):
        path = self.put("download.pak", b"old")
        self.put("download.pak.temp", GOOD[:5])
        self.assertTrue(download_single_file(self.url + "wrong-range", path, len(GOOD), expected_md5=md5(GOOD)))
        self.assertEqual(path.read_bytes(), GOOD)
        self.assertIn(("/wrong-range", None), self.server.requests)

    def test_downloader_bad_payload_keeps_old_file(self):
        path = self.put("download.pak", b"old")
        self.assertFalse(download_single_file(self.url + "corrupt", path, len(GOOD), expected_md5=md5(GOOD)))
        self.assertEqual(path.read_bytes(), b"old")


if __name__ == "__main__":
    unittest.main()
