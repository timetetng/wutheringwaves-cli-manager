"""apply 成功后按大版本变化重置差异缓存的挂接点。"""

import unittest
from unittest.mock import patch

from ww_manager.core import WGameManager


class ApplyCacheResetTests(unittest.TestCase):
    def test_success_uses_current_common_version(self):
        manager = WGameManager.__new__(WGameManager)
        with (
            patch.object(manager, "resource_pack_version", return_value="4.0.0"),
            patch("ww_manager.core.incremental_cmd.apply_incremental", return_value=True),
            patch("ww_manager.core.checkout_api.reset_stale_diff_cache", return_value=True) as reset,
        ):
            self.assertTrue(manager.apply_incremental())
        reset.assert_called_once_with(manager, "4.0.0")

    def test_missing_common_version_passes_none_to_helper(self):
        manager = WGameManager.__new__(WGameManager)
        with (
            patch.object(manager, "resource_pack_version", return_value=None),
            patch("ww_manager.core.incremental_cmd.apply_incremental", return_value=True),
            patch("ww_manager.core.checkout_api.reset_stale_diff_cache", return_value=False) as reset,
        ):
            self.assertTrue(manager.apply_incremental())
        reset.assert_called_once_with(manager, None)

    def test_failure_does_not_touch_cache(self):
        manager = WGameManager.__new__(WGameManager)
        with (
            patch("ww_manager.core.incremental_cmd.apply_incremental", return_value=False),
            patch("ww_manager.core.checkout_api.reset_stale_diff_cache") as reset,
        ):
            self.assertFalse(manager.apply_incremental())
        reset.assert_not_called()


if __name__ == "__main__":
    unittest.main()
