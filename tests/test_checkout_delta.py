"""尾部差分切换：Range 服务器上的正向、反向与整文件回退。"""

import hashlib
import struct
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from ww_manager.commands.checkout import delta as delta_module
from ww_manager.commands.checkout.delta import (
    MAX_PATCH_ENCODED,
    MAX_PATCH_RANGES,
    PATCH_SCHEMA,
    DeltaContext,
    DeltaServices,
    _apply_patch,
    _diff_ranges,
    _encode_ranges,
    _patch_covers,
    _patch_path,
    _patch_worth_it,
    _save_patch,
    checkout_delta,
)


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class RangeServer(ThreadingHTTPServer):
    payloads: dict


class RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        assert isinstance(self.server, RangeServer)
        data = self.server.payloads.get(unquote(self.path))
        if data is None:
            self.send_error(404)
            return
        rng = self.headers.get("Range")
        if not rng:
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        start_s, end_s = rng.removeprefix("bytes=").split("-", 1)
        start = int(start_s)
        end = int(end_s) if end_s else len(data) - 1
        end = min(end, len(data) - 1)
        body = data[start : end + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class FakeDeps:
    def __init__(self, root: Path, payloads: dict):
        self.game_folder = root / "game"
        self.diff_cache_dir = root / "diff_cache"
        self.game_folder.mkdir(parents=True)
        self.server_type = "bilibili"
        self.config = {}
        self.payloads = payloads
        self.downloads = 0
        self.md5_cache = type(
            "Cache",
            (),
            {
                "clear": lambda self, _p: None,
                "get": lambda self, path, **_: self._md5(path) if path.is_file() else None,
                "set": lambda self, _p, _m: None,
                "_md5": staticmethod(lambda path: md5(path.read_bytes())),
            },
        )()

    def check_download_space(self, tasks, force_space=False):
        return None

    def download_diff(self, dst, to_download, dst_ctx, *, force_space):
        self.downloads += len(to_download)
        for dest, _size, _md5 in to_download:
            target = self.game_folder / dest
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(self.payloads["/files/" + dest])
        return len(to_download)

    def isolate_source_only(self, src, dest):
        (self.game_folder / dest).unlink(missing_ok=True)

    def update_local_config(self, *, tier_switched: bool = True):
        return None

    @property
    def services(self):
        return DeltaServices(
            context=DeltaContext(self.game_folder, self.diff_cache_dir, self.md5_cache),
            transfer=self,
            source=self,
            config=self,
        )


class PatchBudgetTests(unittest.TestCase):
    """补丁要守住区间条数与编码后大小，否则稀疏差异会把内存和磁盘撑爆。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-delta-budget-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_diff_ranges_gives_up_on_alternating_bytes(self):
        size = MAX_PATCH_RANGES * 2 + 4
        source = bytes(size)
        target = bytearray(source)
        for offset in range(0, size, 2):
            target[offset] = 1
        path = self.root / "alt.bin"
        path.write_bytes(source)

        self.assertIsNone(_diff_ranges(path, 0, bytes(target)))

    def test_diff_ranges_keeps_small_change(self):
        source = b"A" * 4096
        target = b"A" * 2048 + b"B" * 4 + b"A" * 2044
        path = self.root / "small.bin"
        path.write_bytes(source)

        ranges = _diff_ranges(path, 0, target)

        self.assertIsNotNone(ranges)
        assert ranges is not None
        self.assertEqual(ranges, [(2048, b"AAAA", b"BBBB")])

    def test_patch_worth_it_caps_range_count(self):
        ranges = [(index, b"a", b"b") for index in range(MAX_PATCH_RANGES + 1)]

        self.assertFalse(_patch_worth_it(ranges, len(ranges), 1 << 30))

    def test_patch_worth_it_caps_encoded_size(self):
        half = MAX_PATCH_ENCODED // 2
        ranges = [(0, b"a" * half, b"b" * half)]

        self.assertFalse(_patch_worth_it(ranges, half, 1 << 30))

    def test_patch_worth_it_accepts_partial_pak_rewrite(self):
        ranges = [(index * 4096, b"a" * 64, b"b" * 64) for index in range(8)]

        self.assertTrue(_patch_worth_it(ranges, 512, 1 << 30))


class PatchCoverageTests(unittest.TestCase):
    """回程估算只认摘要对得上现版本的补丁，旧补丁不能算成「切回不用下载」。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-delta-cover-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.services = DeltaServices(
            context=DeltaContext(self.root / "game", self.root / "cache", None),
            transfer=None,  # type: ignore[arg-type]
            source=None,  # type: ignore[arg-type]
            config=None,  # type: ignore[arg-type]
        )
        self.src_map = {"a.pak": {"dest": "a.pak", "size": 4, "md5": "1111"}}
        self.dst_map = {"a.pak": {"dest": "a.pak", "size": 4, "md5": "2222"}}

    def save(self, a: str, b: str, src_md5: str, dst_md5: str) -> None:
        _save_patch(
            self.services,
            a,
            b,
            "a.pak",
            {
                "schema": PATCH_SCHEMA,
                "size": 4,
                "md5": dst_md5,
                "src_md5": src_md5,
                "dst_md5": dst_md5,
                "ranges": [],
            },
        )

    def covers(self) -> bool:
        return _patch_covers(self.services, "a.pak", "bilibili", "global", self.src_map, self.dst_map)

    def test_matching_patch_counts_as_cached(self):
        self.save("bilibili", "global", "1111", "2222")

        self.assertTrue(self.covers())

    def test_reverse_direction_patch_also_counts(self):
        self.save("global", "bilibili", "2222", "1111")

        self.assertTrue(self.covers())

    def test_stale_patch_is_ignored(self):
        self.save("bilibili", "global", "old", "new")

        self.assertFalse(self.covers())

    def test_corrupt_patch_is_ignored(self):
        path = _patch_path(self.services, "bilibili", "global", "a.pak")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")

        self.assertFalse(self.covers())


class CdnSelectionTests(unittest.TestCase):
    """资源 CDN 采样必须按清单给的路径走，档位包不在公共资源根下。"""

    def sample(self, item: dict) -> list:
        ctx = {"info": {"cdnList": []}, "res_base": "files", "resource": [item]}
        seen: list = []

        def fake_range(url, start, end, **_kwargs):
            seen.append(url)
            return b"\0" * (end - start + 1)

        with (
            patch.object(
                delta_module,
                "index_sources",
                return_value=[("https://a.example/", ""), ("https://b.example/", "")],
            ),
            patch.object(delta_module, "request_range", side_effect=fake_range),
        ):
            delta_module._select_resource_cdn(ctx)
        return seen

    def test_tier_pack_uses_its_own_base_path(self):
        seen = self.sample(
            {
                "dest": "Client/Content/HD/pak.pak",
                "size": delta_module.CDN_SAMPLE_BYTES,
                "url": "https://cdn.example/zip/Client/Content/HD/pak.pak",
            }
        )

        self.assertTrue(seen)
        for url in seen:
            self.assertIn("/zip/Client/Content/HD/pak.pak", url)
            self.assertNotIn("/files/Client/Content/HD/pak.pak", url)

    def test_common_resource_falls_back_to_resource_root(self):
        seen = self.sample({"dest": "Client/Content/Paks/base.pak", "size": delta_module.CDN_SAMPLE_BYTES})

        self.assertTrue(seen)
        for url in seen:
            self.assertIn("/files/Client/Content/Paks/base.pak", url)


class DeltaSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = RangeServer(("127.0.0.1", 0), RangeHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}/"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-delta-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.server.payloads = {}
        self.deps = FakeDeps(self.root, self.server.payloads)

    def asset(self, dest, source, target):
        self.server.payloads["/files/" + dest] = target  # type: ignore[attr-defined]
        path = self.deps.game_folder / dest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source)
        return {
            "src": {"dest": dest, "size": len(source), "md5": md5(source)},
            "dst": {"dest": dest, "size": len(target), "md5": md5(target)},
        }

    def ctx(self, items):
        return {"cdn": self.base, "res_base": "files", "resource": items, "version": "3.8.0"}

    def test_tail_patch_forward_and_reverse(self):
        dest = "Client/Content/HD/data.pak"
        a = self.asset(dest, b"A" * 4096 + b"B" * 2048, b"A" * 4096 + b"C" * 2048)
        src_ctx, dst_ctx = self.ctx([a["src"]]), self.ctx([a["dst"]])
        self.assertIsNone(checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx))
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"A" * 4096 + b"C" * 2048)
        # 反向切换应命中同一份可逆补丁，不再请求服务器。
        self.assertIsNone(checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx))
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"A" * 4096 + b"B" * 2048)

    def test_cached_patch_reuses_known_local_md5(self):
        """命中缓存补丁时不该再整份重读本地大文件算 md5。"""
        dest = "Client/Content/HD/data.pak"
        a = self.asset(dest, b"A" * 4096 + b"B" * 2048, b"A" * 4096 + b"C" * 2048)
        src_ctx, dst_ctx = self.ctx([a["src"]]), self.ctx([a["dst"]])
        checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        calls = []
        original = delta_module.safe_file_md5

        def spy(path):
            calls.append(path)
            return original(path)

        with patch("ww_manager.commands.checkout.delta.safe_file_md5", side_effect=spy):
            checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx, cache_mode="patch")

        # 只允许对补丁输出校验一次；本地源文件的摘要应沿用探测阶段算好的那份
        self.assertEqual(len(calls), 1)

    def test_full_cache_seeds_both_sides_and_restores_without_server(self):
        dest = "Client/Content/HD/data.pak"
        item = self.asset(dest, b"A" * 4096 + b"B" * 2048, b"A" * 4096 + b"C" * 2048)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        self.assertIsNone(checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="full"))
        self.assertTrue((self.deps.diff_cache_dir / "bilibili" / dest).is_file())
        self.assertTrue((self.deps.diff_cache_dir / "global" / dest).is_file())

        # 反向切换不应再碰服务器，也不应触发整文件下载。
        self.server.payloads.clear()
        self.deps.downloads = 0
        self.assertIsNone(checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx, cache_mode="full"))
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"A" * 4096 + b"B" * 2048)
        self.assertEqual(self.deps.downloads, 0)

    def test_snapshot_bytes_are_included_in_space_check(self):
        """patch 模式覆盖前要留快照，空间检查必须把快照和下载一起算。"""
        dest = "Client/Content/HD/mixed.pak"
        # 两版长度不同，探测阶段必然放弃补丁，只能整文件下载。
        item = self.asset(dest, b"A" * 4096, b"Z" * 8192)
        checks = []
        original = self.deps.check_download_space
        self.deps.check_download_space = lambda tasks, force_space=False: checks.append(
            sum(int(task["size"]) for task in tasks)
        )
        self.addCleanup(setattr, self.deps, "check_download_space", original)

        checkout_delta(
            self.deps.services,
            "bilibili",
            "global",
            self.ctx([item["src"]]),
            self.ctx([item["dst"]]),
            cache_mode="patch",
        )

        self.assertEqual(checks[-1], 8192 + 4096, "快照与下载文件的峰值没有一起检查")
        self.assertFalse((self.deps.diff_cache_dir / "staging").exists(), "快照用完必须清掉")

    def test_failed_download_leaves_no_staging_snapshot(self):
        dest = "Client/Content/HD/broken.pak"
        item = self.asset(dest, b"A" * 4096, b"Z" * 8192)

        def boom(*_args, **_kwargs):
            raise OSError("磁盘满了")

        self.deps.download_diff = boom

        with self.assertRaises(OSError):
            checkout_delta(
                self.deps.services,
                "bilibili",
                "global",
                self.ctx([item["src"]]),
                self.ctx([item["dst"]]),
                cache_mode="patch",
            )

        self.assertFalse((self.deps.diff_cache_dir / "staging").exists())

    def test_patch_mode_stores_reverse_patch_before_restore(self):
        """patch 模式从目标缓存恢复时，先用现有两份文件差出补丁，回程零下载。"""
        dest = "Client/Content/HD/restored.pak"
        source = b"A" * 4096 + b"B" * 2048
        target = b"A" * 4096 + b"C" * 2048
        item = self.asset(dest, source, target)
        cached = self.deps.diff_cache_dir / "global" / dest
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(target)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])

        checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        self.assertEqual((self.deps.game_folder / dest).read_bytes(), target)
        patch = self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")
        self.assertTrue(patch.is_file(), "覆盖前没有生成回程补丁")
        self.assertFalse(cached.exists(), "补丁已能双向恢复，目标服整份缓存应当删掉")

        self.deps.downloads = 0
        checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx, cache_mode="patch")
        self.assertEqual(self.deps.downloads, 0, "回程不应该再下载")
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), source)

    def test_patch_mode_keeps_source_copy_when_size_differs(self):
        """两版长度不同时差不出补丁，只能留源服整份。"""
        dest = "Client/Content/HD/sized.pak"
        source = b"A" * 64
        target = b"B" * 96
        item = self.asset(dest, source, target)
        cached = self.deps.diff_cache_dir / "global" / dest
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(target)

        checkout_delta(
            self.deps.services,
            "bilibili",
            "global",
            self.ctx([item["src"]]),
            self.ctx([item["dst"]]),
            cache_mode="patch",
        )

        self.assertEqual((self.deps.game_folder / dest).read_bytes(), target)
        kept = self.deps.diff_cache_dir / "bilibili" / dest
        self.assertTrue(kept.is_file(), "回程没有可恢复的源服版本")
        self.assertEqual(kept.read_bytes(), source)

    def test_apply_patch_rejects_corrupt_or_mismatched_patch(self):
        path = self.deps.game_folder / "Client/Content/HD/apply.pak"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"AAAABBBB")
        good = {
            "size": 8,
            "src_md5": md5(b"AAAABBBB"),
            "dst_md5": md5(b"AAAACCCC"),
            "ranges": _encode_ranges([(4, b"BBBB", b"CCCC")]),
        }
        self.assertTrue(_apply_patch(path, good, True))
        self.assertEqual(path.read_bytes(), b"AAAACCCC")

        path.write_bytes(b"AAAABBBB")
        self.assertFalse(_apply_patch(path, {**good, "src_md5": "bad"}, True))
        self.assertFalse(_apply_patch(path, {**good, "size": 7}, True))
        self.assertFalse(_apply_patch(path, {**good, "ranges": _encode_ranges([(4, b"XXXX", b"CCCC")])}, True))
        self.assertFalse(_apply_patch(path, {**good, "dst_md5": "bad"}, True))
        self.assertFalse(_apply_patch(path, {"size": 8}, True))  # 缺键

    def test_manifest_write_failure_does_not_undo_switch(self):
        dest = "Client/Content/HD/data.pak"
        item = self.asset(dest, b"A" * 4096 + b"B" * 2048, b"A" * 4096 + b"C" * 2048)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        # 让 manifest 的父路径变成文件，写入必然失败；切换本身仍应成功。
        (self.deps.diff_cache_dir / "delta").mkdir(parents=True)
        (self.deps.diff_cache_dir / "delta" / "manifest.json").mkdir()
        self.assertIsNone(checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx))
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"A" * 4096 + b"C" * 2048)

    def test_patch_mode_does_not_seed_full_source_cache(self):
        dest = "Client/Content/HD/data.pak"
        item = self.asset(dest, b"A" * 4096 + b"B" * 2048, b"A" * 4096 + b"C" * 2048)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        self.assertIsNone(
            checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")
        )
        self.assertFalse((self.deps.diff_cache_dir / "bilibili" / dest).exists())
        self.assertFalse((self.deps.diff_cache_dir / "global" / dest).exists())
        self.assertTrue((self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")).exists())

    def test_large_difference_falls_back_instead_of_bloating_patch(self):
        dest = "Client/Content/HD/large.bin"
        a = self.asset(dest, b"A" * (1 << 20), b"B" * (1 << 20))
        src_ctx, dst_ctx = self.ctx([a["src"]]), self.ctx([a["dst"]])
        self.assertIsNone(
            checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")
        )
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"B" * (1 << 20))
        patch = self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")
        self.assertFalse(patch.exists())

    def test_patch_mode_keeps_source_copy_when_file_cannot_be_diffed(self):
        # 差不出补丁的文件必须留一份源服整文件，否则下次切回要重新探测 + 整包重下。
        dest = "Client/Content/HD/large.bin"
        a = self.asset(dest, b"A" * (1 << 20), b"B" * (1 << 20))
        src_ctx, dst_ctx = self.ctx([a["src"]]), self.ctx([a["dst"]])

        checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        cached = self.deps.diff_cache_dir / "bilibili" / dest
        self.assertTrue(cached.is_file())
        self.assertEqual(md5(cached.read_bytes()), a["src"]["md5"])

    def test_probe_failure_downloads_then_stores_local_patch(self):
        # 探测失败也不能留着整包：下载后本地差分，存可逆补丁并删掉整份。
        dest = "Client/Content/HD/data.pak"
        item = self.asset(dest, b"A" * 4096 + b"B" * 2048, b"A" * 4096 + b"C" * 2048)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        with patch("ww_manager.commands.checkout.delta._discover", return_value=None):
            checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        self.assertEqual(self.deps.downloads, 1)
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"A" * 4096 + b"C" * 2048)
        self.assertTrue((self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")).is_file())
        self.assertFalse((self.deps.diff_cache_dir / "global" / dest).exists())
        self.assertFalse((self.deps.diff_cache_dir / "bilibili" / dest).exists())

        # 反向切回应只靠补丁完成。
        self.deps.downloads = 0
        checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx, cache_mode="patch")
        self.assertEqual(self.deps.downloads, 0)
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"A" * 4096 + b"B" * 2048)

    def test_probe_failure_keeps_source_copy_when_local_diff_too_large(self):
        dest = "Client/Content/HD/large.bin"
        item = self.asset(dest, b"A" * (1 << 20), b"B" * (1 << 20))
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        with patch("ww_manager.commands.checkout.delta._discover", return_value=None):
            checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        self.assertFalse((self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")).exists())
        cached = self.deps.diff_cache_dir / "bilibili" / dest
        self.assertTrue(cached.is_file())
        self.assertEqual(md5(cached.read_bytes()), item["src"]["md5"])

    def test_same_name_and_size_twin_is_reused_without_download(self):
        # 各服同名的包可能只是换了目录：同名同大小且内容一致时不该再下载。
        payload = b"P" * 4096
        twin = "Client/Saved/Resources/3.8.0/HD/data.pak"
        dest = "Client/Content/HD/data.pak"
        twin_path = self.deps.game_folder / twin
        twin_path.parent.mkdir(parents=True, exist_ok=True)
        twin_path.write_bytes(payload)
        src_ctx = self.ctx([{"dest": twin, "size": len(payload), "md5": md5(payload)}])
        dst_ctx = self.ctx([{"dest": dest, "size": len(payload), "md5": md5(payload)}])

        checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        self.assertEqual(self.deps.downloads, 0)
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), payload)

    def test_apply_patch_rejects_ranges_that_change_file_length(self):
        # 补丁只重写等长字节；长度跟着变的补丁存不住，也不能拿来改写。
        path = self.deps.game_folder / "Client/Content/HD/grow.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"AAAABBBB")
        patch = {
            "size": 9,
            "src_md5": md5(b"AAAABBBB"),
            "dst_md5": md5(b"AAAACCCCC"),
            "ranges": _encode_ranges([(4, b"BBBB", b"CCCCC")]),
        }
        self.assertFalse(_apply_patch(path, patch, True))
        self.assertEqual(path.read_bytes(), b"AAAABBBB")

    def test_apply_patch_rejects_source_longer_than_declared(self):
        # 源版本比 size 声明的目标长时，按目标长度比对的补丁会截断尾部。
        path = self.deps.game_folder / "Client/Content/HD/truncated.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"AAAABBBBX")
        patch = {
            "size": 8,
            "src_md5": md5(b"AAAABBBBX"),
            "dst_md5": md5(b"AAAACCCC"),
            "ranges": _encode_ranges([(4, b"BBBB", b"CCCC")]),
        }
        self.assertFalse(_apply_patch(path, patch, True))
        self.assertEqual(path.read_bytes(), b"AAAABBBBX")

    def test_patch_is_not_stored_when_versions_differ_in_size(self):
        # 源版本更长时按目标长度逐字节比对会截断尾部，存下的补丁两个方向都还原不了。
        dest = "Client/Binaries/Win64/GameBabyConfig64.dat"
        source = b"<DomainUrl>pc.crashsight.wetest.net</DomainUrl>\r\n"
        target = b"<DomainUrl>pc.crashsight.qq.com</DomainUrl>\r\n"
        assert len(source) != len(target)
        item = self.asset(dest, source, target)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        stale = self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_text("{}", encoding="utf-8")

        with patch("ww_manager.commands.checkout.delta._discover", return_value=None):
            checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="patch")

        self.assertEqual((self.deps.game_folder / dest).read_bytes(), target)
        self.assertFalse(stale.exists())
        cached = self.deps.diff_cache_dir / "bilibili" / dest
        self.assertEqual(md5(cached.read_bytes()), item["src"]["md5"])

        # 反向切回靠这份整份缓存，不再下载。
        self.deps.downloads = 0
        self.assertIsNone(
            checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx, cache_mode="patch")
        )
        self.assertEqual(self.deps.downloads, 0)
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), source)

    def test_size_change_keeps_source_cache_before_overwrite(self):
        """两服文件大小不同时，覆盖前也要先留源服副本，否则切回来只能重下。"""
        dest = "Client/Binaries/Win64/sized.bin"
        source = b"old" * 10
        target = b"new" * 20
        a = self.asset(dest, source, target)
        cached = self.deps.diff_cache_dir / "global" / dest
        cached.parent.mkdir(parents=True, exist_ok=True)
        cached.write_bytes(target)

        checkout_delta(
            self.deps.services, "bilibili", "global", self.ctx([a["src"]]), self.ctx([a["dst"]]), cache_mode="full"
        )

        self.assertEqual((self.deps.game_folder / dest).read_bytes(), target)
        kept = self.deps.diff_cache_dir / "bilibili" / dest
        self.assertTrue(kept.is_file(), "源服副本没有留下，切回来只能重新下载")
        self.assertEqual(kept.read_bytes(), source)

    def test_size_change_falls_back_to_full_download(self):
        dest = "Client/Binaries/Win64/dll.bin"
        a = self.asset(dest, b"old" * 10, b"new" * 20)
        checkout_delta(self.deps.services, "bilibili", "global", self.ctx([a["src"]]), self.ctx([a["dst"]]))
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), b"new" * 20)
        patch = self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")
        self.assertFalse(patch.exists())

    def test_pak_index_footer_transplant_uses_small_tail(self):
        dest = "Client/Content/HD/indexed.pak"
        index_offset = 200_000
        src_index = b"S" * 128
        dst_index = b"T" * 128
        magic = struct.pack("<I", 0x5A6F12E1)

        def footer(index):
            return magic + struct.pack("<Iqq", 12, index_offset, len(index)) + b"\0" * 160

        source = b"A" * index_offset + src_index + footer(src_index)
        target = b"A" * index_offset + dst_index + footer(dst_index)
        item = self.asset(dest, source, target)
        src_ctx, dst_ctx = self.ctx([item["src"]]), self.ctx([item["dst"]])
        self.assertIsNone(checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx))
        self.assertEqual((self.deps.game_folder / dest).read_bytes(), target)
        patch = self.deps.diff_cache_dir / "delta" / "bilibili-global" / (dest + ".patch")
        self.assertLess(patch.stat().st_size, 4096)

    def test_only_src_is_isolated(self):
        keep = self.asset("Client/keep.bin", b"same", b"same")
        old = self.deps.game_folder / "Client/old.bin"
        old.write_bytes(b"old")
        src_ctx = self.ctx([keep["src"], {"dest": "Client/old.bin", "size": 3, "md5": md5(b"old")}])
        dst_ctx = self.ctx([keep["dst"]])
        self.assertIsNone(checkout_delta(self.deps.services, "bilibili", "global", src_ctx, dst_ctx, cache_mode="full"))
        self.assertFalse(old.exists())
        self.assertEqual((self.deps.game_folder / "Client/keep.bin").read_bytes(), b"same")

        # 反向切回时，源服独有文件应已进入完整缓存，不再下载。
        self.server.payloads.clear()
        self.deps.downloads = 0
        self.assertIsNone(checkout_delta(self.deps.services, "global", "bilibili", dst_ctx, src_ctx, cache_mode="full"))
        self.assertEqual(old.read_bytes(), b"old")
        self.assertEqual(self.deps.downloads, 0)


if __name__ == "__main__":
    unittest.main()
