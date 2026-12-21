"""commands/checkout 的派发逻辑：差异缓存、全量同步、同服与非法目标。

真正的差异计算与下载无法脱机跑（要两服索引），但「选哪条路」是纯分支：
走错一次就是几小时的全量重新下载，或国际服套用了不适用的缓存。
"""

import unittest
from unittest.mock import MagicMock, patch

from ww_manager.base.errors import ConfigError, NetworkError
from ww_manager.commands.checkout import checkout


def make_deps(detected: str = "cn") -> MagicMock:
    deps = MagicMock()
    deps._detect_current_server.return_value = detected
    return deps


class CheckoutDispatchTests(unittest.TestCase):
    def test_invalid_target_server_is_rejected_before_any_work(self):
        deps = make_deps()
        with self.assertRaises(ConfigError):
            checkout(deps, "steam")
        deps._detect_current_server.assert_not_called()

    def test_same_server_does_nothing_but_refresh_config(self):
        deps = make_deps("cn")
        checkout(deps, "cn")
        deps.sync_files.assert_not_called()
        deps._checkout_via_cache.assert_not_called()
        deps._update_local_config.assert_called_once()
        deps.md5_cache.save.assert_called_once_with()

    def test_same_server_with_force_sync_runs_full_sync(self):
        deps = make_deps("cn")
        checkout(deps, "cn", force_sync=True)
        deps.sync_files.assert_called_once_with(force_check_md5=True, force_space=False)
        deps._update_local_config.assert_called_once()

    def test_cn_to_bilibili_uses_diff_cache(self):
        deps = make_deps("cn")
        checkout(deps, "bilibili")
        deps._checkout_via_cache.assert_called_once()
        deps.sync_files.assert_not_called()

    def test_force_sync_bypasses_diff_cache(self):
        deps = make_deps("cn")
        checkout(deps, "bilibili", force_sync=True, force_space=True)
        deps._checkout_via_cache.assert_not_called()
        deps.sync_files.assert_called_once_with(force_check_md5=True, force_space=True)
        deps._update_local_config.assert_called_once()

    @patch("ww_manager.commands.checkout.use_case.checkout_delta")
    def test_global_target_uses_delta_before_full_sync(self, delta):
        deps = make_deps("cn")
        checkout(deps, "global")
        delta.assert_called_once()
        deps._checkout_via_cache.assert_not_called()
        deps.sync_files.assert_not_called()
        deps.md5_cache.save.assert_called_once_with()

    @patch("ww_manager.commands.checkout.use_case.checkout_delta")
    def test_global_delta_resets_stale_cache_before_switch(self, delta):
        deps = make_deps("cn")
        deps._fetch_server_context.return_value = {
            "version": "4.0.0",
            "info": {},
            "cdn": "https://cdn.example/",
            "tier_ok": True,
        }
        deps._load_cache_manifest.return_value = {"major_minor": [3, 8]}
        deps._reset_diff_cache.side_effect = lambda: self.assertFalse(delta.called)

        checkout(deps, "global")

        delta.assert_called_once()
        deps._reset_diff_cache.assert_called_once()
        saved = deps._save_cache_manifest.call_args.args[0]
        self.assertEqual(saved["major_minor"], [4, 0])

    @patch("ww_manager.commands.checkout.use_case.checkout_delta")
    def test_global_delta_keeps_cache_when_major_matches(self, delta):
        deps = make_deps("cn")
        deps._fetch_server_context.return_value = {
            "version": "4.0.0",
            "info": {},
            "cdn": "https://cdn.example/",
            "tier_ok": True,
        }
        deps._load_cache_manifest.return_value = {"major_minor": [4, 0]}

        checkout(deps, "global")

        delta.assert_called_once()
        deps._reset_diff_cache.assert_not_called()

    @patch("ww_manager.commands.checkout.use_case.checkout_delta")
    def test_switching_away_from_global_uses_delta(self, delta):
        deps = make_deps("global")
        checkout(deps, "cn")
        delta.assert_called_once()
        deps._checkout_via_cache.assert_not_called()
        deps.sync_files.assert_not_called()

    @patch(
        "ww_manager.commands.checkout.use_case.checkout_delta",
        side_effect=NetworkError("cache apply aborted"),
    )
    def test_global_delta_failure_falls_back_to_full_sync(self, delta):
        deps = make_deps("cn")
        checkout(deps, "global")
        delta.assert_called_once()
        deps._checkout_via_cache.assert_not_called()
        deps.sync_files.assert_called_once_with(force_check_md5=True, force_space=False)

    def test_deps_are_rebound_to_target_server(self):
        deps = make_deps("cn")
        checkout(deps, "bilibili")
        self.assertEqual(deps.server_type, "bilibili")
        self.assertEqual(deps._launcher_info, deps._fetch_server_context.return_value["info"])
        self.assertEqual(deps._cdn_node, deps._fetch_server_context.return_value["cdn"])


if __name__ == "__main__":
    unittest.main()
