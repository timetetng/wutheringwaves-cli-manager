"""ww update 的三条升级路线与源码仓库识别（全部离线，subprocess 打桩）。"""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ww_manager.commands import update


def _called_error(cmd="git"):
    return subprocess.CalledProcessError(1, cmd)


class RepoDetectionTests(unittest.TestCase):
    def test_repo_is_recognised_by_remote_slug(self):
        done = subprocess.CompletedProcess([], 0, stdout="git@github.com:x/wutheringwaves-cli-manager.git\n")
        with patch.object(update.subprocess, "run", return_value=done):
            self.assertTrue(update.is_ww_manager_repo(Path("/tmp/x")))

    def test_other_repo_is_rejected(self):
        done = subprocess.CompletedProcess([], 0, stdout="git@github.com:x/other-project.git\n")
        with patch.object(update.subprocess, "run", return_value=done):
            self.assertFalse(update.is_ww_manager_repo(Path("/tmp/x")))

    def test_repo_name_substring_is_not_enough(self):
        done = subprocess.CompletedProcess([], 0, stdout="git@github.com:x/wutheringwaves-cli-manager-docs.git\n")
        with patch.object(update.subprocess, "run", return_value=done):
            self.assertFalse(update.is_ww_manager_repo(Path("/tmp/x")))

    def test_https_remote_with_suffix_is_recognised(self):
        done = subprocess.CompletedProcess([], 0, stdout="https://github.com/x/wutheringwaves-cli-manager.git\n")
        with patch.object(update.subprocess, "run", return_value=done):
            self.assertTrue(update.is_ww_manager_repo(Path("/tmp/x")))

    def test_failed_git_call_is_rejected(self):
        done = subprocess.CompletedProcess([], 2, stdout="", stderr="not a git repository")
        with patch.object(update.subprocess, "run", return_value=done):
            self.assertFalse(update.is_ww_manager_repo(Path("/tmp/x")))

    def test_git_failure_is_not_an_error(self):
        with patch.object(update.subprocess, "run", side_effect=OSError("no git")):
            self.assertFalse(update.is_ww_manager_repo(Path("/tmp/x")))

    def test_source_repo_prefers_cwd_then_install_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            with (
                patch("pathlib.Path.cwd", return_value=root),
                patch.object(update, "is_ww_manager_repo", return_value=True),
            ):
                self.assertEqual(update.find_source_repo(), root)

    def test_no_source_repo_returns_none(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("pathlib.Path.cwd", return_value=Path(tmp)),
            patch.object(update, "is_ww_manager_repo", return_value=False),
        ):
            self.assertIsNone(update.find_source_repo())


class UpdatePathsTests(unittest.TestCase):
    def test_source_update_runs_pull_then_uv_install(self):
        ok = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch.object(update.subprocess, "run", return_value=ok) as run:
            self.assertTrue(update.update_source(Path("/tmp/repo")))
        self.assertEqual(
            [c.args[0] for c in run.call_args_list],
            [
                ["git", "-C", "/tmp/repo", "status", "--porcelain", "--untracked-files=no"],
                ["git", "-C", "/tmp/repo", "pull", "--ff-only"],
                ["uv", "tool", "install", "/tmp/repo", "--force"],
            ],
        )

    def test_source_update_refuses_dirty_tracked_worktree(self):
        dirty = subprocess.CompletedProcess([], 0, stdout=" M src/a.py\n", stderr="")
        with (
            patch.object(update.subprocess, "run", return_value=dirty) as run,
            self.assertLogs("WW_Manager", level="ERROR") as logs,
        ):
            self.assertFalse(update.update_source(Path("/tmp/repo")))
        self.assertEqual(run.call_count, 1)
        self.assertTrue(any("未提交改动" in line for line in logs.output))

    def test_source_update_failure_is_reported(self):
        failed = subprocess.CompletedProcess([], 1, stdout="", stderr="diverged")
        with (
            patch.object(update.subprocess, "run", side_effect=[subprocess.CompletedProcess([], 0, stdout=""), failed]),
            self.assertLogs("WW_Manager", level="ERROR") as logs,
        ):
            self.assertFalse(update.update_source(Path("/tmp/repo")))
        self.assertTrue(any("diverged" in line for line in logs.output))

    def test_source_update_timeout_is_reported(self):
        with (
            patch.object(update.subprocess, "run", side_effect=subprocess.TimeoutExpired(["git"], 10)),
            self.assertLogs("WW_Manager", level="ERROR") as logs,
        ):
            self.assertFalse(update.update_source(Path("/tmp/repo")))
        self.assertTrue(any("超时" in line for line in logs.output))

    def test_aur_without_yay_says_manual(self):
        with patch.object(update.shutil, "which", return_value=None):
            self.assertIsNone(update.update_aur())

    def test_aur_update_with_yay(self):
        with (
            patch.object(update.shutil, "which", return_value="/usr/bin/yay"),
            patch.object(update.subprocess, "run") as run,
        ):
            self.assertTrue(update.update_aur())
        self.assertIn("-Sy", run.call_args.args[0])
        self.assertTrue(run.call_args.kwargs.get("capture_output"))
        self.assertEqual(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_aur_failure_is_reported(self):
        with (
            patch.object(update.shutil, "which", return_value="/usr/bin/yay"),
            patch.object(update.subprocess, "run", side_effect=_called_error("yay")),
            self.assertLogs("WW_Manager", level="ERROR"),
        ):
            self.assertFalse(update.update_aur())

    def test_uv_tool_without_uv_says_unknown_environment(self):
        with patch.object(update.shutil, "which", return_value=None):
            self.assertIsNone(update.update_uv_tool())

    def test_uv_tool_upgrade(self):
        with (
            patch.object(update.shutil, "which", return_value="/usr/bin/uv"),
            patch.object(update.subprocess, "run") as run,
        ):
            self.assertTrue(update.update_uv_tool())
        self.assertEqual(run.call_args.args[0], ["uv", "tool", "upgrade", "ww-manager"])
        self.assertTrue(run.call_args.kwargs.get("capture_output"))
        self.assertEqual(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_uv_tool_failure_is_reported(self):
        with (
            patch.object(update.shutil, "which", return_value="/usr/bin/uv"),
            patch.object(update.subprocess, "run", side_effect=_called_error("uv")),
            self.assertLogs("WW_Manager", level="ERROR"),
        ):
            self.assertFalse(update.update_uv_tool())


class AurOwnershipTests(unittest.TestCase):
    def test_no_pacman_means_not_aur(self):
        with patch.object(update.shutil, "which", return_value=None):
            self.assertFalse(update.installed_by_aur())

    def test_pacman_query_hit(self):
        done = subprocess.CompletedProcess([], 0, stdout="ww-manager\n")
        with (
            patch.object(update.shutil, "which", return_value="/usr/bin/pacman"),
            patch.object(update.subprocess, "run", return_value=done),
        ):
            self.assertTrue(update.installed_by_aur())

    def test_pacman_query_miss(self):
        done = subprocess.CompletedProcess([], 1, stdout="")
        with (
            patch.object(update.shutil, "which", return_value="/usr/bin/pacman"),
            patch.object(update.subprocess, "run", return_value=done),
        ):
            self.assertFalse(update.installed_by_aur())


if __name__ == "__main__":
    unittest.main()
