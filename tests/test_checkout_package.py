"""checkout 包对装配层的公开边界。"""

import unittest

import ww_manager.commands.checkout as checkout_package
from ww_manager.commands.checkout import api


class CheckoutPackageBoundaryTests(unittest.TestCase):
    def test_package_does_not_export_private_names(self):
        self.assertFalse(any(name.startswith("_") for name in checkout_package.__all__))

    def test_public_api_exposes_core_seams(self):
        for name in (
            "checkout",
            "detect_current_server",
            "fetch_server_context",
            "checkout_via_cache",
            "load_cache_manifest",
            "save_cache_manifest",
            "reset_diff_cache",
            "server_cache_path",
            "safe_md5",
            "backup_src_to_cache",
            "isolate_src_only",
            "download_diff_dst",
        ):
            self.assertTrue(callable(getattr(api, name)), name)


if __name__ == "__main__":
    unittest.main()
