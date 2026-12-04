"""增量命令的编排分支：有计划走计划、没计划只允许 HD 走老引擎、失败不留版本记录。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.commands import incremental as commands


def make_deps(tier="hd") -> Mock:
    deps = Mock()
    deps.game_folder = Path("/tmp/game")
    deps.server_type = "cn"
    deps.launcher_info = {"version": "3.0.1"}
    deps.cdn_node = "https://cdn.example"
    deps.current_resource_tier.return_value = tier
    deps._managed_path.side_effect = lambda name: Path("/tmp/game/.ww_manager") / name
    return deps


class DownloadTests(unittest.TestCase):
    def test_download_delegates_to_plan_based_updater(self):
        deps = make_deps()
        with patch.object(commands, "ResourceUpdater") as updater:
            updater.return_value.download.return_value = True
            self.assertTrue(commands.download_incremental(deps, "https://cfg", force_space=True))
        updater.return_value.download.assert_called_once_with("https://cfg", force_space=True)


class ApplyTests(unittest.TestCase):
    def test_pending_plan_is_applied(self):
        deps = make_deps()
        with patch.object(commands, "ResourceUpdater") as updater:
            updater.return_value.has_pending_plan.return_value = True
            updater.return_value.apply.return_value = True
            self.assertTrue(commands.apply_incremental(deps))
        updater.return_value.apply.assert_called_once_with(force_space=False)

    def test_non_hd_without_plan_is_refused(self):
        """其它档位的差分格式还没确认，不能猜。"""
        deps = make_deps(tier="uhd")
        with patch.object(commands, "ResourceUpdater") as updater:
            updater.return_value.has_pending_plan.return_value = False
            with self.assertRaises(ConfigError):
                commands.apply_incremental(deps)

    def test_hd_falls_back_to_legacy_engine_and_records_version(self):
        deps = make_deps()
        with (
            patch.object(commands, "ResourceUpdater") as updater,
            patch.object(commands, "IncrementalManager") as legacy,
        ):
            updater.return_value.has_pending_plan.return_value = False
            legacy.return_value.apply_incremental.return_value = True
            legacy.return_value.get_current_version.return_value = "3.1.0"
            self.assertTrue(commands.apply_incremental(deps, force_space=True))
        legacy.assert_called_once()
        self.assertEqual(legacy.call_args.kwargs["force_space"], True)
        recorded = [c.args[0] for c in deps._record_resource_pack.call_args_list]
        self.assertEqual(recorded, ["common", "hd"])

    def test_legacy_failure_is_swallowed_and_reported(self):
        deps = make_deps()
        with (
            patch.object(commands, "ResourceUpdater") as updater,
            patch.object(commands, "IncrementalManager") as legacy,
        ):
            updater.return_value.has_pending_plan.return_value = False
            legacy.return_value.apply_incremental.side_effect = IncrementalError("解压失败")
            with self.assertLogs("WW_Manager", level="ERROR"):
                self.assertFalse(commands.apply_incremental(deps))
        deps._record_resource_pack.assert_not_called()

    def test_missing_version_does_not_record_anything(self):
        deps = make_deps()
        with (
            patch.object(commands, "ResourceUpdater") as updater,
            patch.object(commands, "IncrementalManager") as legacy,
        ):
            updater.return_value.has_pending_plan.return_value = False
            legacy.return_value.apply_incremental.return_value = True
            legacy.return_value.get_current_version.return_value = None
            self.assertTrue(commands.apply_incremental(deps))
        deps._record_resource_pack.assert_not_called()


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.managed = Path(self.tmp.name)
        self.deps = make_deps()
        self.deps._managed_path.side_effect = lambda name: self.managed / name

    def test_pending_plan_wins(self):
        with patch.object(commands, "ResourceUpdater") as updater:
            updater.return_value.has_pending_plan.return_value = True
            updater.return_value.verify.return_value = True
            self.assertTrue(commands.verify_new_version(self.deps, force_space=True))
        updater.return_value.verify.assert_called_once_with(force_space=True)

    def test_history_file_also_selects_plan_based_verify(self):
        history = self.managed / commands.HISTORY
        history.parent.mkdir(parents=True)
        history.write_text("{}", encoding="utf-8")
        with patch.object(commands, "ResourceUpdater") as updater:
            updater.return_value.has_pending_plan.return_value = False
            updater.return_value.verify.return_value = True
            self.assertTrue(commands.verify_new_version(self.deps))

    def test_other_tier_without_record_is_refused(self):
        self.deps.current_resource_tier.return_value = "sd"
        with patch.object(commands, "ResourceUpdater") as updater:
            updater.return_value.has_pending_plan.return_value = False
            with self.assertRaises(ConfigError):
                commands.verify_new_version(self.deps)

    def test_hd_without_record_uses_legacy_verify(self):
        with (
            patch.object(commands, "ResourceUpdater") as updater,
            patch.object(commands, "IncrementalManager") as legacy,
        ):
            updater.return_value.has_pending_plan.return_value = False
            legacy.return_value.verify_new_version.return_value = True
            self.assertTrue(commands.verify_new_version(self.deps))

    def test_legacy_verify_failure_is_reported(self):
        with (
            patch.object(commands, "ResourceUpdater") as updater,
            patch.object(commands, "IncrementalManager") as legacy,
        ):
            updater.return_value.has_pending_plan.return_value = False
            legacy.return_value.verify_new_version.side_effect = IncrementalError("清单不可用")
            with self.assertLogs("WW_Manager", level="ERROR"):
                self.assertFalse(commands.verify_new_version(self.deps))


if __name__ == "__main__":
    unittest.main()
