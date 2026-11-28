"""checkout 必须把当前档位的包清单并进差异集。

HD/UHD 的 pak 与公共清单是两份独立 index。只对比公共清单时，切服后 pak 会被判成
「全部不一致」，sync 于是重下几十 GiB；实测 global↔bilibili 的 52 个 pak 只有尾部
几十字节不同，完全可以走尾部差分。
"""

import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tests.test_checkout_cache import FakeDeps as _BaseFakeDeps
from tests.test_checkout_cache import FakeMd5Cache
from ww_manager.base.errors import NetworkError
from ww_manager.commands.checkout import use_case


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


PACK_ENTRY = {
    "indexFile": "packs/hd.json",
    "baseUrl": "zip",
    "version": "3.8.0",
}


def pack_manifest(dest: str, payload: bytes) -> dict:
    return {"resource": [{"dest": dest, "size": len(payload), "md5": md5(payload)}]}


class TierPackEntriesTests(unittest.TestCase):
    """`_tier_pack_entries`：归一化路径 + 每条都带上档位包自己的 URL。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fetched: list[str] = []
        self.manifest: dict | None = None
        self.deps: Any = self

    # --- 假 deps ---
    def _managed_path(self, dest: str) -> Path:
        return self.root / dest

    def _http_get_json(self, url: str):
        self.fetched.append(url)
        return self.manifest

    def test_entries_are_canonicalised_and_carry_pack_url(self):
        payload = b"pak"
        self.manifest = pack_manifest("Client/Content/hd/pakchunk1-HD-WindowsNoEditor.pak", payload)
        info = {"resourcePacks": {"hd": dict(PACK_ENTRY)}, "default": {"version": "3.8.0"}}

        entries = use_case._tier_pack_entries(self.deps, info, "https://cdn.example/", "hd")

        self.assertEqual(self.fetched, ["https://cdn.example/packs/hd.json"])
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        # 清单里是 hd，磁盘目录统一成 HD；URL 用原始路径拼档位包自己的 baseUrl。
        self.assertEqual(entry["dest"], "Client/Content/HD/pakchunk1-HD-WindowsNoEditor.pak")
        self.assertEqual(entry["source"], "Client/Content/hd/pakchunk1-HD-WindowsNoEditor.pak")
        self.assertEqual(
            entry["url"],
            "https://cdn.example/zip/Client/Content/hd/pakchunk1-HD-WindowsNoEditor.pak",
        )
        self.assertEqual(entry["md5"], md5(payload))

    def test_channel_without_pack_returns_empty(self):
        info = {"default": {"version": "3.8.0"}}

        self.assertEqual(use_case._tier_pack_entries(self.deps, info, "https://cdn.example/", "hd"), [])

    def test_pack_entry_without_index_is_ignored(self):
        info = {"resourcePacks": {"hd": {"baseUrl": "zip", "version": "3.8.0"}}}

        self.assertEqual(use_case._tier_pack_entries(self.deps, info, "https://cdn.example/", "hd"), [])

    def test_manifest_download_failure_raises(self):
        self.manifest = None
        info = {"resourcePacks": {"hd": dict(PACK_ENTRY)}}

        with self.assertRaises(NetworkError):
            use_case._tier_pack_entries(self.deps, info, "https://cdn.example/", "hd")


class _Md5Cache(FakeMd5Cache):
    def save(self) -> None:
        pass


class FakeDeps(_BaseFakeDeps):
    """在差异缓存的假 deps 上补 checkout 需要的档位相关接口。"""

    def __init__(self, root: Path):
        super().__init__(root)
        self.md5_cache = _Md5Cache()
        self.config = {"appId": "10003"}
        self.contexts: dict[str, dict] = {}
        self.tier_reads = 0
        self.pack_records: list[tuple[str, str, bool]] = []
        self.download_urls: list[str] = []
        self.tier_version = "3.8.0"
        self._launcher_info: dict | None = None
        self._cdn_node: str | None = None

    def _managed_path(self, dest: str) -> Path:
        return self.game_folder / dest

    def _checkout_via_cache(self, src: str, dst: str, src_ctx, dst_ctx, *, force_space: bool = False) -> None:
        use_case._checkout_via_cache(self, src, dst, src_ctx, dst_ctx, force_space=force_space)

    def _http_get_json(self, url: str):
        return None

    def current_server(self) -> str:
        return "cn"

    def checkout_cache_mode(self):
        return None

    def save_checkout_cache_mode(self, mode: str) -> None:
        pass

    def _detect_current_server(self) -> str:
        return "cn"

    def sync_files(self, force_check_md5: bool = False, tier=None, force_space: bool = False) -> None:
        pass

    def _read_resource_state(self) -> dict:
        self.tier_reads += 1
        return {"active_tier": "hd"}

    def resource_pack_version(self, pack: str):
        return self.tier_version

    def _record_resource_pack(self, pack: str, version: str, incomplete: bool = False) -> None:
        self.pack_records.append((pack, version, incomplete))

    def _fetch_server_context(self, server: str, tier: str | None = None) -> dict:
        assert tier == "hd", f"checkout 必须带上当前档位，实际 {tier!r}"
        return self.contexts[server]

    def _batch_download(self, tasks) -> int:
        for task in tasks:
            self.downloads.append(task["_dest"])
            self.download_urls.append(task["url"])
            task["path"].parent.mkdir(parents=True, exist_ok=True)
            task["path"].write_bytes(self.payloads[task["_dest"]])
        return 0


class CheckoutTierMergeTests(unittest.TestCase):
    """checkout 端到端：档位包进差异集、按档位 URL 下载。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.deps = FakeDeps(self.root)

    def game(self, dest: str) -> Path:
        return self.deps.game_folder / use_case._resource_rel_path(dest)

    def test_tier_pack_enters_diff_set_with_pack_url(self):
        common = "Client/Saved/Config/Engine.ini"
        pak = "Client/Content/HD/pakchunk1-HD-WindowsNoEditor.pak"
        old, new = b"old-pak", b"new-pak"
        self.game(pak).parent.mkdir(parents=True, exist_ok=True)
        self.game(pak).write_bytes(old)
        self.deps.payloads[pak] = new
        self.deps.contexts = {
            "cn": {
                "resource": [
                    {"dest": common, "size": 1, "md5": md5(b"x")},
                    {"dest": pak, "size": len(old), "md5": md5(old)},
                ],
                "version": "3.8.0",
                "tier_ok": True,
            },
            "bilibili": {
                "resource": [
                    {"dest": common, "size": 1, "md5": md5(b"x")},
                    {
                        "dest": pak,
                        "size": len(new),
                        "md5": md5(new),
                        "url": "https://pack.example/zip/Client/Content/hd/pakchunk1-HD-WindowsNoEditor.pak",
                    },
                ],
                "version": "3.8.0",
                "cdn": "https://cdn.example/",
                "res_base": "files",
                "info": {"default": {"version": "3.8.0"}},
                "tier_ok": True,
            },
        }

        use_case.checkout(self.deps, "bilibili")

        self.assertEqual(self.deps.downloads, [pak])
        self.assertEqual(
            self.deps.download_urls,
            ["https://pack.example/zip/Client/Content/hd/pakchunk1-HD-WindowsNoEditor.pak"],
        )
        self.assertEqual(self.game(pak).read_bytes(), new)

    def test_skipped_tier_is_recorded_as_incomplete(self):
        common = "Client/Saved/Config/Engine.ini"
        self.deps.payloads[common] = b"x"
        self.deps.contexts = {
            "cn": {
                "resource": [{"dest": common, "size": 1, "md5": md5(b"x")}],
                "version": "3.8.0",
                "tier_ok": False,
            },
            "bilibili": {
                "resource": [{"dest": common, "size": 1, "md5": md5(b"x")}],
                "version": "3.8.0",
                "cdn": "https://cdn.example/",
                "res_base": "files",
                "info": {"default": {"version": "3.8.0"}},
                "tier_ok": False,
            },
        }

        with patch.object(use_case.logger, "warning") as warning:
            use_case.checkout(self.deps, "bilibili")

        self.assertIn(("hd", "3.8.0", True), self.deps.pack_records)
        self.assertTrue(any("HD 档位包未纳入本次切换" in str(call) for call in warning.call_args_list))
