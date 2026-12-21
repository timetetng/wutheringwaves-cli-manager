"""cn↔bili 差异缓存的搬运细节：备份、恢复、回填、隔离。

以前这些路径没有直接测试——test_checkout_command 只覆盖「选哪条路」。
搬运本身恰恰是最容易出事的部分：中断时留下半截游戏文件、坏缓存永不自愈、
把上次切换遗留的目标服内容存成源服备份。
"""

import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.base.errors import NetworkError
from ww_manager.base.fs import replace_with_file
from ww_manager.commands.checkout import use_case


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class FakeMd5Cache:
    """和真实 MD5Cache 一样按路径给出当前内容的 md5，够 use_case 用。"""

    def __init__(self):
        self.values: dict[Path, str] = {}

    def get(self, path: Path):
        if not path.is_file():
            return None
        return md5(path.read_bytes())

    def set(self, path: Path, value: str) -> None:
        self.values[Path(path)] = value

    def clear(self, path: Path) -> None:
        self.values.pop(Path(path), None)


class FakeDeps:
    def __init__(self, root: Path):
        self.game_folder = root / "game"
        self.game_folder.mkdir(parents=True)
        self.diff_cache_dir = root / "cache"
        self.diff_cache_dir.mkdir(parents=True)
        self.diff_cache_manifest = self.diff_cache_dir / "manifest.json"
        self.server_type = "cn"
        self.md5_cache = FakeMd5Cache()
        self.payloads: dict[str, bytes] = {}
        self.downloads: list[str] = []
        self.manifest: dict = {}
        self.reset_calls = 0
        self.config_updates = 0

    # --- 与真实实现共用同一批函数：测的是它们的组合行为 ---
    def _server_cache_path(self, server: str, dest: str) -> Path:
        return use_case._server_cache_path(self, server, dest)

    def _safe_md5(self, path: Path):
        return use_case._safe_md5(self, path)

    def _backup_src_to_cache(self, src: str, dest: str, item=None) -> None:
        use_case._backup_src_to_cache(self, src, dest, item)

    def _isolate_src_only(self, src: str, dest: str) -> None:
        use_case._isolate_src_only(self, src, dest)

    def _download_diff_dst(self, dst: str, to_download, dst_ctx, *, force_space: bool = False) -> int:
        return use_case._download_diff_dst(self, dst, to_download, dst_ctx, force_space=force_space)

    # --- 纯桩：不在这里重复下载器与空间检查 ---
    def _check_download_space(self, tasks, force_space: bool = False) -> None:
        pass

    def _batch_download(self, tasks) -> int:
        for task in tasks:
            self.downloads.append(task["_dest"])
            task["path"].parent.mkdir(parents=True, exist_ok=True)
            task["path"].write_bytes(self.payloads[task["_dest"]])
        return 0

    def _load_cache_manifest(self) -> dict:
        return dict(self.manifest)

    def _save_cache_manifest(self, manifest: dict) -> None:
        self.manifest = dict(manifest)

    def _reset_diff_cache(self) -> None:
        self.reset_calls += 1

    def _update_local_config(self, tier: str | None = None, *, tier_switched: bool = True) -> None:
        self.config_updates += 1
        self.tier_switched = tier_switched


class CheckoutCacheTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.deps = FakeDeps(self.root)

    def game(self, dest: str) -> Path:
        return use_case._game_path(self.deps.game_folder, dest)

    def cache(self, server: str, dest: str) -> Path:
        return self.deps._server_cache_path(server, dest)


class BackupSrcTests(CheckoutCacheTestCase):
    def test_valid_cache_is_left_alone(self):
        dest = "Client/Content/HD/data.pak"
        payload = b"source-version"
        self.game(dest).parent.mkdir(parents=True, exist_ok=True)
        self.game(dest).write_bytes(payload)
        cache = self.cache("cn", dest)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(payload)
        before = cache.stat().st_ino

        self.deps._backup_src_to_cache("cn", dest, {"dest": dest, "md5": md5(payload)})

        # 命中有效缓存时不该重写：大文件重写一次就是几 GiB 的 IO
        self.assertEqual(cache.stat().st_ino, before)

    def test_truncated_cache_is_rebuilt(self):
        dest = "Client/Content/HD/data.pak"
        payload = b"source-version"
        self.game(dest).parent.mkdir(parents=True, exist_ok=True)
        self.game(dest).write_bytes(payload)
        cache = self.cache("cn", dest)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"source")  # 上次中断留下的截断文件

        self.deps._backup_src_to_cache("cn", dest, {"dest": dest, "md5": md5(payload)})

        self.assertEqual(cache.read_bytes(), payload)

    def test_does_not_store_target_version_as_source_backup(self):
        dest = "Client/Content/HD/data.pak"
        self.game(dest).parent.mkdir(parents=True, exist_ok=True)
        self.game(dest).write_bytes(b"target-version")  # 上次切换已经写进游戏目录
        cache = self.cache("cn", dest)
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(b"stale-junk")

        self.deps._backup_src_to_cache("cn", dest, {"dest": dest, "md5": md5(b"source-version")})

        # 游戏里那份不是源服版本，就没有可备份的内容
        self.assertEqual(cache.read_bytes(), b"stale-junk")

    def test_without_manifest_item_still_copies(self):
        dest = "Client/Content/HD/only-cn.pak"
        self.game(dest).parent.mkdir(parents=True, exist_ok=True)
        self.game(dest).write_bytes(b"payload")

        self.deps._backup_src_to_cache("cn", dest)

        self.assertEqual(self.cache("cn", dest).read_bytes(), b"payload")


class ReplaceWithFileTests(CheckoutCacheTestCase):
    def test_replaces_content(self):
        target = self.root / "game.pak"
        target.write_bytes(b"old")
        source = self.root / "cache.pak"
        source.write_bytes(b"new")

        replace_with_file(source, target)

        self.assertEqual(target.read_bytes(), b"new")

    def test_failure_leaves_original_intact(self):
        target = self.root / "game.pak"
        target.write_bytes(b"old")
        source = self.root / "cache.pak"
        source.write_bytes(b"new")

        def broken(src, dst):
            Path(dst).write_bytes(b"new-bl")
            raise OSError("磁盘满")

        with patch("ww_manager.base.fs.reflink_or_copy", side_effect=broken):
            with self.assertRaises(OSError):
                replace_with_file(source, target)

        # 目标必须是旧内容或完整新内容，不能是半截
        self.assertEqual(target.read_bytes(), b"old")
        leftovers = [p.name for p in self.root.iterdir() if ".wwtmp." in p.name]
        self.assertEqual(leftovers, [])


class DownloadBackfillTests(CheckoutCacheTestCase):
    def test_downloaded_files_are_written_back_to_cache(self):
        dest = "Client/Content/HD/data.pak"
        payload = b"target-version"
        self.deps.payloads[dest] = payload
        ctx = {"cdn": "https://example.invalid/", "res_base": "files", "resource": [], "version": "3.8.0"}

        count = self.deps._download_diff_dst("global", [(dest, len(payload), md5(payload))], ctx)

        self.assertEqual(count, 1)
        self.assertEqual(self.game(dest).read_bytes(), payload)
        self.assertEqual(self.cache("global", dest).read_bytes(), payload)

    def test_partial_failure_still_backfills_finished_files(self):
        """一个文件下载失败时，已经下好的那些仍要进缓存。"""
        good = "Client/Content/HD/good.pak"
        bad = "Client/Content/HD/bad.pak"
        payload = b"target-version"
        self.deps.payloads[good] = payload
        ctx = {"cdn": "https://example.invalid/", "res_base": "files", "resource": [], "version": "3.8.0"}

        def batch(tasks):
            for task in tasks:
                if task["_dest"] == bad:
                    continue
                task["path"].parent.mkdir(parents=True, exist_ok=True)
                task["path"].write_bytes(self.deps.payloads[task["_dest"]])
            return 1

        self.deps._batch_download = batch
        with self.assertRaises(NetworkError):
            self.deps._download_diff_dst(
                "global", [(good, len(payload), md5(payload)), (bad, 8, md5(b"whatever"))], ctx
            )
        self.assertEqual(self.cache("global", good).read_bytes(), payload)
        self.assertFalse(self.cache("global", bad).exists())


class IsolateTests(CheckoutCacheTestCase):
    def test_only_src_file_is_cached_then_removed(self):
        dest = "Client/Content/HD/only-cn.pak"
        self.game(dest).parent.mkdir(parents=True, exist_ok=True)
        self.game(dest).write_bytes(b"cn-only")

        self.deps._isolate_src_only("cn", dest)

        self.assertFalse(self.game(dest).exists())
        self.assertEqual(self.cache("cn", dest).read_bytes(), b"cn-only")


class CheckoutViaCacheTests(CheckoutCacheTestCase):
    def ctx(self, items, version="3.8.0"):
        return {"cdn": "https://example.invalid/", "res_base": "files", "resource": items, "version": version}

    def test_switch_moves_shared_swaps_changed_and_isolates_src_only(self):
        shared = "Client/Content/HD/shared.pak"
        changed = "Client/Content/HD/changed.pak"
        cn_only = "Client/Content/HD/cn-only.pak"
        new_in_bili = "Client/Content/HD/bili-only.pak"
        for dest, payload in ((shared, b"same"), (changed, b"cn-version"), (cn_only, b"cn-only")):
            self.game(dest).parent.mkdir(parents=True, exist_ok=True)
            self.game(dest).write_bytes(payload)
        self.deps.payloads[changed] = b"bili-version"
        self.deps.payloads[new_in_bili] = b"bili-new"

        src_ctx = self.ctx(
            [
                {"dest": shared, "size": 4, "md5": md5(b"same")},
                {"dest": changed, "size": 12, "md5": md5(b"cn-version")},
                {"dest": cn_only, "size": 7, "md5": md5(b"cn-only")},
            ]
        )
        dst_ctx = self.ctx(
            [
                {"dest": shared, "size": 4, "md5": md5(b"same")},
                {"dest": changed, "size": 12, "md5": md5(b"bili-version")},
                {"dest": new_in_bili, "size": 8, "md5": md5(b"bili-new")},
            ]
        )

        use_case._checkout_via_cache(self.deps, "cn", "bilibili", src_ctx, dst_ctx)

        self.assertEqual(self.game(shared).read_bytes(), b"same")
        self.assertEqual(self.game(changed).read_bytes(), b"bili-version")
        self.assertEqual(self.game(new_in_bili).read_bytes(), b"bili-new")
        self.assertFalse(self.game(cn_only).exists())
        # 源服版本被备份，目标服新内容也进了缓存，切回去才不用重新下载
        self.assertEqual(self.cache("cn", changed).read_bytes(), b"cn-version")
        self.assertEqual(self.cache("bilibili", changed).read_bytes(), b"bili-version")
        # 下载顺序按 dest 排序，日志与重跑时可对照
        self.assertEqual(self.deps.downloads, [new_in_bili, changed])
        self.assertIn("version", self.deps.manifest)


class MajorVersionCacheTests(CheckoutCacheTestCase):
    def test_same_major_minor_keeps_cache(self):
        self.deps.manifest = {"major_minor": [4, 0]}
        self.assertFalse(use_case._reset_stale_diff_cache(self.deps, "4.0.1"))
        self.assertEqual(self.deps.reset_calls, 0)

    def test_major_minor_change_resets_cache(self):
        self.deps.manifest = {"major_minor": [3, 8]}
        with self.assertLogs("WW_Manager", level="INFO") as logs:
            self.assertTrue(use_case._reset_stale_diff_cache(self.deps, "4.0.0"))
        self.assertEqual(self.deps.reset_calls, 1)
        self.assertIn("3.8 -> 4.0", "\n".join(logs.output))

    def test_missing_major_minor_does_not_reset(self):
        self.deps.manifest = {"version": 1}
        self.assertFalse(use_case._reset_stale_diff_cache(self.deps, "4.0.0"))
        self.assertEqual(self.deps.reset_calls, 0)

    def test_invalid_version_does_not_reset(self):
        self.deps.manifest = {"major_minor": [3, 8]}
        self.assertFalse(use_case._reset_stale_diff_cache(self.deps, None))
        self.assertEqual(self.deps.reset_calls, 0)

    def test_invalid_manifest_major_does_not_reset(self):
        self.deps.manifest = {"major_minor": [3]}
        self.assertFalse(use_case._reset_stale_diff_cache(self.deps, "4.0.0"))
        self.assertEqual(self.deps.reset_calls, 0)

    def test_record_cache_major_updates_manifest(self):
        self.deps.manifest = {"version": 1, "custom": "kept"}
        use_case._record_cache_major(self.deps, "4.0.0")
        self.assertEqual(self.deps.manifest["major_minor"], [4, 0])
        self.assertEqual(self.deps.manifest["custom"], "kept")

    def test_record_cache_major_writes_version_without_parseable_version(self):
        self.deps.manifest = {"custom": "kept"}
        use_case._record_cache_major(self.deps, None)
        self.assertEqual(self.deps.manifest["version"], 1)
        self.assertEqual(self.deps.manifest["custom"], "kept")


if __name__ == "__main__":
    unittest.main()
