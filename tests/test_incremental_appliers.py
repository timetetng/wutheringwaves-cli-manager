"""补丁应用器的环境判断、本地发现与下载流程。

下载路径用 stream_to_file / request_bytes 打桩，不访问真实网络。
"""

import hashlib
import os
import platform
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.base.errors import IncrementalError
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

    def test_access_error_is_logged_and_ignored(self):
        candidate = self.cache / appliers.KRPATCH_BIN_NAME
        candidate.write_text("", encoding="utf-8")
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(appliers.shutil, "which", return_value=None),
            patch.object(appliers.os, "access", side_effect=OSError("denied")),
            self.assertLogs("WW_Manager", level="DEBUG"),
        ):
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


class HpatchzDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)

    def test_existing_hpatchz_is_reused(self):
        target = self.cache / "hpatchz.exe"
        target.write_bytes(b"MZ")
        with patch.object(appliers, "stream_to_file") as download:
            self.assertEqual(appliers.get_hpatchz_path(self.cache), target)
        download.assert_not_called()

    def test_missing_hpatchz_is_downloaded(self):
        def fake_download(url, dest):
            self.assertIn(appliers.HPATCHZ_VERSION, url)
            dest.write_bytes(b"MZ")

        with patch.object(appliers, "stream_to_file", side_effect=fake_download) as download:
            target = appliers.get_hpatchz_path(self.cache)
        self.assertEqual(target, self.cache / "hpatchz.exe")
        self.assertEqual(target.read_bytes(), b"MZ")
        download.assert_called_once()

    def test_failed_hpatchz_download_removes_partial_file(self):
        def fail_download(url, dest):
            dest.write_bytes(b"partial")
            raise OSError("network")

        with patch.object(appliers, "stream_to_file", side_effect=fail_download):
            with self.assertRaises(IncrementalError):
                appliers.get_hpatchz_path(self.cache)
        self.assertFalse((self.cache / "hpatchz.exe").exists())

    def test_failed_hpatchz_download_without_partial_file(self):
        with patch.object(appliers, "stream_to_file", side_effect=OSError("network")):
            with self.assertRaises(IncrementalError):
                appliers.get_hpatchz_path(self.cache)
        self.assertFalse((self.cache / "hpatchz.exe").exists())


class KrpatchDownloadTests(unittest.TestCase):
    PAYLOAD = b"krpatch-binary"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = Path(self.tmp.name)
        self.sha = hashlib.sha256(self.PAYLOAD).hexdigest()

    def _download(self, url, dest, hasher=None):
        dest.write_bytes(self.PAYLOAD)
        if hasher is not None:
            hasher.update(self.PAYLOAD)

    def test_downloads_and_verifies_sha256(self):
        with (
            patch.object(appliers, "find_cached_krpatch", return_value=None),
            patch.object(appliers, "_krpatch_supported", return_value=True),
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers, "stream_to_file", side_effect=self._download) as download,
            patch.object(appliers, "request_bytes", return_value=f"{self.sha}  krpatch-linux-x86_64\n".encode()),
        ):
            target = appliers.get_krpatch_path(self.cache)
        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target, self.cache / appliers.KRPATCH_BIN_NAME)
        self.assertEqual(target.read_bytes(), self.PAYLOAD)
        record = (self.cache / appliers.KRPATCH_RECORD).read_text(encoding="utf-8").strip()
        self.assertEqual(record, appliers.KRPATCH_VERSION)
        self.assertTrue(download.call_args.kwargs["hasher"])

    def test_sha256_mismatch_leaves_no_binary_or_record(self):
        with (
            patch.object(appliers, "find_cached_krpatch", return_value=None),
            patch.object(appliers, "_krpatch_supported", return_value=True),
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers, "stream_to_file", side_effect=self._download),
            patch.object(appliers, "request_bytes", return_value=b"0" * 64 + b"  file\n"),
            self.assertLogs("WW_Manager", level="WARNING") as logs,
        ):
            self.assertIsNone(appliers.get_krpatch_path(self.cache))
        self.assertFalse((self.cache / appliers.KRPATCH_BIN_NAME).exists())
        self.assertFalse((self.cache / f"{appliers.KRPATCH_BIN_NAME}.download").exists())
        self.assertFalse((self.cache / appliers.KRPATCH_RECORD).exists())
        self.assertTrue(any("sha256" in line for line in logs.output))

    def test_failed_update_keeps_existing_cached_version(self):
        cached = self.cache / appliers.KRPATCH_BIN_NAME
        cached.write_bytes(b"old-binary")
        cached.chmod(0o755)
        (self.cache / appliers.KRPATCH_RECORD).write_text("krpatch-v0.1.0\n", encoding="utf-8")

        with (
            patch.object(appliers, "find_cached_krpatch", return_value=cached),
            patch.object(appliers, "_krpatch_supported", return_value=True),
            patch.object(platform, "system", return_value="Linux"),
            patch.object(appliers, "stream_to_file", side_effect=OSError("network")),
            self.assertLogs("WW_Manager", level="WARNING") as logs,
        ):
            self.assertEqual(appliers.get_krpatch_path(self.cache), cached)
        self.assertEqual(cached.read_bytes(), b"old-binary")
        self.assertTrue(any("继续使用已有版本" in line for line in logs.output))


class LegacyLabelTests(unittest.TestCase):
    def test_label_by_platform(self):
        with patch.object(platform, "system", return_value="Windows"):
            self.assertEqual(appliers._legacy_applier_label(), "hpatchz.exe")
        with patch.object(platform, "system", return_value="Linux"):
            self.assertEqual(appliers._legacy_applier_label(), "wine + hpatchz.exe")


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
