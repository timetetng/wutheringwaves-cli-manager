"""分包更新编排回归；所有索引/文件走本地 HTTP，不接触真实游戏或线上渠道。"""

import copy
import hashlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from rich.console import Console
from rich.progress import Progress
from settings_stub import stub_settings
from typer.testing import CliRunner

from ww_manager.base import settings
from ww_manager.cli import app
from ww_manager.commands import resource_updates as updates_module
from ww_manager.commands.resource_updates import HISTORY, PLAN, PackIncrementalManager, ResourceUpdater
from ww_manager.core import ConfigError, DiskSpaceError, NetworkError, WGameManager, WWError
from ww_manager.game.schedule import ScheduleHint
from ww_manager.game.tiers import TIER_UNFINISHED
from ww_manager.incremental import engine as engine_module

OLD = b"old-release-data"
NEW = b"new-release-resource-content"
SOURCE = "3.7.1"
TARGET = "3.8.0"


def setUpModule():
    # 单元测试不联网：锁定既有 wine + hpatchz 分支，krpatch 接线由 test_krpatch.py 覆盖。
    os.environ["WW_APPLIER"] = "hpatchz"


def tearDownModule():
    os.environ.pop("WW_APPLIER", None)


def file_item(dest, payload=NEW):
    return {"dest": dest, "size": len(payload), "md5": hashlib.md5(payload, usedforsecurity=False).hexdigest()}


def destination(pack):
    return "Client/Content/Paks/common.pak" if pack == "common" else f"Client/Content/{pack.upper()}/data.pak"


class TestServer(ThreadingHTTPServer):
    payloads: dict
    requested: list


class CDN(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        assert isinstance(self.server, TestServer)
        self.server.requested.append(self.path)
        payload = self.server.payloads.get(self.path)
        if payload is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ResourceUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TestServer(("127.0.0.1", 0), CDN)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-pack-update-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        pipeline_off = stub_settings(**{"incremental.pipeline_apply": False})
        pipeline_off.start()
        self.addCleanup(pipeline_off.stop)
        self.server.payloads = {}
        self.server.requested = []
        self.owner = WGameManager(self.root, "cn")
        self.owner._write_local_json(
            "launcherDownloadConfig.json",
            {
                "appId": "10003",
                "version": SOURCE,
                "custom": 42,
            },
        )
        self.bundle = {"resourcePacks": {}, "cdnList": [{"K1": 1, "K2": 1, "P": 1, "url": self.url}]}
        for name in ("common", "hd", "sd", "uhd"):
            self.bundle["resourcePacks"][name] = {
                "version": TARGET,
                "baseUrl": "files",
                "indexFile": f"full/{name}.json",
                "patchConfig": [{"version": SOURCE, "indexFile": f"patch/{name}.json", "baseUrl": "files"}],
            }
            self.set_index(name, {"resource": [file_item(destination(name))], "deleteFiles": []})
            self.serve_json(f"/full/{name}.json", {"resource": [file_item(destination(name))]})
            self.server.payloads[f"/files/{destination(name)}"] = NEW
            self.put(destination(name), OLD)
        self.choose("uhd")
        mocked = patch.object(self.owner, "get_bundle_config", side_effect=lambda *_: copy.deepcopy(self.bundle))
        mocked.start()
        self.addCleanup(mocked.stop)
        sleeper = patch("ww_manager.incremental.engine.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.updater = ResourceUpdater(self.owner)

    def put(self, relative, payload):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def serve_json(self, url, data):
        self.server.payloads[url] = json.dumps(data).encode()

    def set_index(self, pack, index):
        self.serve_json(f"/patch/{pack}.json", index)

    def set_multi_group_index(self, pack, sizes):
        """为 pack 构造 len(sizes) 个独立组，每组输出多少字节由 sizes 指定。"""
        groups, served = [], []
        for idx, size in enumerate(sizes):
            dest = (
                f"Client/Content/Paks/g{idx}.pak" if pack == "common" else f"Client/Content/{pack.upper()}/g{idx}.pak"
            )
            payload = bytes([65 + idx % 26]) * size
            self.put(dest, OLD)
            name = f"{pack}{idx}.krpdiff"
            self.server.payloads[f"/files/{name}"] = b"p"
            groups.append({"dest": name, "srcFiles": [file_item(dest, OLD)], "dstFiles": [file_item(dest, payload)]})
            served.append(file_item(name, b"p"))
        self.set_index(pack, {"resource": served, "groupInfos": groups})
        return groups

    def read_json(self, relative):
        return json.loads((self.root / relative).read_text())

    def choose(self, tier):
        self.owner._register_installed_tier(tier, SOURCE, {})
        self.owner._write_local_json(
            ".ww_manager/state.json",
            {
                "active_tier": tier,
                "versions": {"common": SOURCE, tier: SOURCE},
                "common_server": "cn",
                "incomplete": [],
            },
        )

    def test_current_versions_with_no_predownload_create_no_plan(self):
        self.bundle["predownload"] = None
        for config in self.bundle["resourcePacks"].values():
            config["version"] = SOURCE
        with self.assertRaisesRegex(ConfigError, "没有可用的分包更新"):
            self.updater.download()
        self.assertFalse((self.root / PLAN).exists())

    def test_unknown_predownload_format_is_not_guessed(self):
        # 正式版已无增量时才会消费 predownload；未知结构仍拒绝，不猜格式。
        self.bundle["predownload"] = {"future_format": True}
        for config in self.bundle["resourcePacks"].values():
            config["version"] = SOURCE
        with self.assertRaisesRegex(ConfigError, "可能未适配"):
            self.updater.download()
        self.assertFalse((self.root / PLAN).exists())
        self.assertEqual((self.root / destination("common")).read_bytes(), OLD)

    def prepare_predownload(self):
        """正式版无增量，predownload 提供下一版本（结构与顶层同构）。"""
        for config in self.bundle["resourcePacks"].values():
            config["version"] = SOURCE
        pre = {"bundles": {}, "resourcePacks": {}}
        for name in ("common", "hd", "sd", "uhd"):
            pre["bundles"][name.upper()] = {"resourcePacks": ["common", name]}
            pre["resourcePacks"][name] = {
                "version": TARGET,
                "baseUrl": "files",
                "indexFile": f"pfull/{name}.json",
                "patchConfig": [{"version": SOURCE, "indexFile": f"ppatch/{name}.json", "baseUrl": "files"}],
            }
            self.serve_json(f"/ppatch/{name}.json", {"resource": [file_item(destination(name))], "deleteFiles": []})
        self.bundle["predownload"] = pre

    def test_predownload_plan_uses_official_channel_when_formal_is_current(self):
        self.prepare_predownload()
        with (
            patch(
                "ww_manager.commands.resource_updates.load_schedule_hint",
                return_value=ScheduleHint("4.0", 0, 3600, None),
            ),
            self.assertLogs("WW_Manager", level="INFO") as logs,
        ):
            self.assertTrue(self.updater.download())
        self.assertIn("维护时间 1970-01-01 08:00~09:00（UTC+8），维护结束前请勿 apply", "\n".join(logs.output))
        plan = self.read_json(PLAN)
        self.assertTrue(plan["predownload"])
        self.assertTrue(plan["ready"])
        self.assertEqual(plan["release_kind"], "minor")
        self.assertEqual(plan["apply_policy"], "immediate")
        for name in ("common", "uhd"):
            self.assertEqual(plan["packs"][name]["from_version"], SOURCE)
            self.assertEqual(plan["packs"][name]["to_version"], TARGET)
        # 索引与数据必须来自预下载通道，而不是正式版通道。
        self.assertTrue(any(f"/ppatch/{name}.json" in u for name in ("common", "uhd") for u in self.server.requested))
        self.assertFalse(any(f"/patch/{name}.json" in u for name in ("common", "uhd") for u in self.server.requested))
        # 游戏文件在 apply 前保持不变。
        self.assertEqual((self.root / destination("common")).read_bytes(), OLD)

    def test_predownload_ignored_while_formal_update_pending(self):
        self.prepare_predownload()
        # 正式版仍有 3.7.1 -> 3.8.0 增量时优先正式版，不消费 predownload。
        for name in ("common", "hd", "sd", "uhd"):
            self.bundle["resourcePacks"][name]["version"] = TARGET
        self.assertTrue(self.updater.download())
        plan = self.read_json(PLAN)
        self.assertFalse(plan["predownload"])
        self.assertEqual(plan["release_kind"], "minor")
        self.assertEqual(plan["apply_policy"], "immediate")
        self.assertFalse(any(u.startswith("/ppatch/") for u in self.server.requested))

    def test_tier_pack_may_write_versioned_saved_resources(self):
        # 3.7.0 起官方把版本化可选包放 Client/Saved/Resources/<版本>/；不得超过本包目标版本。
        allowed = f"Client/Saved/Resources/{TARGET}/Option_Pack_DianDaoTa_UHD/Base/pakchunk50.pak"
        self.set_index("uhd", {"resource": [file_item(allowed)], "deleteFiles": []})
        self.server.payloads[f"/files/{allowed}"] = NEW
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.assertEqual((self.root / allowed).read_bytes(), NEW)

    def test_tier_pack_may_write_older_versioned_saved_resources(self):
        allowed = f"Client/Saved/Resources/{SOURCE}/Option_Pack_DianDaoTa_UHD/Base/pakchunk50.pak"
        self.set_index("uhd", {"resource": [file_item(allowed)], "deleteFiles": []})
        self.server.payloads[f"/files/{allowed}"] = NEW
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.assertEqual((self.root / allowed).read_bytes(), NEW)

    def test_tier_saved_resources_newer_version_rejected(self):
        stale = "Client/Saved/Resources/3.9.0/Option_Pack_X_UHD/Base/pakchunk1.pak"
        self.set_index("uhd", {"resource": [file_item(stale)], "deleteFiles": []})
        with self.assertRaisesRegex(ConfigError, "清单越界"):
            self.updater.download()
        self.assertFalse((self.root / PLAN).exists())

    def test_tier_pack_may_write_video_directory(self):
        allowed = "Client/Saved/Resources/Video/uhd/Paks/518_1/Video_518_1-UHD-WindowsNoEditor.pak"
        self.set_index("uhd", {"resource": [file_item(allowed)], "deleteFiles": []})
        self.server.payloads[f"/files/{allowed}"] = NEW
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.assertEqual((self.root / allowed).read_bytes(), NEW)

    def test_tier_pack_video_other_tier_rejected(self):
        stale = "Client/Saved/Resources/Video/sd/Paks/518_1/Video_518_1-SD-WindowsNoEditor.pak"
        self.set_index("uhd", {"resource": [file_item(stale)], "deleteFiles": []})
        with self.assertRaisesRegex(ConfigError, "清单越界"):
            self.updater.download()
        self.assertFalse((self.root / PLAN).exists())

    def test_without_launcher_incremental_routes_to_auto_config(self):
        with patch("ww_manager.commands.resource_updates.ResourceUpdater.download", return_value=True) as download:
            self.assertTrue(self.owner.download_incremental())
        download.assert_called_once_with(None, force_space=False)

    def test_global_incremental_uses_pack_updater(self):
        self.owner.server_type = "global"
        self.choose("hd")
        with (
            patch("ww_manager.commands.resource_updates.ResourceUpdater.download", return_value=True) as packs,
            patch("ww_manager.commands.incremental.IncrementalManager") as legacy,
        ):
            self.assertTrue(self.owner.download_incremental())
        packs.assert_called_once()
        legacy.assert_not_called()

    def test_three_tiers_download_and_apply_without_hd_dependency(self):
        for tier in ("uhd", "sd", "hd"):
            with self.subTest(tier=tier):
                # 每轮独立源状态；此前已应用档位保留，不应参与新计划。
                self.choose(tier)
                self.owner._write_local_json(
                    "launcherDownloadConfig.json",
                    {
                        "appId": "10003",
                        "version": SOURCE,
                        "custom": 42,
                    },
                )
                for pack in ("common", "hd", "sd", "uhd"):
                    self.put(destination(pack), OLD)
                self.server.requested = []
                self.assertTrue(self.owner.download_incremental(config_url="local-fixture"))
                plan = self.read_json(PLAN)
                self.assertEqual(set(plan["packs"]), {"common", tier})
                self.assertEqual((self.root / destination(tier)).read_bytes(), OLD)
                self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], SOURCE)
                self.assertTrue((self.root / f".ww_manager/download/packs/{tier}/indexFile.json").is_file())
                self.assertTrue(self.owner.apply_incremental())
                self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], TARGET)
                self.assertEqual(self.read_json("launcherDownloadConfig.json")["custom"], 42)
                for pack in ("common", "hd", "sd", "uhd"):
                    self.assertEqual(
                        (self.root / destination(pack)).read_bytes(), NEW if pack in ("common", tier) else OLD
                    )
                self.assertFalse((self.root / PLAN).exists())
                self.assertTrue((self.root / HISTORY).is_file())
                self.assertEqual(self.owner.resource_pack_version(tier), TARGET)
                self.assertTrue(self.owner.verify_new_version())
                if tier != "hd":
                    self.assertFalse(any("/HD/" in u or "/patch/hd.json" in u for u in self.server.requested))

    def test_missing_tier_patch_does_not_download_or_fallback(self):
        self.bundle["resourcePacks"]["uhd"]["patchConfig"] = []
        with self.assertRaisesRegex(ConfigError, "暂无"):
            self.updater.download()
        self.assertFalse((self.root / PLAN).exists())
        self.assertFalse(any(u.startswith("/files/") for u in self.server.requested))
        self.assertEqual((self.root / destination("common")).read_bytes(), OLD)

    def test_missing_common_patch_rejects_entire_plan(self):
        self.bundle["resourcePacks"]["common"]["patchConfig"] = []
        with self.assertRaises(ConfigError):
            self.updater.download()
        self.assertEqual(self.server.requested, [])

    def test_same_version_pack_skips_only_itself(self):
        self.bundle["resourcePacks"]["uhd"]["version"] = SOURCE
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)
        self.assertEqual(self.owner.resource_pack_version("common"), TARGET)
        self.assertEqual(self.owner.resource_pack_version("uhd"), SOURCE)
        self.assertFalse(any("/patch/uhd.json" in u for u in self.server.requested))

    def test_empty_tier_update_is_valid_without_wine(self):
        self.set_index("uhd", {"resource": [], "deleteFiles": []})
        with patch(
            "ww_manager.incremental.engine.check_hpatchz_requirements", side_effect=AssertionError("无差分不需要 wine")
        ):
            self.assertTrue(self.updater.download())
            self.assertTrue(self.updater.apply())
        self.assertEqual(self.owner.resource_pack_version("uhd"), TARGET)
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)
        self.assertTrue(self.updater.verify())

    def test_download_failure_keeps_game_and_versions_and_not_ready(self):
        del self.server.payloads[f"/files/{destination('uhd')}"]
        with self.assertRaises(NetworkError):
            self.updater.download()
        self.assertFalse(self.read_json(PLAN)["ready"])
        for pack in ("common", "uhd"):
            self.assertEqual((self.root / destination(pack)).read_bytes(), OLD)
            self.assertEqual(self.owner.resource_pack_version(pack), SOURCE)
        with self.assertRaisesRegex(ConfigError, "尚未全部下载"):
            self.updater.apply()
        self.server.payloads[f"/files/{destination('uhd')}"] = NEW
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())

    def test_apply_reports_one_combined_summary(self):
        self.choose("uhd")
        self.assertTrue(self.owner.download_incremental(config_url="local-fixture"))
        with self.assertLogs("WW_Manager", level="INFO") as logs:
            self.assertTrue(self.owner.apply_incremental())
        text = "\n".join(logs.output)
        self.assertEqual(text.count("开始合并"), 0)  # 不再按分包各跑一轮
        self.assertEqual(text.count("应用 common 3.7.1 → 3.8.0, uhd 3.7.1 → 3.8.0"), 1)
        self.assertNotIn("个增量包（", text)
        self.assertEqual(text.count("开始迁移完整资源文件: 共 2 个"), 1)
        self.assertEqual(text.count("common + uhd 增量完成"), 1)
        self.assertIn("无差分合并组", text)
        self.assertIn("迁移 更新=2", text)
        self.assertEqual(text.count("增量更新应用完成"), 1)
        self.assertNotIn("[common]", text)
        self.assertNotIn("[uhd]", text)
        self.assertNotIn("已保存索引到缓存", text)
        self.assertNotIn("正在保存索引", text)

    def test_apply_premerged_groups_migrate_directly_with_combined_logs(self):
        payloads = {"common": b"new-common-data", "uhd": b"new-uhd-data"}
        for pack in ("common", "uhd"):
            dest = destination(pack)
            payload = payloads[pack]
            self.put(dest, OLD)
            patch_name = f"{pack}.krpdiff"
            self.server.payloads[f"/files/{patch_name}"] = b"p"
            obsolete = f"Client/Content/{'Paks' if pack == 'common' else 'UHD'}/old-{pack}.pak"
            self.put(obsolete, b"old")
            self.set_index(
                pack,
                {
                    "resource": [file_item(patch_name, b"p")],
                    "groupInfos": [
                        {"dest": patch_name, "srcFiles": [file_item(dest, OLD)], "dstFiles": [file_item(dest, payload)]}
                    ],
                    "deleteFiles": [obsolete],
                },
            )
        self.assertTrue(self.updater.download())
        plan = self.read_json(PLAN)
        for pack, payload in payloads.items():
            engine = PackIncrementalManager(self.owner, pack, plan["packs"][pack], plan)
            staged = engine._get_staged_patch_path(engine.download_dir, destination(pack))
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(payload)

        class RecordingProgress(Progress):
            def __init__(self):
                super().__init__(console=Console(file=io.StringIO()), transient=True)
                self.descriptions = []

            def add_task(self, description, *args, **kwargs):
                self.descriptions.append(str(description))
                return super().add_task(description, *args, **kwargs)

        progress = RecordingProgress()
        with (
            patch.object(updates_module, "create_apply_progress", return_value=progress),
            patch(
                "ww_manager.incremental.engine.check_hpatchz_requirements",
                side_effect=AssertionError("已预合并的差分组不需要准备补丁器"),
            ),
            patch.object(
                PackIncrementalManager,
                "_run_hpatchz",
                side_effect=AssertionError("已预合并的差分组不应重新应用"),
            ),
            self.assertLogs("WW_Manager", level="INFO") as logs,
        ):
            self.assertTrue(self.updater.apply())
        text = "\n".join(logs.output)
        self.assertEqual(text.count("应用 common 3.7.1 → 3.8.0, uhd 3.7.1 → 3.8.0"), 1)
        self.assertNotIn("正在准备应用增量更新", text)
        self.assertNotIn("开始应用 ", text)
        self.assertNotIn("使用原生补丁器", text)
        self.assertNotIn("[common]", text)
        self.assertNotIn("[uhd]", text)
        self.assertEqual(text.count("开始迁移增量输出: 共 2 个"), 1)
        self.assertEqual(text.count("已清理 2 个废弃补丁"), 1)
        self.assertIn("已预合并 2 组", text)
        self.assertTrue(any("迁移" in desc for desc in progress.descriptions))
        self.assertFalse(any("[common]" in desc or "[uhd]" in desc for desc in progress.descriptions))
        for pack, payload in payloads.items():
            self.assertEqual((self.root / destination(pack)).read_bytes(), payload)
            self.assertEqual(self.owner.resource_pack_version(pack), TARGET)
            obsolete = f"Client/Content/{'Paks' if pack == 'common' else 'UHD'}/old-{pack}.pak"
            self.assertFalse((self.root / obsolete).exists())

    def test_apply_checks_pack_caches_in_one_pass(self):
        self.assertTrue(self.updater.download())
        seen = []
        real_check = updates_module.check_files

        def record(entries, **kwargs):
            seen.append(len(list(entries)))
            return real_check(entries, **kwargs)

        with patch.object(updates_module, "check_files", side_effect=record):
            self.assertTrue(self.updater.apply())
        self.assertEqual(len(seen), 1)
        self.assertGreaterEqual(seen[0], 4)

    def test_second_pack_failure_resumes_without_reapplying_common(self):
        self.assertTrue(self.updater.download())
        original = PackIncrementalManager.migrate_outputs
        calls = []

        def fail_tier(engine, progress, stats, label=None, **kwargs):
            calls.append(engine.pack_name)
            if engine.pack_name == "uhd":
                return False
            return original(engine, progress, stats, label=label, **kwargs)

        with patch.object(PackIncrementalManager, "migrate_outputs", autospec=True, side_effect=fail_tier):
            with self.assertRaisesRegex(WWError, "主版本未升级"):
                self.updater.apply()
        self.assertEqual(calls, ["common", "uhd"])  # 迁移仍按包顺序，失败即停
        self.assertEqual(self.owner.resource_pack_version("common"), TARGET)
        self.assertEqual(self.owner.resource_pack_version("uhd"), SOURCE)
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], SOURCE)
        self.assertIn("uhd", self.owner._read_resource_state()["incomplete"])
        self.assertEqual(
            next(s for s in self.owner.resource_tier_status() if s["tier"] == "uhd")["state"], TIER_UNFINISHED
        )
        self.assertTrue(self.updater.apply())
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], TARGET)
        self.assertFalse(self.owner._read_resource_state()["incomplete"])

    def test_corrupt_tier_cache_prevents_first_pack_modification(self):
        self.assertTrue(self.updater.download())
        self.put(f".ww_manager/download/packs/uhd/resources/{destination('uhd')}", b"x" * len(NEW))
        with self.assertRaisesRegex(ConfigError, "缓存缺失或损坏"):
            self.updater.apply()
        self.assertEqual((self.root / destination("common")).read_bytes(), OLD)
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())

    def test_cached_index_tampering_rejected_before_common(self):
        self.assertTrue(self.updater.download())
        self.put(".ww_manager/download/packs/uhd/indexFile.json", b'{"resource":[]}')
        with self.assertRaisesRegex(ConfigError, "缓存版本或索引"):
            self.updater.apply()
        self.assertEqual((self.root / destination("common")).read_bytes(), OLD)

    def test_server_or_selection_change_rejects_plan(self):
        self.assertTrue(self.updater.download())
        self.owner.server_type = "bilibili"
        with self.assertRaisesRegex(ConfigError, "渠道或当前档位"):
            self.updater.apply()
        self.owner.server_type = "cn"
        state = self.owner._read_resource_state()
        state["active_tier"] = "sd"
        self.owner._write_local_json(".ww_manager/state.json", state)
        with self.assertRaisesRegex(ConfigError, "渠道或当前档位"):
            self.updater.apply()

    def test_online_target_changes_do_not_change_downloaded_plan(self):
        self.assertTrue(self.updater.download())
        self.bundle["resourcePacks"]["uhd"]["version"] = "3.9.0"
        with patch.object(self.owner, "get_bundle_config", side_effect=AssertionError("应用不查线上配置")):
            self.assertTrue(self.updater.apply())
        self.assertEqual(self.owner.resource_pack_version("uhd"), TARGET)

    def test_source_version_change_is_reported_with_context(self):
        """源版本改变时，下载失败信息带「分包增量下载失败」前缀。"""
        self.assertTrue(self.updater.download())
        self.owner._record_resource_pack("uhd", "3.6.0")
        with self.assertRaises(ConfigError) as caught:
            self.updater.download()
        self.assertIn("分包增量下载失败", str(caught.exception))

    def test_source_version_change_rejects_plan(self):
        self.assertTrue(self.updater.download())
        self.owner._record_resource_pack("uhd", "3.6.0")
        with self.assertRaisesRegex(ConfigError, "源版本已改变"):
            self.updater.apply()

    def test_index_validation_is_memoized_within_updater(self):
        plan = self.updater._create_plan(None)
        entry = plan["packs"]["uhd"]
        engine = self.updater._engine("uhd", entry, plan)
        with patch.object(self.owner, "_managed_path", wraps=self.owner._managed_path) as managed:
            engine.validate_index(entry["index"])
        self.assertEqual(managed.call_count, 0)

    def test_pack_index_paths_are_case_insensitive(self):
        """清单路径按小写前缀比较。"""
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        engine.validate_index(
            {
                "resource": [
                    file_item("client/content/uhd/data.pak"),
                    file_item(f"client/saved/resources/{TARGET}/Option_Pack_UHD/data.pak"),
                ],
                "deleteFiles": [],
            }
        )

    def test_tier_patch_may_read_and_delete_source_version_saved_resources(self):
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        src = f"Client/Saved/Resources/{SOURCE}/Option_Pack_X_UHD/Base/pakchunk1.pak"
        dst = f"Client/Saved/Resources/{TARGET}/Option_Pack_X_UHD/Base/pakchunk1.pak"
        video = "Client/Saved/Resources/Video/uhd/Paks/1/a.pak"
        engine.validate_index(
            {
                "resource": [file_item("group.krpdiff")],
                "groupInfos": [
                    {
                        "dest": "group.krpdiff",
                        "srcFiles": [file_item(src, OLD)],
                        "dstFiles": [file_item(dst), file_item(video)],
                    }
                ],
                "deleteFiles": [src],
            }
        )

    def test_tier_versioned_saved_resources_require_tier_suffix(self):
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        source_other = f"Client/Saved/Resources/{SOURCE}/Option_Pack_X_COMMON/Base/a.pak"
        target_other = f"Client/Saved/Resources/{TARGET}/Option_Pack_X_COMMON/Base/a.pak"
        with self.assertRaisesRegex(ConfigError, "清单越界"):
            engine.validate_index({"resource": [], "deleteFiles": [source_other]})
        with self.assertRaisesRegex(ConfigError, "清单越界"):
            engine.validate_index({"resource": [file_item(target_other)], "deleteFiles": []})

    def test_manifest_path_error_includes_cause_and_fix(self):
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        with self.assertRaises(ConfigError) as caught:
            engine.validate_index({"resource": [file_item("../evil.pak")], "deleteFiles": []})
        self.assertIn("原因：", str(caught.exception))
        self.assertIn("解决办法：", str(caught.exception))

    def test_tier_patch_output_cannot_use_newer_version_saved_resources(self):
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        future = "Client/Saved/Resources/3.9.0/Option_Pack_X_UHD/Base/pakchunk1.pak"
        with self.assertRaisesRegex(ConfigError, "清单越界"):
            engine.validate_index(
                {
                    "resource": [file_item("group.krpdiff")],
                    "groupInfos": [
                        {
                            "dest": "group.krpdiff",
                            "srcFiles": [file_item(future, OLD)],
                            "dstFiles": [file_item(future)],
                        }
                    ],
                    "deleteFiles": [],
                }
            )

    def test_four_zero_layout_group_download_apply_and_delete(self):
        src = f"Client/Saved/Resources/{SOURCE}/Option_Pack_X_UHD/Base/old.pak"
        dst = "Client/Saved/Resources/Video/uhd/Paks/1/a.pak"
        extra = f"Client/Saved/Resources/{TARGET}/Option_Pack_XLB_UHD/Base/new.pak"
        obsolete = f"Client/Saved/Resources/{SOURCE}/Option_Pack_X_UHD/Base/obsolete.sig"
        self.put(src, OLD)
        self.put(obsolete, b"obsolete")
        diff_dest = "update.krpdiff"
        self.server.payloads[f"/files/{diff_dest}"] = b"test-diff-transport"
        self.server.payloads[f"/files/{extra}"] = NEW
        self.set_index(
            "uhd",
            {
                "resource": [file_item(diff_dest, b"test-diff-transport"), file_item(extra)],
                "groupInfos": [
                    {
                        "dest": diff_dest,
                        "srcFiles": [file_item(src, OLD)],
                        "dstFiles": [file_item(dst)],
                    }
                ],
                "deleteFiles": [obsolete],
            },
        )
        self.assertTrue(self.updater.download())

        def simulate_patch(engine, krpdiff, output, sources, **kwargs):
            target = output / dst
            target.parent.mkdir(parents=True)
            target.write_bytes(NEW)
            return True

        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=simulate_patch),
        ):
            self.assertTrue(self.updater.apply())
        self.assertEqual((self.root / dst).read_bytes(), NEW)
        self.assertEqual((self.root / extra).read_bytes(), NEW)
        self.assertFalse((self.root / obsolete).exists())

    def test_mismatched_hd_version_never_lands_in_base_slot(self):
        """HD 包版本与基础版本不一致时登记该版本并标为未完成。"""
        self.bundle["resourcePacks"]["hd"] = {"version": "3.6.9", "baseUrl": "files", "indexFile": "full/hd.json"}
        self.owner._launcher_info = self.bundle
        self.owner._record_tier_version("hd", SOURCE)
        state = self.owner._read_resource_state()
        self.assertEqual(state["versions"]["hd"], "3.6.9")
        self.assertIn("hd", state["incomplete"])

    def test_wrong_pack_paths_rejected_before_file_download(self):
        for dest in ("Client/Content/HD/evil.pak", "Client/Content/UHD/../evil.pak", "/tmp/evil.pak"):
            with self.subTest(dest=dest):
                self.set_index("uhd", {"resource": [file_item(dest)]})
                with self.assertRaises((ConfigError, WWError)):
                    self.updater.download()
                self.assertFalse((self.root / PLAN).exists())
        self.assertFalse(any(u.startswith("/files/") for u in self.server.requested))

    def test_common_cannot_delete_tier_files(self):
        self.set_index("common", {"deleteFiles": [destination("uhd")]})
        with self.assertRaisesRegex(ConfigError, "common 清单越界"):
            self.updater.download()

    def test_group_output_cannot_escape_tier(self):
        self.set_index(
            "uhd",
            {
                "resource": [],
                "groupInfos": [
                    {
                        "dest": "one.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("hd"))],
                    }
                ],
            },
        )
        with self.assertRaisesRegex(ConfigError, "清单越界"):
            self.updater.download()

    def test_symlink_cache_rejected_before_game_change(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        (self.root / ".ww_manager").mkdir(exist_ok=True)
        (self.root / ".ww_manager/download").symlink_to(temporary.name, target_is_directory=True)
        with self.assertRaisesRegex(ConfigError, "软链接"):
            self.updater.download()

    def test_symlink_metadata_rejected_without_overwriting_external_file(self):
        sentinel = self.put("outside.txt", b"keep-external-data")
        metadata = self.root / ".ww_manager/download/packs/common/indexFile.json"
        metadata.parent.mkdir(parents=True)
        metadata.symlink_to(sentinel)
        with self.assertRaisesRegex(ConfigError, "软链接"):
            self.updater.download()
        self.assertEqual(sentinel.read_bytes(), b"keep-external-data")

    def test_diff_without_verified_transport_record_is_rejected(self):
        self.set_index(
            "uhd",
            {
                "resource": [],
                "groupInfos": [
                    {
                        "dest": "unverified.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        with self.assertRaisesRegex(ConfigError, "缺少带大小和 MD5"):
            self.updater.download()
        self.assertFalse((self.root / PLAN).exists())

    def test_cleanup_failure_after_committing_pack_is_warning_only(self):
        import shutil

        self.assertTrue(self.updater.download())
        original = shutil.rmtree

        def fail_download_cleanup(path, *args, **kwargs):
            if ".ww_manager" in Path(path).parts and "download" in Path(path).parts:
                raise PermissionError("模拟临时目录被占用")
            return original(path, *args, **kwargs)

        with patch("ww_manager.incremental.engine.shutil.rmtree", side_effect=fail_download_cleanup):
            self.assertTrue(self.updater.apply())
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], TARGET)
        self.assertFalse((self.root / PLAN).exists())
        self.assertTrue((self.root / ".ww_manager/download/packs/uhd").is_dir())

    def test_resource_sets_selection_and_remove_does_not_guess_another(self):
        self.owner.download_resource_tier("sd")
        self.assertEqual(self.owner.current_resource_tier(), "sd")
        self.assertEqual(self.owner.resource_pack_version("sd"), TARGET)
        self.owner.remove_resource_tier("uhd")
        self.assertEqual(self.owner.current_resource_tier(), "sd")
        self.owner.remove_resource_tier("sd")
        with self.assertRaisesRegex(ConfigError, "当前档位已被移除"):
            self.owner.current_resource_tier()
        self.assertTrue((self.root / destination("hd")).is_file())

    def test_missing_state_uses_detected_bundle_tier(self):
        (self.root / ".ww_manager/state.json").unlink()
        self.assertEqual(self.owner.current_resource_tier(), "uhd")

    def test_state_without_active_tier_key_is_treated_as_no_selection(self):
        # 旧版本写过的文件没有这个键。以前校验用 .get() 放行、返回的 dict 却不补键，
        # 于是所有消费者下标访问时抛 KeyError——那不是 WWError，CLI 接不住。
        self.owner._write_local_json(".ww_manager/state.json", {"versions": {}, "incomplete": []})
        self.assertIsNone(self.owner._read_resource_state()["active_tier"])
        self.assertEqual({s["tier"] for s in self.owner.resource_tier_status()}, {"hd", "sd", "uhd"})

    def test_delete_entry_that_is_a_directory_is_refused_before_apply(self):
        # deleteFiles 里出现目录时，校验阶段就拒绝（父类会跳过目录，子类却按 exists()
        # 计数——两种口径对不上就会把成功的 apply 说成失败）。这里锁住「更早拒绝」这条线。
        stale_dir = self.root / "Client/Content/UHD/stale_dir"
        stale_dir.mkdir(parents=True, exist_ok=True)
        (stale_dir / "inner.pak").write_bytes(OLD)
        self.set_index(
            "uhd",
            {
                "resource": [file_item(destination("uhd"))],
                "deleteFiles": ["Client/Content/UHD/stale_dir"],
            },
        )
        with self.assertRaisesRegex(ConfigError, "不是普通文件"):
            self.updater.download()
        self.assertTrue(stale_dir.is_dir())

    def test_apply_succeeds_when_plan_file_vanished_mid_run(self):
        # 计划文件在 apply 期间被外部删掉（用户清理、或上次跑完没写历史）时，
        # 更新其实已经做完；末尾的 unlink 不该把成功变成失败。
        self.assertTrue(self.updater.download())
        original = ResourceUpdater._validate_sources

        def validate_then_lose_plan(updater, plan):
            original(updater, plan)
            (self.root / PLAN).unlink(missing_ok=True)

        with patch.object(ResourceUpdater, "_validate_sources", autospec=True, side_effect=validate_then_lose_plan):
            self.assertTrue(self.owner.apply_incremental())
        self.assertEqual(self.read_json("launcherDownloadConfig.json")["version"], TARGET)
        self.assertFalse((self.root / PLAN).exists())

    def test_verify_checks_pack_files_in_one_pass(self):
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.put(destination("common"), OLD)
        self.put(destination("uhd"), OLD)
        seen = []
        real_check = engine_module.check_files

        def record(entries, **kwargs):
            seen.append(len(list(entries)))
            return real_check(entries, **kwargs)

        with patch.object(engine_module, "check_files", side_effect=record):
            self.assertTrue(self.owner.verify_new_version())
        self.assertEqual(seen, [2])
        self.assertEqual((self.root / destination("common")).read_bytes(), NEW)
        self.assertEqual((self.root / destination("uhd")).read_bytes(), NEW)

    def test_verify_failure_preserves_prior_pack_registration(self):
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.put(destination("common"), OLD)
        self.put(destination("uhd"), OLD)
        state = self.owner._read_resource_state()
        state["incomplete"] = ["common", "uhd"]
        self.owner._write_local_json(".ww_manager/state.json", state)
        del self.server.payloads[f"/files/{destination('uhd')}"]
        self.assertFalse(self.owner.verify_new_version())
        self.assertEqual(self.owner._read_resource_state()["incomplete"], ["uhd"])
        self.assertEqual((self.root / destination("common")).read_bytes(), NEW)

    def test_pending_verify_cannot_promote_version(self):
        self.assertTrue(self.updater.download())
        with self.assertRaisesRegex(ConfigError, "尚未应用"):
            self.owner.verify_new_version()
        self.assertEqual(self.owner.resource_pack_version("uhd"), SOURCE)

    def test_downgrade_rejected(self):
        self.bundle["resourcePacks"]["uhd"]["version"] = "3.6.0"
        with self.assertRaisesRegex(ConfigError, "拒绝降级"):
            self.updater.download()

    def test_group_uses_original_engine_with_separate_versions(self):
        diff_dest = "update.krpdiff"
        self.server.payloads[f"/files/{diff_dest}"] = b"test-diff-transport"
        self.set_index(
            "uhd",
            {
                "resource": [file_item(diff_dest, b"test-diff-transport")],
                "groupInfos": [
                    {
                        "dest": diff_dest,
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        self.assertTrue(self.updater.download())
        calls = []

        def simulate_patch(engine, krpdiff, output, sources, **kwargs):
            # 只替代外部 hpatchz 调用；源校验、输出校验和迁移均执行原引擎。
            calls.append((engine.pack_name, krpdiff.read_bytes(), sources))
            target = output / destination("uhd")
            target.parent.mkdir(parents=True)
            target.write_bytes(NEW)
            return True

        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=simulate_patch),
        ):
            self.assertTrue(self.updater.apply())
        self.assertEqual(calls[0][0:2], ("uhd", b"test-diff-transport"))
        self.assertEqual((self.root / destination("uhd")).read_bytes(), NEW)
        self.assertEqual((self.root / destination("hd")).read_bytes(), OLD)

    def pipeline_enabled(self):
        original = settings.get

        def get(key):
            return True if key == "incremental.pipeline_apply" else original(key)

        return patch("ww_manager.incremental.scheduler.settings.get", side_effect=get)

    def set_single_diff_index(self, diff_dest: str, transport: bytes) -> None:
        self.server.payloads[f"/files/{diff_dest}"] = transport
        self.set_index(
            "uhd",
            {
                "resource": [file_item(diff_dest, transport)],
                "groupInfos": [
                    {
                        "dest": diff_dest,
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"), NEW)],
                    }
                ],
            },
        )

    def simulate_patch(self, calls):
        def apply_patch(engine, krpdiff, output, sources, **kwargs):
            calls.append((engine.pack_name, krpdiff.read_bytes()))
            target = output / destination("uhd")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(NEW)
            return True

        return apply_patch

    def test_pipeline_prepares_staging_during_download_without_touching_game(self):
        diff_dest = "update.krpdiff"
        transport = b"test-diff-transport"
        self.set_single_diff_index(diff_dest, transport)
        calls = []

        with (
            self.pipeline_enabled(),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=self.simulate_patch(calls)),
        ):
            self.assertTrue(self.updater.download())

        self.assertEqual(calls, [("uhd", transport)])
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD, "预下载不能修改游戏目录")
        plan = self.read_json(PLAN)
        self.assertTrue(plan["ready"])
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        staged = engine._get_staged_patch_path(engine.download_dir, destination("uhd"))
        self.assertEqual(staged.read_bytes(), NEW)
        krpdiff = engine.download_dir / diff_dest
        self.assertEqual(krpdiff.read_bytes(), transport, "apply 前保留 krpdiff")

        calls.clear()
        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=self.simulate_patch(calls)),
        ):
            self.assertTrue(self.updater.apply())
        self.assertEqual(calls, [], "apply 应复用已校验的 staging 输出")
        self.assertEqual((self.root / destination("uhd")).read_bytes(), NEW)
        self.assertFalse(krpdiff.exists(), "apply 完成后清理 krpdiff")

    def test_pipeline_second_download_reuses_cache_and_skips_ready_groups(self):
        diff_dest = "update.krpdiff"
        transport = b"test-diff-transport"
        self.set_single_diff_index(diff_dest, transport)
        calls = []

        def run_download():
            with (
                self.pipeline_enabled(),
                patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
                patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
                patch.object(
                    PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=self.simulate_patch(calls)
                ),
            ):
                return self.updater.download()

        with self.assertLogs("WW_Manager", level="INFO") as first_logs:
            self.assertTrue(run_download())
        text = "\n".join(first_logs.output)
        self.assertEqual(calls, [("uhd", transport)])
        self.assertIn("下载 common ", text)
        self.assertIn("uhd 3.7.1 → 3.8.0", text)
        self.assertNotIn("正在获取增量更新信息", text)
        self.assertIn("已启用预合并补丁：uhd 1 组", text)

        calls.clear()
        with patch("ww_manager.game.hashes.safe_file_md5", side_effect=AssertionError("不应重算 MD5")):
            with self.assertLogs("WW_Manager", level="INFO") as second_logs:
                self.assertTrue(run_download())
        self.assertEqual(calls, [], "已就绪的 staging 组不应再次合并")
        second = "\n".join(second_logs.output)
        self.assertIn("无需下载，所有增量更新资源已在本地就绪", second)
        self.assertNotIn("下载 common ", second)
        self.assertNotIn("下载 uhd ", second)
        self.assertNotIn("校验已暂存的输出", second)

        plan = self.read_json(PLAN)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        engine._get_staged_patch_path(engine.download_dir, destination("uhd")).unlink()
        self.assertTrue(run_download())
        self.assertEqual(calls, [("uhd", transport)], "staging 输出缺失时必须重新合并")

    def test_pipeline_staging_failure_warns_but_keeps_download_ready(self):
        diff_dest = "update.krpdiff"
        transport = b"test-diff-transport"
        self.set_single_diff_index(diff_dest, transport)
        del self.server.payloads[f"/files/{destination('uhd')}"]
        with (
            self.pipeline_enabled(),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, return_value=False),
        ):
            with self.assertNoLogs("WW_Manager", level="ERROR"), self.assertLogs("WW_Manager", level="WARNING") as logs:
                self.assertTrue(self.updater.download())
        self.assertIn("预合并补丁失败", "\n".join(logs.output))
        self.assertTrue(self.read_json(PLAN)["ready"])
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)

    def test_pipeline_skips_staging_when_space_check_fails(self):
        diff_dest = "update.krpdiff"
        transport = b"test-diff-transport"
        self.set_single_diff_index(diff_dest, transport)
        original = self.owner._check_download_space

        def check(tasks, force_space=False):
            if any("krpdiff_temp" in str(task.get("path", "")) for task in tasks):
                raise DiskSpaceError("staging space shortage")
            return original(tasks, force_space)

        with (
            self.pipeline_enabled(),
            patch.object(self.owner, "_check_download_space", side_effect=check),
            patch(
                "ww_manager.incremental.engine.check_hpatchz_requirements",
                side_effect=AssertionError("空间不足不应初始化补丁器"),
            ),
        ):
            with self.assertLogs("WW_Manager", level="WARNING") as logs:
                self.assertTrue(self.updater.download())
        self.assertIn("空间不足", "\n".join(logs.output))
        plan = self.read_json(PLAN)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        self.assertFalse(engine._get_staged_patch_path(engine.download_dir, destination("uhd")).exists())
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)

    def test_pipeline_disabled_shows_experimental_hint(self):
        diff_dest = "update.krpdiff"
        transport = b"test-diff-transport"
        self.set_single_diff_index(diff_dest, transport)
        with self.assertLogs("WW_Manager", level="INFO") as logs:
            self.assertTrue(self.updater.download())
        self.assertIn("[实验性]", "\n".join(logs.output))
        with self.assertLogs("WW_Manager", level="INFO") as logs:
            self.assertTrue(self.updater.download())
        self.assertIn("[实验性]", "\n".join(logs.output))

    def test_pipeline_stages_cached_diff_when_download_has_no_pending_jobs(self):
        diff_dest = "update.krpdiff"
        transport = b"test-diff-transport"
        self.set_single_diff_index(diff_dest, transport)
        self.assertTrue(self.updater.download())
        plan = self.read_json(PLAN)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        staged = engine._get_staged_patch_path(engine.download_dir, destination("uhd"))
        self.assertFalse(staged.exists())

        calls = []

        with (
            self.pipeline_enabled(),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=self.simulate_patch(calls)),
        ):
            self.assertTrue(self.updater.download())
        self.assertEqual(calls, [("uhd", transport)])
        self.assertEqual(staged.read_bytes(), NEW)
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)

    def prepare_bilibili(self):
        self.owner.server_type = "bilibili"
        state = self.owner._read_resource_state()
        state["common_server"] = "bilibili"
        self.owner._write_local_json(".ww_manager/state.json", state)

    def test_bilibili_common_uses_own_patch_index(self):
        """B 服 common 有自己的补丁索引，不再借用官服目标清单做交叉校验。"""
        self.prepare_bilibili()
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.assertEqual((self.root / destination("common")).read_bytes(), NEW)
        self.assertEqual((self.root / destination("hd")).read_bytes(), OLD)

    def test_bilibili_predownload_includes_common(self):
        """B 服预下载与官服/国际服同构：common 有补丁就直接进计划，不降级跳过。"""
        self.prepare_predownload()
        self.prepare_bilibili()
        self.assertTrue(self.updater.download())
        plan = self.read_json(PLAN)
        self.assertTrue(plan["predownload"])
        self.assertEqual(plan["packs"]["common"]["from_version"], SOURCE)
        self.assertEqual(plan["packs"]["common"]["to_version"], TARGET)
        self.assertTrue(any("/ppatch/common.json" in u for u in self.server.requested))

    def test_group_output_cannot_be_deleted_by_same_patch(self):
        dest = destination("uhd")
        self.set_index(
            "uhd",
            {
                "resource": [file_item("patch.krpdiff")],
                "groupInfos": [
                    {"dest": "patch.krpdiff", "srcFiles": [file_item(dest, OLD)], "dstFiles": [file_item(dest)]}
                ],
                "deleteFiles": [dest],
            },
        )
        with self.assertRaisesRegex(ConfigError, "同时写入并删除"):
            self.updater.download()

    def test_old_history_cannot_repair_a_different_version(self):
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.owner._record_resource_pack("uhd", SOURCE)
        with self.assertRaisesRegex(ConfigError, "拒绝使用旧记录"):
            self.updater.verify()

    def test_incremental_space_checks_both_packs_before_first_payload(self):
        with patch.object(self.owner, "available_disk_space", return_value=len(NEW)):
            with self.assertRaisesRegex(DiskSpaceError, "空间不足"):
                self.owner.download_incremental()
        self.assertFalse((self.root / PLAN).exists())
        self.assertFalse(any(url.startswith("/files/") for url in self.server.requested))
        for pack in ("common", "uhd"):
            self.assertEqual((self.root / destination(pack)).read_bytes(), OLD)
            self.assertEqual(self.owner.resource_pack_version(pack), SOURCE)

    def test_incremental_exact_space_is_allowed(self):
        with patch.object(self.owner, "available_disk_space", return_value=2 * len(NEW)):
            self.assertTrue(self.owner.download_incremental())
        self.assertTrue(self.read_json(PLAN)["ready"])

    def test_incremental_force_allows_download_but_keeps_game_unchanged(self):
        with patch.object(self.owner, "available_disk_space", return_value=0):
            self.assertTrue(self.owner.download_incremental(force_space=True))
        self.assertTrue(self.read_json(PLAN)["ready"])
        self.assertEqual((self.root / destination("common")).read_bytes(), OLD)
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)

    def test_incremental_force_still_rejects_bad_md5(self):
        self.server.payloads[f"/files/{destination('common')}"] = b"x" * len(NEW)
        with patch.object(self.owner, "available_disk_space", return_value=0), self.assertRaises(WWError):
            self.owner.download_incremental(force_space=True)
        self.assertFalse(self.read_json(PLAN)["ready"])
        self.assertEqual(self.owner.resource_pack_version("common"), SOURCE)

    def test_ready_incremental_cache_requires_no_space(self):
        self.assertTrue(self.updater.download())
        self.server.requested.clear()
        with patch.object(self.owner, "available_disk_space", return_value=0):
            self.assertTrue(self.updater.download())
        self.assertEqual(self.server.requested, [])

    def test_new_version_repair_refuses_before_download_and_force_can_repair(self):
        self.assertTrue(self.updater.download())
        self.assertTrue(self.updater.apply())
        self.put(destination("common"), OLD)
        self.server.requested.clear()
        with patch.object(self.owner, "available_disk_space", return_value=0):
            with self.assertRaises(DiskSpaceError):
                self.owner.verify_new_version()
            self.assertEqual(self.server.requested, [])
            self.assertEqual((self.root / destination("common")).read_bytes(), OLD)
            self.assertTrue(self.owner.verify_new_version(force_space=True))
        self.assertEqual((self.root / destination("common")).read_bytes(), NEW)

    def test_cdn_node_without_url_raises_config_error(self):
        """节点字段坏掉时报 ConfigError，而不是把 KeyError 冒到 CLI 变成 traceback。"""
        self.bundle["cdnList"] = [{"K1": 1, "K2": 1, "P": 3}]
        with self.assertRaises(ConfigError):
            self.updater._create_plan(None)

    def test_fallback_refuses_before_deleting_staged_cache(self):
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        item = file_item(destination("uhd"))
        staged = self.put(".ww_manager/cache/partial.pak", b"partial")
        self.server.requested.clear()
        with patch.object(self.owner, "available_disk_space", return_value=0):
            with self.assertRaises(DiskSpaceError):
                engine._download_full_file_to_stage(item, staged)
        self.assertEqual(staged.read_bytes(), b"partial")
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)
        self.assertEqual(self.server.requested, [])

    def test_fallback_force_reaches_download_and_verification(self):
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan, force_space=True)
        staged = self.root / ".ww_manager/cache/uhd-fallback.pak"
        with patch.object(self.owner, "available_disk_space", return_value=0):
            self.assertTrue(engine._download_full_file_to_stage(file_item(destination("uhd")), staged))
        self.assertEqual(staged.read_bytes(), NEW)
        # 回退下载只写缓存，游戏目录要等迁移阶段才动。
        self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)

    def test_global_incremental_checks_space_and_supports_force(self):
        self.owner.server_type = "global"
        self.choose("hd")
        with patch.object(self.owner, "available_disk_space", return_value=0):
            with self.assertRaises(DiskSpaceError):
                self.owner.download_incremental()
            self.assertFalse((self.root / PLAN).exists())
            self.assertFalse(any(url.startswith("/files/") for url in self.server.requested))
            self.assertTrue(self.owner.download_incremental(force_space=True))
        self.assertEqual((self.root / ".ww_manager/download/packs/hd/resources" / destination("hd")).read_bytes(), NEW)

    def test_cached_files_are_hashed_once_per_run(self):
        """缓存齐全时，同一份文件在一次命令里只该算一次 MD5。

        预检、plan_download 的 krpdiff 判断、完整文件的 game/staged 双路径校验
        原本各算一遍；现在全部复用预检那一遍。
        """
        self.assertTrue(self.updater.download())
        seen = {}
        real_check = engine_module.check_files

        def counting_check(entries, **kwargs):
            for _key, path, _size, _md5 in entries:
                seen[path] = seen.get(path, 0) + 1
            return real_check(entries, **kwargs)

        with (
            # 两个模块各自 from ... import check_files，只 patch 一个会漏掉另一半调用点。
            patch.object(engine_module, "check_files", side_effect=counting_check),
            patch.object(updates_module, "check_files", side_effect=counting_check),
            patch.object(engine_module, "_calculate_file_md5", side_effect=AssertionError("不该重复算 MD5")),
        ):
            self.assertTrue(self.updater.download())
        repeated = {path: count for path, count in seen.items() if count > 1}
        self.assertEqual(repeated, {}, f"这些文件被重复校验: {repeated}")

    def test_patch_transport_size_not_output_size_is_checked(self):
        diff = b"patch"
        self.set_index(
            "uhd",
            {
                "resource": [file_item("uhd.krpdiff", diff)],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        tasks = engine.pending_download_tasks()
        self.assertEqual(sum(task["size"] for task in tasks), len(diff))
        self.put(".ww_manager/download/packs/uhd/uhd.krpdiff", diff)
        self.assertEqual(engine.pending_download_tasks(), [])

    def test_corrupt_transport_is_redownloaded(self):
        # 增量传输包校验不一致时整包重下，不再按分块修复。
        diff = bytes(range(256)) * 8
        half = len(diff) // 2
        digest = lambda data: hashlib.md5(data, usedforsecurity=False).hexdigest()  # noqa: E731
        chunks = [
            {"start": 0, "end": half - 1, "md5": digest(diff[:half])},
            {"start": half, "end": len(diff) - 1, "md5": digest(diff[half:])},
        ]
        self.server.payloads["/files/uhd.krpdiff"] = diff
        self.set_index(
            "uhd",
            {
                "resource": [{"dest": "uhd.krpdiff", "size": len(diff), "md5": digest(diff), "chunkInfos": chunks}],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        staged = self.put(".ww_manager/download/packs/uhd/uhd.krpdiff", diff[:half] + b"\0" * (len(diff) - half))
        self.server.requested.clear()
        with patch("ww_manager.base.chunk_repair.repair_file") as repair:
            self.assertTrue(self.updater.download())
        repair.assert_not_called()
        self.assertIn("/files/uhd.krpdiff", self.server.requested)
        self.assertEqual(staged.read_bytes(), diff)

    def test_check_cached_packs_rejects_bad_transport(self):
        # 应用前的缓存复核发现校验不一致时直接拒绝，由用户重跑下载整包重取。
        diff = bytes(range(256)) * 4
        digest = lambda data: hashlib.md5(data, usedforsecurity=False).hexdigest()  # noqa: E731
        half = len(diff) // 2
        chunks = [
            {"start": 0, "end": half - 1, "md5": digest(diff[:half])},
            {"start": half, "end": len(diff) - 1, "md5": digest(diff[half:])},
        ]
        self.server.payloads["/files/uhd.krpdiff"] = diff
        self.set_index(
            "uhd",
            {
                "resource": [{"dest": "uhd.krpdiff", "size": len(diff), "md5": digest(diff), "chunkInfos": chunks}],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        self.put(".ww_manager/download/packs/uhd/uhd.krpdiff", b"\0" * len(diff))
        with patch("ww_manager.base.chunk_repair.repair_file") as repair:
            with self.assertRaises(ConfigError):
                updates_module._check_cached_packs([engine])
        repair.assert_not_called()

    def test_apply_fallback_checks_space_and_force_can_resume(self):
        diff = b"patch-transport"
        self.server.payloads["/files/uhd.krpdiff"] = diff
        self.set_index(
            "uhd",
            {
                "resource": [file_item("uhd.krpdiff", diff)],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        self.assertTrue(self.owner.download_incremental())
        # 模拟 hpatchz 失败，触发完整资源回退，不执行真实外部程序。
        self.server.requested.clear()
        with (
            patch.object(self.owner, "available_disk_space", return_value=0),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", return_value=False),
        ):
            with self.assertRaises(WWError):
                self.owner.apply_incremental()
            self.assertEqual((self.root / destination("uhd")).read_bytes(), OLD)
            self.assertNotIn(f"/files/{destination('uhd')}", self.server.requested)
            self.assertTrue((self.root / PLAN).exists())
            self.assertTrue(self.owner.apply_incremental(force_space=True))
        self.assertEqual((self.root / destination("uhd")).read_bytes(), NEW)
        self.assertEqual(self.owner.resource_pack_version("uhd"), TARGET)

    def test_apply_source_mismatch_falls_back_to_full_download(self):
        diff = b"patch-transport"
        self.server.payloads["/files/uhd.krpdiff"] = diff
        self.set_index(
            "uhd",
            {
                "resource": [file_item("uhd.krpdiff", diff)],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        self.assertTrue(self.owner.download_incremental())
        # 本地文件是另一渠道的原装版本：md5 既不是源也不是目标，应整组回退全量下载。
        self.put(destination("uhd"), b"x" * len(OLD))
        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(
                PackIncrementalManager, "_run_hpatchz", side_effect=AssertionError("源不匹配不应调用 hpatchz")
            ),
        ):
            self.assertTrue(self.owner.apply_incremental())
        self.assertEqual((self.root / destination("uhd")).read_bytes(), NEW)
        self.assertEqual(self.owner.resource_pack_version("uhd"), TARGET)

    def test_apply_jobs_ordered_by_output_size_across_packs(self):
        # 跨包合并调度：所有分包的组放进同一个队列，按输出总量降序，而不是先 common 后画质包。
        self.set_multi_group_index("common", [300, 50])
        self.set_multi_group_index("uhd", [900, 20])
        self.assertTrue(self.updater.download())
        order = []

        def fake_jobs(engine, jobs, *args, **kwargs):
            order.extend((job[0].pack_name, job[0]._get_group_size(job[1])) for job in jobs)
            return {}

        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "run_apply_jobs", autospec=True, side_effect=fake_jobs),
            patch.object(PackIncrementalManager, "migrate_outputs", autospec=True, return_value=True),
        ):
            self.assertTrue(self.updater.apply())
        sizes = [size for _pack, size in order]
        self.assertEqual(len(sizes), 4)
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual({pack for pack, _size in order}, {"common", "uhd"})

    def test_apply_commits_finished_pack_when_other_pack_fails(self):
        # 单包全部成功就提交版本：画质包失败不应把已完成的 common 退回重跑。
        sizes = {"common": [100, 60], "uhd": [100, 60]}
        for pack, pack_sizes in sizes.items():
            self.set_multi_group_index(pack, pack_sizes)
        self.assertTrue(self.updater.download())

        fail_uhd = {"pending": True}

        def patch_pack(engine, krpdiff_path, output_dir, src_files, **kwargs):
            pack = engine.pack_name
            if pack == "uhd" and fail_uhd["pending"]:
                fail_uhd["pending"] = False
                return False
            idx = int(Path(krpdiff_path).stem.rsplit(pack, 1)[1])
            for item in (engine.index_file or {}).get("groupInfos") or []:
                if item["dest"] != Path(krpdiff_path).name:
                    continue
                for dst in item["dstFiles"]:
                    target = Path(output_dir) / dst["dest"]
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(bytes([65 + idx % 26]) * sizes[pack][idx])
            return True

        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", autospec=True, side_effect=patch_pack),
        ):
            with self.assertRaisesRegex(WWError, "uhd 应用未完成"):
                self.updater.apply()
            # common 已完整应用并登记，画质包保持源版本且标记未完成。
            self.assertEqual(self.owner.resource_pack_version("common"), TARGET)
            self.assertEqual(self.owner.resource_pack_version("uhd"), SOURCE)
            self.assertIn("uhd", self.owner._read_resource_state()["incomplete"])
            self.assertTrue((self.root / PLAN).exists())
            self.assertTrue(self.updater.apply())
        self.assertEqual(self.owner.resource_pack_version("uhd"), TARGET)
        self.assertNotIn("uhd", self.owner._read_resource_state()["incomplete"])
        self.assertFalse((self.root / PLAN).exists())

    def test_apply_reuses_staged_output_after_interruption(self):
        diff = b"patch-transport"
        self.server.payloads["/files/uhd.krpdiff"] = diff
        self.set_index(
            "uhd",
            {
                "resource": [file_item("uhd.krpdiff", diff)],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        self.assertTrue(self.owner.download_incremental())
        # 上次 apply 中断时输出已在 staging，重跑应直接复用而不重跑 hpatchz。
        staged = self.root / ".ww_manager/download" / "packs" / "uhd" / "krpdiff_temp" / destination("uhd")
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(NEW)
        with (
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=self.root / "fixture-hpatchz"),
            patch.object(PackIncrementalManager, "_run_hpatchz", side_effect=AssertionError("应复用暂存输出")),
        ):
            self.assertTrue(self.owner.apply_incremental())
        self.assertEqual((self.root / destination("uhd")).read_bytes(), NEW)

    def test_full_resource_base_uses_full_baseurl_not_patch(self):
        entry = {
            "from_version": SOURCE,
            "config": {
                "version": TARGET,
                "baseUrl": "p/3.8.0/zip/",
                "patchConfig": [{"version": SOURCE, "baseUrl": "p/3.8.0/sd/3.7.1/resources"}],
            },
            "index": {"resource": [{"dest": "g.krpdiff", "fromFolder": "p/3.8.0/sd/3.7.1/resources"}]},
        }
        engine = PackIncrementalManager(self.owner, "sd", entry, {"cdn": self.url, "packs": {}})
        self.assertEqual(engine._full_resource_base(), "p/3.8.0/zip")
        url = engine._build_resource_url(
            {"dest": "Client/Content/SD/a.pak"}, fallback_base=engine._full_resource_base()
        )
        self.assertTrue(url.endswith("/p/3.8.0/zip/Client/Content/SD/a.pak"), url)

    def test_hpatchz_retries_when_wine_server_not_ready(self):
        self.set_index(
            "uhd",
            {
                "resource": [file_item("uhd.krpdiff", b"patch")],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        engine.run.hpatchz_path = self.root / "hpatchz.exe"
        engine.run.hpatchz_path.write_bytes(b"")
        not_ready = subprocess.CompletedProcess(
            [], 1, "", "wine: a wine server seems to be running, but I cannot connect to it."
        )
        ok = subprocess.CompletedProcess([], 0, "", "")
        with (
            patch("ww_manager.incremental.engine.subprocess.run", side_effect=[not_ready, not_ready, ok]) as run,
            patch("ww_manager.incremental.engine.time.sleep"),
            patch.object(engine, "_run_hpatchz", autospec=True, wraps=engine._run_hpatchz) as wrapped,
        ):
            del wrapped  # 只为确保调用真实实现
            self.assertTrue(
                engine._run_hpatchz(
                    self.root / "x.krpdiff",
                    self.root / "out",
                    [],
                    temp_olddir=self.root / "old",
                )
            )
        self.assertEqual(run.call_count, 3)

    def test_hpatchz_timeout_scales_with_patch_size(self):
        self.set_index(
            "uhd",
            {
                "resource": [file_item("uhd.krpdiff", b"patch")],
                "groupInfos": [
                    {
                        "dest": "uhd.krpdiff",
                        "srcFiles": [file_item(destination("uhd"), OLD)],
                        "dstFiles": [file_item(destination("uhd"))],
                    }
                ],
            },
        )
        plan = self.updater._create_plan(None)
        engine = PackIncrementalManager(self.owner, "uhd", plan["packs"]["uhd"], plan)
        small = self.root / "small.krpdiff"
        small.write_bytes(b"x" * (8 << 20))
        self.assertEqual(engine._hpatchz_timeout(small), 600)
        big = self.root / "big.krpdiff"
        big.write_bytes(b"x" * (1200 << 20))
        self.assertGreater(engine._hpatchz_timeout(big), 3600)
        with patch.dict(os.environ, {"WW_HPATCHZ_TIMEOUT": "9000"}):
            self.assertEqual(engine._hpatchz_timeout(big), 9000)

    def test_incremental_cli_force_download_and_apply_dispatch(self):
        for name in ("_auto_install_completion", "setup_logging", "check_pypi_version_silent", "update_app_config"):
            mocked = patch(f"ww_manager.cli.{name}")
            mocked.start()
            self.addCleanup(mocked.stop)
        with (
            patch("ww_manager.cli.load_app_config", return_value={"latest_available_version": "999.0"}),
            patch("ww_manager.cli.get_game_path", return_value=self.root),
            patch("ww_manager.cli.WGameManager", return_value=self.owner),
            patch.object(self.owner, "download_incremental", return_value=True) as download,
            patch.object(self.owner, "apply_incremental", return_value=True) as apply,
        ):
            for command in ("incremental", "predownload"):
                result = CliRunner().invoke(app, [command, "--force"])
                self.assertEqual(result.exit_code, 0, result.output)
                download.assert_called_with(config_url=None, force_space=True)
                result = CliRunner().invoke(app, [command, "--apply", "--force"], input="y\n")
                self.assertEqual(result.exit_code, 0, result.output)
                apply.assert_called_with(force_space=True)

    def test_incremental_cli_routes_config_and_does_not_request_resource_after_apply(self):
        for name in ("_auto_install_completion", "setup_logging", "check_pypi_version_silent", "update_app_config"):
            mocked = patch(f"ww_manager.cli.{name}")
            mocked.start()
            self.addCleanup(mocked.stop)
        with (
            patch("ww_manager.cli.load_app_config", return_value={"latest_available_version": "999.0"}),
            patch("ww_manager.cli.get_game_path", return_value=self.root),
            patch("ww_manager.cli.WGameManager", return_value=self.owner),
        ):
            result = CliRunner().invoke(app, ["incremental", "--config-url", "fixture"])
            self.assertEqual(result.exit_code, 0, result.output)
            result = CliRunner().invoke(app, ["incremental", "--apply"], input="y\n")
            self.assertEqual(result.exit_code, 0, result.output)
            self.assertNotIn("需独立校验", result.output)
            self.assertEqual(self.owner.resource_pack_version("uhd"), TARGET)


if __name__ == "__main__":
    unittest.main()
