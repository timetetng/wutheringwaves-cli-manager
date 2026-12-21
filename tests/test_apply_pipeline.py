"""增量应用的编排链路：prepare_apply → apply_into → 迁移 → 登记版本。

这里跑的是整条 apply 流程，只有补丁器是假的（一个遵守 krpatch 命令行约定
的 Python 脚本），所以不联网、不需要真实 krpdiff，但每一步都真的写文件：
krpatch 调用、staging 缓存、覆盖游戏文件、删除废弃补丁、版本登记、清理下载目录。

与 tests/test_krpatch.py 的分工：那边逐条打 _apply_single_group 的失败分支
（超时、md5 不符、源文件缺失），这边看的是「整段流程能不能把一次更新做完」。
"""

import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rich.console import Console
from rich.progress import Progress

from ww_manager.base.download import DownloadSession, default_session
from ww_manager.base.errors import IncrementalError
from ww_manager.base.paths import INDEX_FILE, LAUNCHER_CONFIG, VERSION_INFO
from ww_manager.incremental import _resource_rel_path
from ww_manager.incremental.engine import IncrementalManager
from ww_manager.incremental.run import ApplyStats
from ww_manager.incremental.scheduler import StagingPipeline

PATCH_NAME = "3.7.0_3.8.0_group_7_1720000000000.krpdiff"
SRC = "Client/Content/HD/data.pak"  # 完整资源（补丁的输入）
COMPLETE = "Client/Content/HD/extra.pak"  # indexFile 里随包下发的完整资源
DST = "Client/Saved/Resources/3.8.0/Option_Pack_HD/Base/data.pak"  # 补丁输出
OLD = "Client/Content/HD/obsolete.pak"  # deleteFiles 里列出的废弃文件

FAKE_KRPATCH = """#!{python}
import json, sys
from pathlib import Path

argv = sys.argv[1:]
assert argv and argv[0] == "apply", argv
opts, patches, i = {{}}, [], 1
while i < len(argv):
    if argv[i] in ("--old-root", "--out-root", "--expect", "--json", "--workers", "--cache-mb"):
        opts[argv[i]] = argv[i + 1]
        i += 2
    else:
        patches.append(argv[i])
        i += 1
out_root = Path(opts["--out-root"])
files = []
for line in Path(opts["--expect"]).read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    path, size, md5 = line.split("\\t")
    body = ("new:" + path).encode()
    target = out_root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(body)
    files.append({{"path": path, "size": len(body), "md5": md5,
                  "expected_size": int(size), "expected_md5": md5, "matched": True}})
result = {{"ok": True, "workers": 1, "cache_mb": 8, "verify": True, "expect_checked": True, "total_secs": 0.01,
         "groups": [{{"group": "group_7", "patch": patches[0] if patches else "", "ok": True, "status": "ok",
                     "old_size": 0, "new_size": 1, "secs": 0.01, "mismatch": [], "expect_missing": [],
                     "files": files}}]}}
Path(opts["--json"]).write_text(json.dumps(result), encoding="utf-8")
sys.exit(0)
"""


def payload_for(path: str) -> bytes:
    return ("new:" + path).encode()


def item(dest: str, payload: bytes) -> dict:
    return {"dest": dest, "size": len(payload), "md5": hashlib.md5(payload, usedforsecurity=False).hexdigest()}


def quiet_progress() -> Progress:
    return Progress(console=Console(file=io.StringIO()), transient=True)


class ApplyPipelineTests(unittest.TestCase):
    """一条完整的更新：一个补丁组 + 一个完整资源 + 一个待删除文件。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-apply-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.game = self.root / "game"
        self.game.mkdir()

        self.manager = IncrementalManager(self.game, "cn", {}, "http://127.0.0.1:1/")
        self.download_dir = self.manager.download_dir

        # 游戏现状：源文件在位，废弃文件待删，启动器记着旧版本。
        src_path = self.game / _resource_rel_path(SRC)
        src_path.parent.mkdir(parents=True, exist_ok=True)
        src_path.write_bytes(b"old-release")
        obsolete = self.game / _resource_rel_path(OLD)
        obsolete.write_bytes(b"stale")
        (self.game / LAUNCHER_CONFIG).write_text(json.dumps({"version": "3.7.0", "appId": "1"}), encoding="utf-8")

        # 下载阶段留下的东西：krpdiff、索引、版本信息、完整资源缓存。
        patch_path = self.download_dir / _resource_rel_path(PATCH_NAME)
        patch_path.parent.mkdir(parents=True, exist_ok=True)
        patch_path.write_bytes(b"krpdiff-bytes")
        complete_staged = self.manager._get_staged_complete_path(self.download_dir, COMPLETE)
        complete_staged.parent.mkdir(parents=True, exist_ok=True)
        complete_staged.write_bytes(b"complete-bytes")

        self.index = {
            "resource": [item(COMPLETE, b"complete-bytes")],
            "groupInfos": [
                {
                    "dest": PATCH_NAME,
                    "srcFiles": [item(SRC, b"old-release")],
                    "dstFiles": [item(DST, payload_for(DST))],
                }
            ],
            "deleteFiles": [OLD],
        }
        (self.download_dir / INDEX_FILE).write_text(json.dumps(self.index), encoding="utf-8")
        (self.download_dir / VERSION_INFO).write_text(
            json.dumps({"server": "cn", "from_version": "3.7.0", "to_version": "3.8.0"}), encoding="utf-8"
        )

        self.fake = self.root / "krpatch"
        self.fake.write_text(FAKE_KRPATCH.format(python=sys.executable), encoding="utf-8")
        self.fake.chmod(0o755)
        patcher = patch("ww_manager.incremental.engine.get_krpatch_path", return_value=self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        reporter = patch("ww_manager.incremental.engine.report_apply")
        self.report_apply = reporter.start()
        self.addCleanup(reporter.stop)

    # --- 整条链路 ---

    def apply(self, stats=None, label=None) -> bool:
        progress = quiet_progress()
        with progress:
            return self.manager.apply_into(progress, stats or ApplyStats(), label)

    def test_full_update_reaches_the_game_directory(self):
        stats = ApplyStats()
        self.assertTrue(self.apply(stats))

        self.assertEqual((self.game / _resource_rel_path(DST)).read_bytes(), payload_for(DST))
        self.assertEqual((self.game / _resource_rel_path(COMPLETE)).read_bytes(), b"complete-bytes")
        self.assertEqual(stats.moved, 2)
        self.assertEqual(stats.reused, 0)
        self.assertEqual(stats.failed, 0)

    def test_full_update_registers_new_version_and_cleans_up(self):
        self.assertTrue(self.apply())
        launcher = json.loads((self.game / LAUNCHER_CONFIG).read_text(encoding="utf-8"))
        self.assertEqual(launcher["version"], "3.8.0")
        self.assertEqual(launcher["appId"], "1", "版本登记不改动其它字段")
        self.assertFalse(self.download_dir.exists(), "完成后应清掉下载目录")
        self.assertTrue((self.manager.cache_dir / INDEX_FILE).exists(), "索引留在缓存里供 verify 使用")

    def test_update_removes_obsolete_files(self):
        self.assertTrue(self.apply())
        self.assertFalse((self.game / _resource_rel_path(OLD)).exists())

    def test_already_applied_files_are_reused_not_rewritten(self):
        game_dst = self.game / _resource_rel_path(DST)
        game_dst.parent.mkdir(parents=True, exist_ok=True)
        game_dst.write_bytes(payload_for(DST))
        self.manager._get_staged_patch_path(self.download_dir, DST).unlink(missing_ok=True)

        stats = ApplyStats()
        self.assertTrue(self.apply(stats))
        self.assertEqual(stats.reused, 1)
        self.assertEqual(game_dst.read_bytes(), payload_for(DST))

    def test_label_is_recorded_in_stats(self):
        stats = ApplyStats()
        self.assertTrue(self.apply(stats, label="hd"))
        self.assertEqual(stats.packs, ["hd"])

    def test_apply_reuses_premerged_staging_without_merge_jobs(self):
        staged = self.manager._get_staged_patch_path(self.download_dir, DST)
        staged.parent.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(payload_for(DST))
        stats = ApplyStats()
        with (
            patch.object(
                self.manager,
                "configure_applier",
                side_effect=AssertionError("已预合并的差分组不应初始化补丁器"),
            ),
            patch.object(
                self.manager,
                "run_apply_jobs",
                side_effect=AssertionError("已预合并的差分组不应调度合并线程池"),
            ),
        ):
            self.assertTrue(self.apply(stats, label="hd"))
        self.assertEqual(stats.premerged, 1)
        self.assertEqual(stats.groups, 0)
        self.assertEqual(stats.packs, ["hd"])
        self.assertEqual((self.game / _resource_rel_path(DST)).read_bytes(), payload_for(DST))
        self.assertEqual((self.game / _resource_rel_path(COMPLETE)).read_bytes(), b"complete-bytes")

    def test_fallback_download_forwards_pipeline_session(self):
        self.manager.prepare_apply()
        group = self.manager.get_group_infos()[0]
        (self.game / _resource_rel_path(SRC)).write_bytes(b"wrong")
        session = DownloadSession()

        with patch.object(self.manager, "_download_full_file_to_stage", return_value=False) as download:
            result = self.manager._apply_single_group(
                group,
                self.download_dir,
                lambda _msg: None,
                lambda _msg: None,
                lambda _msg: None,
                mutate_game=False,
                session=session,
            )

        self.assertEqual(result[1], "failed")
        self.assertIs(download.call_args.kwargs["session"], session)

    def test_download_and_verify_forwards_session(self):
        session = DownloadSession()
        dest = self.download_dir / "fallback.bin"
        with patch("ww_manager.incremental.engine.download_single_file", return_value=True) as download:
            self.assertTrue(
                self.manager._download_and_verify("http://example.invalid/file", dest, 1, None, session=session)
            )
        self.assertIs(download.call_args.kwargs["session"], session)

    def test_staging_pipeline_owns_cancellable_download_session(self):
        pipeline = StagingPipeline([])
        self.assertIsNot(pipeline.session, default_session)
        pipeline.cancel()
        self.assertTrue(pipeline.session.cancelled())
        pipeline.session.enter()
        self.assertTrue(pipeline.session.cancelled())
        pipeline.session.exit()

    def test_missing_output_fails_without_touching_the_game(self):
        # 让 krpatch 的产物被丢弃、staging 也没有可复用输出
        original = self.manager._get_staged_patch_path

        def lose_outputs(download_dir, dest):
            path = original(download_dir, dest)
            path.unlink(missing_ok=True)
            return path

        with patch.object(self.manager, "_get_staged_patch_path", side_effect=lose_outputs):
            self.assertFalse(self.apply())
        self.assertFalse((self.game / _resource_rel_path(DST)).exists())
        self.assertFalse((self.manager.cache_dir / INDEX_FILE).exists(), "失败不该登记版本")

    # --- prepare_apply 的前置检查 ---

    def test_prepare_requires_downloaded_pack(self):
        import shutil

        shutil.rmtree(self.download_dir)
        self.assertIsNone(self.manager.prepare_apply())

    def test_prepare_rejects_corrupt_version_info(self):
        (self.download_dir / VERSION_INFO).write_text("{oops", encoding="utf-8")
        self.assertIsNone(self.manager.prepare_apply())

    def test_prepare_rejects_server_mismatch(self):
        (self.download_dir / VERSION_INFO).write_text(
            json.dumps({"server": "global", "to_version": "3.8.0"}), encoding="utf-8"
        )
        self.assertIsNone(self.manager.prepare_apply())

    def test_prepare_requires_index_file(self):
        (self.download_dir / INDEX_FILE).unlink()
        self.assertIsNone(self.manager.prepare_apply())

    def test_prepare_rejects_corrupt_index(self):
        (self.download_dir / INDEX_FILE).write_text("{oops", encoding="utf-8")
        self.assertIsNone(self.manager.prepare_apply())

    def test_index_without_groups_yields_empty_plan(self):
        (self.download_dir / INDEX_FILE).write_text("[]", encoding="utf-8")
        self.assertEqual(self.manager.prepare_apply(), [])

    def test_prepare_raises_when_no_applier_is_usable(self):
        with (
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=None),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(False, "没有 wine")),
        ):
            with self.assertRaises(IncrementalError):
                self.manager.prepare_apply()

    def test_prepare_orders_groups_largest_first(self):
        small = {"dest": "3.7.0_3.8.0_group_1.krpdiff", "srcFiles": [], "dstFiles": [item(DST, b"x")]}
        big = {"dest": "3.7.0_3.8.0_group_2.krpdiff", "srcFiles": [], "dstFiles": [item(DST + ".big", b"y" * 4096)]}
        self.index["groupInfos"] = [small, big]
        (self.download_dir / INDEX_FILE).write_text(json.dumps(self.index), encoding="utf-8")
        groups = self.manager.prepare_apply() or []
        self.assertEqual([g["dest"] for g in groups], [big["dest"], small["dest"]])

    def test_prepare_resets_staging_state_between_runs(self):
        groups = self.manager.prepare_apply() or []
        self.manager.run.mark_staged_verified(DST)
        self.manager.prepare_apply()
        self.assertFalse(self.manager.run.is_staged_verified(DST), "上一次的校验记录不能带进下一次")
        self.assertTrue(groups)

    # --- 版本登记 ---

    def test_version_from_index_payload(self):
        self.manager._update_local_version({"to_version": "3.9.0"})
        self.assertEqual(json.loads((self.game / LAUNCHER_CONFIG).read_text())["version"], "3.9.0")

    def test_version_falls_back_to_patch_name(self):
        self.manager._update_local_version({"groupInfos": [{"dest": PATCH_NAME}]})
        self.assertEqual(json.loads((self.game / LAUNCHER_CONFIG).read_text())["version"], "3.8.0")

    def test_version_unknown_is_warned_not_written(self):
        with self.assertLogs("WW_Manager", level="WARNING"):
            self.manager._update_local_version({})
        self.assertEqual(json.loads((self.game / LAUNCHER_CONFIG).read_text())["version"], "3.7.0")

    def test_version_write_failure_is_logged(self):
        (self.game / LAUNCHER_CONFIG).write_text("{broken", encoding="utf-8")
        with self.assertLogs("WW_Manager", level="ERROR"):
            self.manager._update_local_version("3.9.0")

    # --- 迁移阶段的分支 ---

    def test_staged_complete_files_report_missing_cache(self):
        staged = self.manager._get_staged_complete_path(self.download_dir, COMPLETE)
        staged.unlink()
        self.manager._index_file = self.index
        with self.assertLogs("WW_Manager", level="ERROR"):
            self.assertFalse(
                self.manager._apply_staged_complete_files(
                    self.download_dir, progress=quiet_progress(), stats=ApplyStats()
                )
            )

    def test_staged_complete_files_skip_when_nothing_to_move(self):
        self.manager._index_file = {"resource": []}
        self.assertTrue(
            self.manager._apply_staged_complete_files(self.download_dir, progress=quiet_progress(), stats=ApplyStats())
        )

    def test_patch_output_for_complete_resource_is_not_migrated(self):
        # 同名 dest 以完整资源为准，patch 输出不应覆盖它
        group = {"dest": PATCH_NAME, "srcFiles": [], "dstFiles": [item(COMPLETE, b"complete-bytes")]}
        self.manager._index_file = {"resource": [item(COMPLETE, b"complete-bytes")], "groupInfos": [group]}
        self.assertTrue(
            self.manager._apply_staged_patch_files(self.download_dir, progress=quiet_progress(), stats=ApplyStats())
        )


class HpatchzPipelineTests(ApplyPipelineTests):
    """同一套流程换回退补丁器：没有 krpatch 的人走 wine + hpatchz，也必须能更新完。

    hpatchz 本体是个 .exe，要 wine；这里只把「跑子进程」这一段换成桩，
    其余（准备目录、缓存输出、迁移、登记版本）全跑真代码。
    """

    def setUp(self):
        super().setUp()
        binary = self.root / "hpatchz.exe"
        binary.write_bytes(b"MZ")
        for patcher in (
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=None),
            patch("ww_manager.incremental.engine.check_hpatchz_requirements", return_value=(True, "")),
            patch("ww_manager.incremental.engine.get_hpatchz_path", return_value=binary),
            patch.object(IncrementalManager, "_run_hpatchz", autospec=True, side_effect=self.fake_hpatchz),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_hpatchz(self, manager, krpdiff_path, output_dir, src_files, temp_olddir=None, **kwargs):
        index = json.loads((manager.download_dir / INDEX_FILE).read_text(encoding="utf-8"))
        for group in index["groupInfos"]:
            for dst in group["dstFiles"]:
                target = output_dir / _resource_rel_path(dst["dest"])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload_for(dst["dest"]))
        return True

    def test_applier_is_hpatchz(self):
        self.manager.prepare_apply()
        self.assertEqual(self.manager.run.applier, "hpatchz")


class HpatchzRunnerTests(unittest.TestCase):
    """_run_hpatchz 自己：命令拼装、超时、wine server 重试、退出码。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-hpatchz-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.game = self.root / "game"
        self.manager = IncrementalManager(self.game, "cn", {}, "http://127.0.0.1:1/")
        self.manager.run.hpatchz_path = self.root / "hpatchz.exe"
        self.manager.run.hpatchz_path.write_bytes(b"MZ")

        self.patch_file = self.root / "group.krpdiff"
        self.patch_file.write_bytes(b"krpdiff")
        self.output_dir = self.root / "out"
        self.output_dir.mkdir()

        src = self.game / _resource_rel_path(SRC)
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"old-release")
        self.src_files = [{"dest": SRC, "md5": "x"}]

        env = patch.dict("os.environ", {"WW_HPATCHZ_TIMEOUT": "1"})
        env.start()
        self.addCleanup(env.stop)
        sleeper = patch("ww_manager.incremental.engine.time.sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def run_hpatchz(self, **kwargs):
        messages: list[str] = []
        ok = self.manager._run_hpatchz(
            self.patch_file,
            self.output_dir,
            self.src_files,
            status_callback=messages.append,
            error_callback=messages.append,
            **kwargs,
        )
        return ok, messages

    def test_success_copies_sources_and_runs_wine(self):
        olddir = self.manager.cache_dir / "patch_temp" / "olddir_group"
        seen = {}

        def fake_run(cmd, **kwargs):
            # 源文件必须在 hpatchz 运行期间就位
            seen["copied"] = (olddir / _resource_rel_path(SRC)).read_bytes()
            return SimpleNamespace(returncode=0)

        with patch("ww_manager.incremental.engine.subprocess.run", side_effect=fake_run) as run:
            ok, messages = self.run_hpatchz()
        self.assertTrue(ok)
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "wine")
        self.assertEqual(cmd[1], str(self.manager.run.hpatchz_path))
        self.assertEqual(seen["copied"], b"old-release")
        # 自己建的临时源目录跑完就该清掉，不能留下 GB 级副本
        self.assertFalse(olddir.exists())
        self.assertIn("运行 hpatchz", messages)

    def test_failure_cleans_up_temp_source_dir(self):
        olddir = self.manager.cache_dir / "patch_temp" / "olddir_group"
        with patch("ww_manager.incremental.engine.subprocess.run") as run:
            run.return_value.returncode = 1
            ok, messages = self.run_hpatchz()
        self.assertFalse(ok)
        self.assertTrue(any("hpatchz 运行失败" in m for m in messages))
        self.assertFalse(olddir.exists())

    def test_windows_invokes_binary_directly(self):
        with (
            patch("ww_manager.incremental.engine.platform.system", return_value="Windows"),
            patch("ww_manager.incremental.engine.subprocess.run") as run,
        ):
            run.return_value.returncode = 0
            self.assertTrue(self.run_hpatchz()[0])
        self.assertEqual(run.call_args.args[0][0], str(self.manager.run.hpatchz_path))

    def test_timeout_is_reported_as_timeout(self):
        import subprocess

        expired = subprocess.TimeoutExpired(cmd=["wine"], timeout=1)
        with patch("ww_manager.incremental.engine.subprocess.run", side_effect=expired):
            ok, messages = self.run_hpatchz()
        self.assertFalse(ok)
        self.assertTrue(any("hpatchz 超时" in m for m in messages))

    def test_wine_server_hiccup_is_retried(self):
        import subprocess

        failed = subprocess.CompletedProcess(args=["wine"], returncode=1, stderr="cannot connect to it")
        ok_result = subprocess.CompletedProcess(args=["wine"], returncode=0, stderr="")
        with patch("ww_manager.incremental.engine.subprocess.run", side_effect=[failed, ok_result]) as run:
            ok, messages = self.run_hpatchz()
        self.assertTrue(ok)
        self.assertEqual(run.call_count, 2)
        self.assertTrue(any("重试" in m for m in messages))

    def test_other_failures_are_not_retried(self):
        import subprocess

        failed = subprocess.CompletedProcess(args=["wine"], returncode=2, stderr="坏补丁")
        with patch("ww_manager.incremental.engine.subprocess.run", return_value=failed) as run:
            ok, messages = self.run_hpatchz()
        self.assertFalse(ok)
        self.assertEqual(run.call_count, 1)
        self.assertTrue(any("hpatchz 运行失败: 坏补丁" in m for m in messages), messages)

    def test_unusable_temp_dir_is_reported(self):
        blocker = self.manager.cache_dir / "patch_temp" / "olddir_group"
        blocker.parent.mkdir(parents=True, exist_ok=True)
        blocker.write_bytes(b"not a directory")
        ok, messages = self.run_hpatchz()
        self.assertFalse(ok)
        self.assertTrue(any("无法准备 hpatchz 源文件目录" in m for m in messages), messages)

    def test_precreated_temp_dir_skips_copying(self):
        olddir = self.root / "premade"
        olddir.mkdir()
        with patch("ww_manager.incremental.engine.subprocess.run") as run:
            run.return_value.returncode = 0
            ok, _ = self.run_hpatchz(temp_olddir=olddir)
        self.assertTrue(ok)
        self.assertEqual(run.call_args.args[0][3], str(olddir.absolute()) + "/")
        self.assertFalse((olddir / _resource_rel_path(SRC)).exists())

    def test_errors_go_to_logger_without_callback(self):
        with patch("ww_manager.incremental.engine.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "失败"
            with self.assertLogs("WW_Manager", level="ERROR") as logs:
                self.assertFalse(self.manager._run_hpatchz(self.patch_file, self.output_dir, self.src_files))
        self.assertTrue(any("失败" in line for line in logs.output))


class ApplyWithoutPackageTests(unittest.TestCase):
    def test_apply_without_download_reports_failure_not_exception(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-apply-empty-")
        self.addCleanup(temporary.cleanup)
        manager = IncrementalManager(Path(temporary.name), "cn", {}, "http://127.0.0.1:1/")
        with patch("ww_manager.incremental.engine.report_apply"):
            self.assertFalse(manager.apply_incremental())


class StagingPipelineLogTests(unittest.TestCase):
    def test_prepare_logs_krpatch_and_packs_once(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-stage-log-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        game = root / "game"
        tool = game / ".ww_manager/cache/krpatch"
        pairs: list[tuple] = []
        for pack, tier in (("common", "SD"), ("sd", "SD")):
            download_dir = game / ".ww_manager/download/packs" / pack
            download_dir.mkdir(parents=True)
            (download_dir / VERSION_INFO).write_text(
                json.dumps({"server": "cn", "from_version": "3.7.0", "to_version": "3.8.0"}), encoding="utf-8"
            )
            index = {
                "resource": [],
                "groupInfos": [
                    {
                        "dest": f"{pack}.krpdiff",
                        "srcFiles": [item(SRC, b"old-release")],
                        "dstFiles": [item(f"Client/Content/{tier}/data.pak", b"new-data")],
                    }
                ],
            }
            (download_dir / INDEX_FILE).write_text(json.dumps(index), encoding="utf-8")
            manager = IncrementalManager(game, "cn", {}, "http://127.0.0.1:1/", pack_name=pack)
            manager._index_file = index
            pairs.append((manager, {"patch_jobs": [], "complete_jobs": []}))

        with (
            patch("ww_manager.incremental.engine.get_krpatch_path", return_value=tool),
            self.assertLogs("WW_Manager", level="INFO") as logs,
        ):
            StagingPipeline(pairs).prepare()

        text = "\n".join(logs.output)
        self.assertEqual(text.count("使用原生补丁器 krpatch"), 1)
        self.assertIn("使用原生补丁器 krpatch: .ww_manager/cache/krpatch", text)
        self.assertEqual(text.count("已启用预合并补丁"), 1)
        self.assertIn("已启用预合并补丁：common 1 组, sd 1 组", text)


if __name__ == "__main__":
    unittest.main()
