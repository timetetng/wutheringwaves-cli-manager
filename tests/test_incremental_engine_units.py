"""增量引擎的单元级行为：版本判定、URL/路径拼装、应用器选择与文件替换。

不覆盖真实的补丁流水线（那要 krpatch/hpatchz 与几十 MB 补丁），只把
「能脱离外部资源判断的部分」钉住：读错版本、拼错目录、选错补丁器都很难在
真机上一眼看出来，这些正是需要回归的地方。
"""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Optional
from unittest.mock import patch

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.incremental.engine import (
    IncrementalManager,
    _backup_path,
    _calculate_file_md5,
    _safe_replace_file,
)

CDN = "https://cdn.example/game"


class FakeDigestCache:
    """测试用摘要缓存：保存给定摘要并记录 drop_where 谓词。"""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.dropped: list[Callable[[str], bool]] = []

    def get(self, file_path: Path, *, on_bytes: Optional[Callable[[int], None]] = None) -> Optional[str]:
        return self.values.get(str(file_path))

    def set(self, file_path: Path, md5: str) -> None:
        self.values[str(file_path)] = md5

    def clear(self, file_path: Path) -> None:
        self.values.pop(str(file_path), None)

    def drop_where(self, predicate: Callable[[str], bool]) -> int:
        self.dropped.append(predicate)
        return 0


def make_manager(root: Path, api_data=None, pack_name=None) -> IncrementalManager:
    return IncrementalManager(
        root,
        "cn",
        api_data if api_data is not None else {"default": {"config": {}}},
        CDN,
        pack_name,
    )


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root)

    def write_launcher(self, payload) -> None:
        (self.root / "launcherDownloadConfig.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_current_version_from_launcher_config(self):
        self.write_launcher({"version": "3.0.1"})
        self.assertEqual(self.manager.get_current_version(), "3.0.1")

    def test_current_version_missing_or_broken(self):
        self.assertIsNone(self.manager.get_current_version())
        self.write_launcher(None)
        self.assertIsNone(self.manager.get_current_version())

    def test_target_version_prefers_predownload(self):
        manager = make_manager(
            self.root,
            {"default": {"config": {"version": "3.0.1"}}, "predownload": {"config": {"version": "3.1.0"}}},
        )
        self.assertEqual(manager.get_target_version(), "3.1.0")

    def test_explicit_null_predownload_falls_back_to_default(self):
        manager = make_manager(self.root, {"default": {"config": {"version": "3.0.1"}}, "predownload": None})
        self.assertEqual(manager.predownload_config, {})
        self.assertEqual(manager.get_target_version(), "3.0.1")

    def test_cached_target_version_from_version_info(self):
        (self.manager.download_dir).mkdir(parents=True, exist_ok=True)
        (self.manager.download_dir / "version_info.json").write_text('{"to_version": "3.2.0"}', encoding="utf-8")
        self.assertEqual(self.manager._get_cached_target_version(self.manager.download_dir), "3.2.0")

    def test_corrupt_version_info_falls_back(self):
        self.manager.download_dir.mkdir(parents=True, exist_ok=True)
        (self.manager.download_dir / "version_info.json").write_text("{oops", encoding="utf-8")
        self.assertIsNone(self.manager._get_cached_target_version(self.manager.download_dir))


class PatchMatchingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def config(self, versions, predownload_versions=()):
        patch_config = [{"version": v, "indexFile": f"patch/{v}/indexFile.json", "baseUrl": f"b/{v}"} for v in versions]
        return {
            "default": {"config": {"patchConfig": patch_config, "baseUrl": "full/base"}},
            "predownload": {
                "config": {"patchConfig": [{"version": v, "indexFile": f"pre/{v}.json"} for v in predownload_versions]}
            },
        }

    def test_matching_version_is_selected(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"version": "3.0.0"}', encoding="utf-8")
        manager = make_manager(self.root, self.config(["2.9.0", "3.0.0"]))
        patch_info = manager._find_matching_patch() or {}
        self.assertEqual(patch_info.get("version"), "3.0.0")
        self.assertEqual(manager.get_index_url(), f"{CDN}/patch/3.0.0/indexFile.json")

    def test_predownload_entry_wins_over_default(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"version": "3.0.0"}', encoding="utf-8")
        manager = make_manager(self.root, self.config(["3.0.0"], predownload_versions=["3.0.0"]))
        self.assertEqual((manager._find_matching_patch() or {}).get("indexFile"), "pre/3.0.0.json")

    def test_unknown_version_yields_no_patch(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"version": "1.0.0"}', encoding="utf-8")
        manager = make_manager(self.root, self.config(["3.0.0"]))
        self.assertIsNone(manager._find_matching_patch())
        self.assertIsNone(manager.get_index_url())

    def test_no_launcher_version_yields_no_patch(self):
        manager = make_manager(self.root, self.config(["3.0.0"]))
        self.assertIsNone(manager._find_matching_patch())

    def test_empty_patch_config_yields_no_patch(self):
        manager = make_manager(self.root, {"default": {"config": {}}})
        self.assertIsNone(manager._find_matching_patch())

    def test_missing_index_file_field_yields_no_url(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"version": "3.0.0"}', encoding="utf-8")
        manager = make_manager(self.root, {"default": {"config": {"patchConfig": [{"version": "3.0.0"}]}}})
        self.assertIsNone(manager._build_index_url({"version": "3.0.0"}))

    def test_krpdiff_url_prefers_patch_base_url(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"version": "3.0.0"}', encoding="utf-8")
        manager = make_manager(self.root, self.config(["3.0.0"]))
        self.assertEqual(manager._build_krpdiff_url("patch.pak"), f"{CDN}/b/3.0.0/patch.pak")


class UrlAndPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root, {"default": {"config": {"baseUrl": "full/3.0.1"}}})

    def test_item_from_folder_wins(self):
        self.assertEqual(
            self.manager._get_resource_base_for_item({"fromFolder": "res/from/"}, "fallback"),
            "res/from",
        )

    def test_fallback_base_is_used_when_item_has_none(self):
        self.assertEqual(self.manager._get_resource_base_for_item({}, "res/fallback"), "res/fallback")

    def test_resource_url_is_joined(self):
        url = self.manager._build_resource_url({"fromFolder": "res", "dest": "Client/a.pak"})
        self.assertEqual(url, f"{CDN}/res/Client/a.pak")

    def test_resource_url_needs_some_base(self):
        manager = make_manager(self.root, {"default": {"config": {}}})
        with patch.object(IncrementalManager, "_find_resource_base", return_value=None):
            self.assertIsNone(manager._build_resource_url({"dest": "Client/a.pak"}))

    def test_full_resource_base_comes_from_default_config(self):
        self.assertEqual(self.manager._full_resource_base(), "full/3.0.1")

    def test_full_resource_base_falls_back_to_index_from_folder(self):
        manager = make_manager(self.root, {"default": {"config": {}}})
        index = manager.download_dir / "indexFile.json"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text(json.dumps({"resource": [{"fromFolder": "zip/"}]}), encoding="utf-8")
        self.assertEqual(manager._full_resource_base(), "zip")

    def test_staged_paths_are_under_expected_subdirectories(self):
        download_dir = self.root / "download"
        self.assertEqual(
            self.manager._get_staged_complete_path(download_dir, "Client/a.pak"),
            download_dir / "resources" / "Client" / "a.pak",
        )
        self.assertEqual(
            self.manager._get_staged_patch_path(download_dir, "Client/a.pak"),
            download_dir / "krpdiff_temp" / "Client" / "a.pak",
        )
        self.assertIn("repair_download_temp", str(self.manager._get_repair_download_path("Client/a.pak")))

    def test_pack_directories_are_namespaced(self):
        manager = make_manager(self.root, pack_name="hd")
        self.assertIn("packs/hd", str(manager.cache_dir))
        self.assertIn("packs/hd", str(manager.download_dir))

    def test_illegal_pack_name_is_rejected(self):
        with self.assertRaises(IncrementalError):
            make_manager(self.root, pack_name="archive")

    def test_krpatch_key_normalises_separators(self):
        self.assertEqual(self.manager._krpatch_key("Client\\Content\\a.pak"), "Client/Content/a.pak")

    def test_group_infos_empty_without_index(self):
        self.assertEqual(self.manager.get_group_infos(), [])


class TimeoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root)

    def test_krpatch_timeout_uses_output_size(self):
        small = self.manager._krpatch_timeout([{"size": 1024}])
        large = self.manager._krpatch_timeout([{"size": 40 << 30}])
        self.assertGreaterEqual(small, self.manager.KRPATCH_MIN_TIMEOUT)
        self.assertGreater(large, small)

    def test_krpatch_timeout_env_override(self):
        with patch.dict(os.environ, {"WW_KRPATCH_TIMEOUT": "90"}):
            self.assertEqual(self.manager._krpatch_timeout([{"size": 1}]), 90.0)
        with patch.dict(os.environ, {"WW_KRPATCH_TIMEOUT": "abc"}), self.assertLogs("WW_Manager", level="WARNING"):
            self.assertGreaterEqual(self.manager._krpatch_timeout([{"size": 1}]), self.manager.KRPATCH_MIN_TIMEOUT)

    def test_hpatchz_timeout_scales_with_patch_size(self):
        patch_file = self.root / "p.pak"
        patch_file.write_bytes(b"x" * 1024)
        small = self.manager._hpatchz_timeout(patch_file)
        self.assertGreaterEqual(small, self.manager.HPATCHZ_MIN_TIMEOUT)
        self.assertLessEqual(small, self.manager.HPATCHZ_MAX_TIMEOUT)

    def test_hpatchz_timeout_missing_file_uses_minimum(self):
        absent = self.root / "absent.pak"
        self.assertGreaterEqual(self.manager._hpatchz_timeout(absent), self.manager.HPATCHZ_MIN_TIMEOUT)

    def test_hpatchz_timeout_env_override(self):
        with patch.dict(os.environ, {"WW_HPATCHZ_TIMEOUT": "10"}):
            self.assertEqual(self.manager._hpatchz_timeout(self.root / "absent.pak"), 60.0)


class ApplierSelectionTests(unittest.TestCase):
    """引擎是 from .appliers import ... 直接拿名字的，patch 必须打在引擎模块上：
    打在 appliers 模块上不会生效，测试会真的去下载 krpatch。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root)

    def test_krpatch_wins_when_available(self):
        binary = self.root / "krpatch"
        binary.write_text("", encoding="utf-8")
        with patch("ww_manager.incremental.engine.get_krpatch_path", return_value=binary):
            self.assertEqual(self.manager._select_applier(), "krpatch")
        self.assertEqual(self.manager.run.krpatch_path, binary)

    def test_wine_fallback_when_no_krpatch(self):
        with (
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=None),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
        ):
            self.assertEqual(self.manager._select_applier(), "hpatchz")

    def test_no_applier_at_all(self):
        with (
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=None),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(False, "no wine")),
        ):
            self.assertIsNone(self.manager._select_applier())

    def test_forced_hpatchz_skips_krpatch(self):
        with (
            patch.dict(os.environ, {"WW_APPLIER": "hpatchz"}),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_krpatch_path") as download,
        ):
            self.assertEqual(self.manager._select_applier(), "hpatchz")
        download.assert_not_called()

    def test_forced_krpatch_does_not_fall_back_to_wine(self):
        with (
            patch.dict(os.environ, {"WW_APPLIER": "krpatch"}),
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=None),
        ):
            self.assertIsNone(self.manager._select_applier())

    def test_unknown_applier_falls_back_to_auto(self):
        binary = self.root / "krpatch"
        binary.write_text("", encoding="utf-8")
        with (
            patch.dict(os.environ, {"WW_APPLIER": "banana"}),
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=binary),
            self.assertLogs("WW_Manager", level="WARNING"),
        ):
            self.assertEqual(self.manager._select_applier(), "krpatch")


class ReplaceFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_backup_path_suffix(self):
        self.assertEqual(_backup_path(Path("/g/Client/a.pak")), Path("/g/Client/a.pak.bak"))

    def test_successful_replace_drops_backup(self):
        src = self.root / "new" / "a.pak"
        src.parent.mkdir()
        src.write_bytes(b"new")
        dest = self.root / "Client" / "a.pak"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old")
        self.assertTrue(_safe_replace_file(src, dest))
        self.assertEqual(dest.read_bytes(), b"new")
        self.assertFalse(_backup_path(dest).exists())
        self.assertFalse(src.exists())

    def test_failure_restores_original_and_reports(self):
        src = self.root / "new" / "a.pak"
        src.parent.mkdir()
        src.write_bytes(b"new")
        dest = self.root / "Client" / "a.pak"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old")
        messages: list = []
        with patch("ww_manager.incremental.engine.shutil.move", side_effect=[None, OSError("磁盘满")]):
            self.assertFalse(_safe_replace_file(src, dest, error_callback=messages.append))
        self.assertEqual(dest.read_bytes(), b"old")
        self.assertTrue(any("替换文件失败" in m for m in messages))

    def test_failure_without_callback_is_logged(self):
        src = self.root / "missing.pak"
        dest = self.root / "Client" / "a.pak"
        dest.parent.mkdir(parents=True)
        with self.assertLogs("WW_Manager", level="ERROR"):
            self.assertFalse(_safe_replace_file(src, dest))

    def test_stale_backup_is_overwritten(self):
        src = self.root / "new.pak"
        src.write_bytes(b"new")
        dest = self.root / "Client" / "a.pak"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old")
        _backup_path(dest).write_bytes(b"stale")
        self.assertTrue(_safe_replace_file(src, dest))
        self.assertEqual(dest.read_bytes(), b"new")


class DeleteFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root)

    def test_only_existing_regular_files_are_removed(self):
        keep_dir = self.root / "Client" / "Content" / "dir.pak"
        keep_dir.mkdir(parents=True)
        victim = self.root / "Client" / "Content" / "old.pak"
        victim.write_bytes(b"x")
        removed = self.manager._apply_delete_files(
            ["Client/Content/old.pak", "Client/Content/dir.pak", "Client/Content/gone.pak", "../escape.pak"]
        )
        self.assertEqual(removed, 1)
        self.assertFalse(victim.exists())
        self.assertTrue(keep_dir.exists())

    def test_removal_failure_is_counted(self):
        victim = self.root / "Client" / "old.pak"
        victim.parent.mkdir(parents=True)
        victim.write_bytes(b"x")
        with patch.object(Path, "unlink", side_effect=OSError("只读")):
            self.assertEqual(self.manager._apply_delete_files(["Client/old.pak"]), 0)

    def test_empty_list_is_noop(self):
        self.assertEqual(self.manager._apply_delete_files([]), 0)


class PatchSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root)

    def test_present_sources_are_accepted(self):
        src = self.root / "Client" / "a.pak"
        src.parent.mkdir(parents=True)
        src.write_bytes(b"x")
        self.assertIsNone(self.manager._ensure_patch_sources([{"dest": "Client/a.pak"}]))

    def test_interrupted_update_is_restored_from_backup(self):
        dest = self.root / "Client" / "a.pak"
        dest.parent.mkdir(parents=True)
        _backup_path(dest).write_bytes(b"old")
        self.assertIsNone(self.manager._ensure_patch_sources([{"dest": "Client/a.pak"}]))
        self.assertEqual(dest.read_bytes(), b"old")
        self.assertFalse(_backup_path(dest).exists())

    def test_missing_source_is_reported(self):
        message = self.manager._ensure_patch_sources([{"dest": "Client/gone.pak"}])
        self.assertIn("源文件缺失", message or "")


class EngineEdgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manager = make_manager(self.root)

    def test_calculate_file_md5_wraps_os_error(self):
        with patch("ww_manager.incremental.engine.file_md5", side_effect=OSError("denied")):
            with self.assertRaises(IncrementalError):
                _calculate_file_md5(self.root / "a.pak")

    def test_current_version_config_error_is_unknown(self):
        with patch.object(self.manager.workspace, "read_json", side_effect=ConfigError("broken")):
            self.assertIsNone(self.manager.get_current_version())

    def test_is_file_verified_uses_digest_cache(self):
        cache = FakeDigestCache()
        manager = IncrementalManager(self.root, "cn", {"default": {"config": {}}}, CDN, digest_cache=cache)
        path = self.root / "a.pak"
        path.write_bytes(b"x" * 10)
        self.assertFalse(manager._is_file_verified(path, 10, "0" * 32))
        cache.values[str(path)] = "a" * 32
        self.assertTrue(manager._is_file_verified(path, 10, "A" * 32))
        self.assertFalse(manager._is_file_verified(path, 11, "a" * 32))
        self.assertTrue(manager._is_file_verified(path, 10, ""))

    def test_drop_digest_prefix_ignores_paths_outside_game(self):
        cache = FakeDigestCache()
        manager = IncrementalManager(self.root, "cn", {"default": {"config": {}}}, CDN, digest_cache=cache)
        manager._drop_digest_prefix(Path("/outside/cache"))
        self.assertEqual(cache.dropped, [])
        manager._drop_digest_prefix(self.root / ".ww_manager" / "download")
        self.assertEqual(len(cache.dropped), 1)
        self.assertTrue(cache.dropped[0](".ww_manager/download/x"))
        self.assertFalse(cache.dropped[0](".ww_manager/other/x"))

    def test_staged_groups_pending_rejects_malformed_items(self):
        group = {"dstFiles": [{"dest": "Client/a.pak"}]}
        self.assertEqual(self.manager.staged_groups_pending([group]), [group])

    def test_staged_groups_pending_accepts_verified_files(self):
        payload = b"staged"
        item: dict[str, Any] = {
            "dest": "Client/a.pak",
            "size": len(payload),
            "md5": hashlib.md5(payload, usedforsecurity=False).hexdigest(),
        }
        group = {"dstFiles": [item]}
        staged = self.manager._get_staged_patch_path(self.manager.download_dir, item["dest"])
        staged.parent.mkdir(parents=True)
        staged.write_bytes(payload)
        self.assertEqual(self.manager.staged_groups_pending([group]), [])

    def test_plan_download_without_version_returns_none(self):
        with self.assertLogs("WW_Manager", level="ERROR") as logs:
            self.assertIsNone(self.manager.plan_download())
        self.assertTrue(any("无法获取当前版本" in line for line in logs.output))

    def test_plan_download_without_index_url_returns_none(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"version": "3.0.0"}', encoding="utf-8")
        with self.assertLogs("WW_Manager", level="ERROR") as logs:
            self.assertIsNone(self.manager.plan_download())
        self.assertTrue(any("无法获取增量更新索引URL" in line for line in logs.output))

    def test_download_full_file_to_stage_missing_url_reports(self):
        item: dict[str, Any] = {"dest": "Client/a.pak", "size": 1, "md5": "0" * 32}
        staged = self.manager._get_staged_patch_path(self.manager.download_dir, item["dest"])
        messages: list[str] = []
        with (
            patch.object(self.manager, "_build_resource_url", return_value=None),
            patch.object(self.manager, "_full_resource_base", return_value=None),
        ):
            self.assertFalse(self.manager._download_full_file_to_stage(item, staged, messages.append))
        self.assertEqual(messages, ["无法获取资源路径"])
        self.assertFalse((self.root / item["dest"]).exists())

    def test_update_local_version_edge_cases(self):
        with self.assertLogs("WW_Manager", level="WARNING"):
            self.manager._update_local_version(None)
        with (
            patch.object(self.manager.workspace, "read_json", side_effect=ConfigError("broken")),
            self.assertLogs("WW_Manager", level="ERROR"),
        ):
            self.manager._update_local_version("3.9.0")
        with patch.object(self.manager.workspace, "read_json", return_value=[]):
            self.manager._update_local_version("3.9.0")
        with (
            patch.object(self.manager.workspace, "read_json", return_value={"version": "3.7.0"}),
            patch.object(self.manager.workspace, "write_json", side_effect=ConfigError("readonly")),
            self.assertLogs("WW_Manager", level="ERROR"),
        ):
            self.manager._update_local_version("3.9.0")

    def test_safe_replace_reports_restore_failure(self):
        src = self.root / "new.pak"
        src.write_bytes(b"new")
        dest = self.root / "Client" / "a.pak"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"old")
        calls = []

        def fake_move(source, target):
            calls.append((source, target))
            if len(calls) == 1:
                Path(target).write_bytes(Path(source).read_bytes())
                Path(source).unlink()
                return
            if len(calls) == 2:
                raise OSError("disk full")
            raise OSError("restore failed")

        messages: list[str] = []
        with patch("ww_manager.incremental.engine.shutil.move", side_effect=fake_move):
            self.assertFalse(_safe_replace_file(src, dest, messages.append))
        self.assertTrue(any("恢复备份失败" in message for message in messages))

    def test_run_krpatch_without_configured_path(self):
        verified, fallback, error = self.manager._run_krpatch(
            self.root / "p.krpdiff",
            self.root / "out",
            [{"dest": "Client/a.pak", "size": 1, "md5": "0" * 32}],
        )
        self.assertEqual(verified, set())
        self.assertEqual(fallback, {"Client/a.pak"})
        self.assertIn("未配置 krpatch", error or "")


if __name__ == "__main__":
    unittest.main()
