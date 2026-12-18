"""补丁应用器的环境判断与本地发现。

刻意不覆盖「真去下载 krpatch / hpatchz.exe」的路径：那些分支要联网、要
几十 MB 流量，跑一次测试就把 CI 变成下载器。这里只测能不能正确判断
「该用哪个」「本地已有哪个」「都没有时说什么」。
"""

import platform
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.incremental import appliers


class WineTests(unittest.TestCase):
    def test_windows_needs_no_wine(self):
        with patch.object(platform, "system", return_value="Windows"):
            self.assertTrue(appliers.check_wine_available())
            self.assertEqual(appliers.check_hpatchz_requirements(), (True, ""))

    def test_linux_without_wine_names_the_packages(self):
        with (
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers.shutil, "which", return_value=None),
        ):
            self.assertFalse(appliers.check_wine_available())
            ok, message = appliers.check_hpatchz_requirements()
        self.assertFalse(ok)
        self.assertIn("wine", message)
        self.assertIn("ww sync", message)

    def test_linux_with_wine_passes(self):
        with (
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers.shutil, "which", return_value="/usr/bin/wine"),
            self.assertLogs("WW_Manager", level="INFO"),
        ):
            self.assertTrue(appliers.check_wine_available())
            self.assertEqual(appliers.check_hpatchz_requirements(), (True, ""))


class NativeSupportTests(unittest.TestCase):
    def test_x86_64_linux_and_windows_are_supported(self):
        for system in ("Linux", "Windows"):
            for machine in ("x86_64", "AMD64"):
                with (
                    patch.object(platform, "system", return_value=system),
                    patch.object(platform, "machine", return_value=machine),
                ):
                    self.assertTrue(appliers._krpatch_supported(), (system, machine))

    def test_other_platforms_are_not_supported(self):
        cases = [("Darwin", "x86_64"), ("Linux", "aarch64"), ("Windows", "ARM64")]
        for system, machine in cases:
            with (
                patch.object(platform, "system", return_value=system),
                patch.object(platform, "machine", return_value=machine),
            ):
                self.assertFalse(appliers._krpatch_supported(), (system, machine))


class AssetNameTests(unittest.TestCase):
    def test_linux_asset(self):
        with patch.object(platform, "system", return_value="Linux"):
            self.assertEqual(appliers._krpatch_asset(), ("krpatch-linux-x86_64", "krpatch"))

    def test_windows_asset(self):
        with patch.object(platform, "system", return_value="Windows"):
            self.assertEqual(appliers._krpatch_asset(), ("krpatch-windows-x86_64.exe", "krpatch.exe"))


class FindCachedTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)

    def test_env_override_wins(self):
        override = self.cache / "custom-krpatch"
        override.write_text("", encoding="utf-8")
        with patch.dict("os.environ", {"WW_KRPATCH": str(override)}):
            self.assertEqual(appliers.find_cached_krpatch(self.cache), override)

    def test_broken_env_override_falls_through(self):
        with (
            patch.dict("os.environ", {"WW_KRPATCH": str(self.cache / "missing")}),
            patch.object(appliers.shutil, "which", return_value=None),
            self.assertLogs("WW_Manager", level="WARNING"),
        ):
            self.assertIsNone(appliers.find_cached_krpatch(self.cache))

    def test_path_binary_is_used(self):
        with (
            patch.dict("os.environ", {}, clear=True),
            patch.object(appliers.shutil, "which", return_value="/usr/local/bin/krpatch"),
        ):
            self.assertEqual(appliers.find_cached_krpatch(self.cache), Path("/usr/local/bin/krpatch"))

    def test_cache_file_must_be_executable(self):
        candidate = self.cache / appliers.KRPATCH_BIN_NAME
        candidate.write_text("", encoding="utf-8")
        candidate.chmod(0o644)
        with patch.dict("os.environ", {}, clear=True), patch.object(appliers.shutil, "which", return_value=None):
            self.assertIsNone(appliers.find_cached_krpatch(self.cache))
        candidate.chmod(0o755)
        self.assertEqual(appliers.find_cached_krpatch(self.cache), candidate)

    def test_nothing_available(self):
        with patch.dict("os.environ", {}, clear=True), patch.object(appliers.shutil, "which", return_value=None):
            self.assertIsNone(appliers.find_cached_krpatch(self.cache))


class KrpatchPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)

    def test_cached_version_with_matching_record_needs_no_network(self):
        binary = self.cache / appliers.KRPATCH_BIN_NAME
        binary.write_text("", encoding="utf-8")
        binary.chmod(0o755)
        (self.cache / appliers.KRPATCH_RECORD).write_text(appliers.KRPATCH_VERSION + "\n", encoding="utf-8")
        with patch.object(appliers, "stream_to_file") as download:
            self.assertEqual(appliers.get_krpatch_path(self.cache), binary)
        download.assert_not_called()

    def test_outside_binary_is_returned_as_is(self):
        """PATH 里找到的 krpatch 不受缓存版本记录约束。"""
        outside = self.cache / "elsewhere" / "krpatch"
        outside.parent.mkdir()
        outside.write_text("", encoding="utf-8")
        with patch.object(appliers, "find_cached_krpatch", return_value=outside):
            self.assertEqual(appliers.get_krpatch_path(self.cache), outside)

    def test_unsupported_platform_returns_cached_or_none(self):
        with (
            patch.object(appliers, "find_cached_krpatch", return_value=None),
            patch.object(appliers, "_krpatch_supported", return_value=False),
        ):
            self.assertIsNone(appliers.get_krpatch_path(self.cache))


class CheckApplierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)

    def test_native_patch_tool_is_enough(self):
        with patch.object(appliers, "find_cached_krpatch", return_value=Path("/usr/bin/krpatch")):
            self.assertEqual(appliers.check_patch_applier(self.cache), (True, ""))

    def test_wine_without_native_tool_is_enough(self):
        with (
            patch.object(appliers, "find_cached_krpatch", return_value=None),
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers.shutil, "which", return_value="/usr/bin/wine"),
        ):
            self.assertEqual(appliers.check_patch_applier(self.cache), (True, ""))

    def test_neither_available_explains_both_routes(self):
        with (
            patch.object(appliers, "find_cached_krpatch", return_value=None),
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers.shutil, "which", return_value=None),
        ):
            ok, message = appliers.check_patch_applier(self.cache)
        self.assertFalse(ok)
        self.assertIn("krpatch", message)
        self.assertIn("hpatchz", message)
        self.assertIn("ww sync", message)


if __name__ == "__main__":
    unittest.main()
