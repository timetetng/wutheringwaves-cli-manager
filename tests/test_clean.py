"""清理命令的路径守卫、分组规则与收尾逻辑；不访问网络，不动真实游戏目录。"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import lang_default  # noqa: F401  固定界面语言，须在导入 cli 之前
from typer.testing import CliRunner

from ww_manager.base import settings
from ww_manager.base.errors import ConfigError
from ww_manager.cli import app
from ww_manager.commands import clean, interactive
from ww_manager.core import WGameManager
from ww_manager.ui.menu import MenuOption


class CleanTargetTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-clean-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.tool = self.root / ".ww_manager"
        self.diff = self.tool / "diff_cache"

    def put(self, relative, content=b"x"):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_guarded_path_rejects_outside_and_unmanaged(self):
        outside = self.root.parent / "ww-clean-outside"
        for path in (
            outside,
            self.root,
            self.tool,
            self.tool / "state.json",
            self.root / "Client/Content/Paks/pakchunk0-WindowsNoEditor.pak",
        ):
            with self.subTest(path=str(path)):
                with self.assertRaises(ConfigError):
                    clean.guarded_path(self.root, path)

    def test_guarded_path_accepts_managed_paths(self):
        for relative in (
            ".ww_manager/diff_cache/global",
            ".ww_manager/diff_cache/delta/global-cn",
            ".ww_manager/download/packs",
            ".ww_manager/cache/packs",
            ".ww_manager/md5_cache.json",
            ".ww_manager/md5_cache_resource_hd.json",
            "Client/Content/HD",
        ):
            with self.subTest(relative=relative):
                self.assertEqual(
                    clean.guarded_path(self.root, self.root / relative),
                    (self.root / relative).resolve(),
                )

    def test_download_targets_include_shared_patch_tools(self):
        for name in ("krpatch", "krpatch.version", "hpatchz.exe"):
            self.put(f".ww_manager/cache/{name}", b"tool")
        self.put(".ww_manager/cache/packs/common/krpatch", b"old")

        targets = {target.key: target for target in clean.download_targets(self.root)}

        self.assertEqual(
            sorted(path.relative_to(self.root).as_posix() for path in targets["cache:tools"].paths),
            [
                ".ww_manager/cache/hpatchz.exe",
                ".ww_manager/cache/krpatch",
                ".ww_manager/cache/krpatch.version",
            ],
        )
        self.assertTrue(any("cache/packs" in path.as_posix() for path in targets["download:history"].paths))
        clean.remove_target(self.root, targets["cache:tools"])
        self.assertFalse((self.tool / "cache/krpatch").exists())
        self.assertFalse((self.tool / "cache/hpatchz.exe").exists())

    def test_server_targets_group_delta_by_side(self):
        for server in ("cn", "bilibili", "global"):
            self.put(f".ww_manager/diff_cache/{server}/Client/Content/Paks/a.pak")
        for pair in ("bilibili-global", "cn-global"):
            self.put(f".ww_manager/diff_cache/delta/{pair}/patch.bin")

        targets = {target.key: target for target in clean.server_targets(self.root)}

        self.assertEqual(set(targets), {"server:cn", "server:bilibili", "server:global"})
        self.assertEqual(
            [path.name for path in targets["server:global"].paths],
            ["global", "bilibili-global", "cn-global"],
        )
        self.assertEqual([path.name for path in targets["server:bilibili"].paths], ["bilibili", "bilibili-global"])
        self.assertEqual(targets["server:cn"].cleanup, clean.CLEANUP_DELTA)

    def test_active_server_is_marked_and_refused(self):
        self.put(".ww_manager/diff_cache/global/a.pak")
        self.put(".ww_manager/diff_cache/bilibili/a.pak")

        targets = {target.key: target for target in clean.server_targets(self.root, "global")}

        self.assertTrue(targets["server:global"].active)
        self.assertFalse(targets["server:bilibili"].active)
        with self.assertRaisesRegex(ConfigError, "请先 ww checkout"):
            clean.remove_target(self.root, targets["server:global"])
        self.assertTrue((self.diff / "global/a.pak").exists())
        clean.remove_target(self.root, targets["server:bilibili"])
        self.assertFalse((self.diff / "bilibili").exists())

    def test_render_summary_marks_active_server(self):
        self.put(".ww_manager/diff_cache/global/a.pak")
        self.put(".ww_manager/diff_cache/bilibili/a.pak")

        lines = clean.render_summary(self.root, [], "global")

        self.assertTrue(any("当前服务器，需先 ww checkout" in line for line in lines))

    def test_stale_active_cache_is_deletable(self):
        self.put(".ww_manager/diff_cache/manifest.json", json.dumps({"major_minor": [3, 8]}).encode())
        self.put("launcherDownloadConfig.json", json.dumps({"version": "4.0.0"}).encode())
        self.put(".ww_manager/diff_cache/bilibili/a.pak")
        self.put(".ww_manager/diff_cache/global/a.pak")

        targets = {target.key: target for target in clean.server_targets(self.root, "bilibili")}

        self.assertFalse(targets["server:bilibili"].active)
        self.assertEqual(targets["server:bilibili"].label, "哔哩哔哩服 · 3.8")
        clean.remove_target(self.root, targets["server:bilibili"])
        self.assertFalse((self.diff / "bilibili").exists())

    def test_current_version_active_cache_stays_protected(self):
        self.put(".ww_manager/diff_cache/manifest.json", json.dumps({"major_minor": [4, 0]}).encode())
        self.put("launcherDownloadConfig.json", json.dumps({"version": "4.0.0"}).encode())
        self.put(".ww_manager/diff_cache/bilibili/a.pak")
        self.put(".ww_manager/diff_cache/global/a.pak")

        targets = {target.key: target for target in clean.server_targets(self.root, "bilibili")}

        self.assertTrue(targets["server:bilibili"].active)
        self.assertEqual(targets["server:bilibili"].label, "哔哩哔哩服 · 4.0")
        with self.assertRaisesRegex(ConfigError, "请先 ww checkout"):
            clean.remove_target(self.root, targets["server:bilibili"])

    def test_single_stale_active_cache_is_offered_separately_from_uninstall(self):
        self.put(".ww_manager/diff_cache/manifest.json", json.dumps({"major_minor": [3, 8]}).encode())
        self.put("launcherDownloadConfig.json", json.dumps({"version": "4.0.0"}).encode())
        self.put(".ww_manager/diff_cache/bilibili/a.pak")
        self.put("Wuthering Waves.exe")

        targets = {target.key: target for target in clean.server_targets(self.root, "bilibili")}

        self.assertEqual(set(targets), {"server:bilibili", "uninstall:bilibili"})
        self.assertFalse(targets["server:bilibili"].active)
        self.assertEqual(targets["server:bilibili"].cleanup, clean.CLEANUP_DELTA)
        self.assertEqual(targets["server:bilibili"].label, "哔哩哔哩服 · 3.8")
        clean.remove_target(self.root, targets["server:bilibili"])
        self.assertFalse((self.diff / "bilibili").exists())
        self.assertTrue((self.root / "Wuthering Waves.exe").exists())

    def test_single_server_becomes_game_body_uninstall(self):
        self.put(".ww_manager/diff_cache/bilibili/Client/Content/Paks/a.pak")
        self.put("Client/Content/Paks/pakchunk0-WindowsNoEditor.pak")
        self.put("Wuthering Waves.exe")
        self.put("launcherDownloadConfig.json")

        targets = clean.server_targets(self.root, "bilibili")

        self.assertEqual(len(targets), 1)
        target = targets[0]
        self.assertEqual(target.cleanup, clean.CLEANUP_UNINSTALL)
        self.assertEqual(target.server, "bilibili")
        self.assertIn("卸载游戏本体", target.label)
        names = {path.name for path in target.paths}
        self.assertEqual(names, {"Client", "Wuthering Waves.exe", "launcherDownloadConfig.json", "bilibili"})
        self.assertFalse(any(path.name == ".ww_manager" for path in target.paths))

    def test_two_servers_block_the_active_one(self):
        self.put(".ww_manager/diff_cache/bilibili/Client/Content/Paks/a.pak")
        self.put(".ww_manager/diff_cache/global/Client/Content/Paks/a.pak")

        targets = {target.key: target for target in clean.server_targets(self.root, "global")}

        self.assertEqual(set(targets), {"server:bilibili", "server:global"})
        self.assertTrue(targets["server:global"].active)
        self.assertEqual(targets["server:global"].cleanup, clean.CLEANUP_DELTA)
        self.assertNotIn("卸载", targets["server:bilibili"].label)

    def test_uninstall_resets_install_state(self):
        self.put(
            ".ww_manager/state.json",
            json.dumps(
                {
                    "active_tier": "hd",
                    "versions": {"common": "3.8.0", "hd": "3.8.0"},
                    "incomplete": ["hd"],
                    "common_server": "bilibili",
                    "verified": {"server": "bilibili", "tier": "hd", "fingerprint": "abc"},
                }
            ).encode(),
        )
        self.put("Client/Content/Paks/pakchunk0-WindowsNoEditor.pak")
        target = next(
            item for item in clean.server_targets(self.root, "bilibili") if item.cleanup == clean.CLEANUP_UNINSTALL
        )

        clean.remove_target(self.root, target)

        self.assertFalse((self.root / "Client").exists())
        state = json.loads((self.root / ".ww_manager/state.json").read_text())
        self.assertEqual(state, {"active_tier": None, "versions": {}, "incomplete": []})
        # 卸载后状态仍能通过正常读取路径解析，不能变成损坏结构。
        reread = WGameManager(self.root, "bilibili")._read_resource_state()
        self.assertEqual(reread, {"active_tier": None, "versions": {}, "incomplete": []})

    def test_uninstall_keeps_tool_directory(self):
        self.put(".ww_manager/diff_cache/bilibili/Client/Content/Paks/a.pak")
        self.put("Engine/Binaries/ww.exe")
        target = next(
            item for item in clean.server_targets(self.root, "bilibili") if item.cleanup == clean.CLEANUP_UNINSTALL
        )

        clean.remove_target(self.root, target)

        self.assertFalse((self.root / "Engine").exists())
        self.assertFalse((self.root / ".ww_manager/diff_cache/bilibili").exists())
        self.assertTrue((self.root / ".ww_manager").is_dir())

    def test_server_targets_keep_delta_without_cached_server(self):
        self.put(".ww_manager/diff_cache/delta/cn-bilibili/patch.bin")

        targets = clean.server_targets(self.root)

        self.assertEqual([target.key for target in targets], ["server:delta"])

    def test_no_uninstall_target_without_game_body(self):
        self.put(".ww_manager/diff_cache/cn/Client/Content/Paks/a.pak")

        targets = clean.server_targets(self.root, "cn")

        self.assertEqual(
            [target.key for target in targets if target.cleanup == clean.CLEANUP_UNINSTALL],
            [],
        )

    def test_remove_target_deletes_paths_and_prunes_delta_manifest(self):
        self.put(".ww_manager/diff_cache/global/Client/Content/Paks/a.pak")
        self.put(".ww_manager/diff_cache/delta/global-cn/patch.bin")
        self.put(".ww_manager/diff_cache/delta/cn-bilibili/patch.bin")
        manifest = self.tool / "diff_cache/delta/manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "version": 1,
                    "global->cn": {"files": 1, "downloads": 0},
                    "cn->bilibili": {"files": 2, "downloads": 1},
                }
            ),
            encoding="utf-8",
        )
        target = next(item for item in clean.server_targets(self.root) if item.key == "server:global")

        freed = clean.remove_target(self.root, target)

        self.assertFalse((self.diff / "global").exists())
        self.assertFalse((self.diff / "delta/global-cn").exists())
        self.assertTrue((self.diff / "delta/cn-bilibili").exists())
        self.assertEqual(freed.files, 2)
        kept = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(set(kept), {"version", "cn->bilibili"})

    def test_digest_targets_clear_verification_record(self):
        self.put(".ww_manager/md5_cache.json", b"{}")
        self.put(".ww_manager/md5_cache_resource_hd.json", b"{}")
        (self.tool / "state.json").write_text(
            json.dumps({"active_tier": "hd", "verified": {"server": "bilibili", "tier": "hd", "fingerprint": "abc"}}),
            encoding="utf-8",
        )

        targets = clean.digest_targets(self.root)

        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].cleanup, clean.CLEANUP_DIGEST)
        self.assertEqual(len(targets[0].paths), 2)
        clean.remove_target(self.root, targets[0])

        self.assertFalse((self.tool / "md5_cache.json").exists())
        state = json.loads((self.tool / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("verified", state)
        self.assertEqual(state["active_tier"], "hd")

    def test_tier_targets_only_list_present_tiers(self):
        targets = clean.tier_targets(self.root, ["hd"])

        self.assertEqual([target.key for target in targets], ["tier:hd"])
        self.assertEqual(targets[0].tier, "hd")
        with self.assertRaises(ConfigError):
            clean.remove_target(self.root, targets[0])

    def test_tier_target_covers_saved_packs_and_server_copies(self):
        self.put("Client/Content/HD/a.pak", b"12345")
        self.put("Client/Saved/Resources/3.8.0/Option_Pack_MZ_HD/b.pak", b"123")
        self.put(".ww_manager/diff_cache/global/Client/Content/HD/a.pak", b"12345")
        self.put(".ww_manager/diff_cache/bilibili/Client/Content/HD/a.pak", b"12345")

        target = clean.tier_target(self.root, "hd")
        relatives = [path.relative_to(self.root).as_posix() for path in target.paths]
        usage = clean.target_usage(target)

        self.assertIn("Client/Saved/Resources/3.8.0/Option_Pack_MZ_HD", relatives)
        self.assertIn(".ww_manager/diff_cache/global/Client/Content/HD", relatives)
        self.assertIn(".ww_manager/tiers/hd.json", relatives)
        self.assertEqual(usage.files, 4)
        self.assertEqual(usage.logical, 18)
        self.assertEqual(clean.describe_target(target, usage), "4 个文件 · 共 18 B（含各服缓存副本）")
        self.assertEqual(clean.target_style(target, usage), "green")

    def test_tier_confirmation_names_cache_copies(self):
        self.put("Client/Content/HD/a.pak", b"12345")
        self.put(".ww_manager/diff_cache/global/Client/Content/HD/a.pak", b"12345")
        target = clean.tier_target(self.root, "hd")

        with patch("typer.confirm", return_value=False) as confirm:
            self.assertFalse(interactive.confirm_clean(target, clean.target_usage(target)))

        message = confirm.call_args.args[0]
        self.assertIn("含各服缓存中的同档位副本", message)
        self.assertIn("diff_cache/global/Client/Content/HD", message)
        self.assertNotIn("共用同一份数据块", message)

    def test_measure_counts_repeated_path_once(self):
        self.put(".ww_manager/diff_cache/global/a.pak", b"12345")

        usage = clean.measure([self.diff / "global", self.diff / "global"])

        self.assertEqual(usage.files, 1)
        self.assertEqual(usage.logical, 5)
        self.assertGreaterEqual(usage.exclusive + usage.shared, 0)

    def test_describe_usage_marks_empty_targets(self):
        self.assertEqual(clean.describe_usage(clean.Usage()), "无可删除内容")
        self.assertEqual(clean.describe_usage(clean.Usage(2, 2048, 4096, 0)), "释放 4.00 KiB")

    def test_describe_usage_keeps_shared_blocks_short(self):
        self.assertEqual(
            clean.describe_usage(clean.Usage(files=3, logical=4096, exclusive=0, shared=8192)),
            "不释放 · 共用 8.00 KiB",
        )
        self.assertEqual(
            clean.describe_usage(clean.Usage(files=3, logical=8192, exclusive=1024, shared=2048)),
            "释放 1.00 KiB · 共用 2.00 KiB",
        )

    def test_usage_style_marks_reclaimable_and_shared(self):
        self.assertEqual(clean.usage_style(clean.Usage(files=1, logical=1, exclusive=1)), "green")
        self.assertEqual(clean.usage_style(clean.Usage(files=1, logical=1, exclusive=0, shared=1)), "yellow")
        self.assertEqual(clean.usage_style(clean.Usage()), "")


class CleanCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-clean-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / ".ww_manager/diff_cache/global").mkdir(parents=True)
        (self.root / ".ww_manager/diff_cache/global/a.pak").write_bytes(b"x" * 16)
        self.manager = Mock(spec=WGameManager)
        self.manager.game_folder = self.root
        self.manager.resource_tier_status.return_value = []
        self.factory = self.start_patch("ww_manager.cli.WGameManager", return_value=self.manager)
        self.terminal = self.start_patch("ww_manager.commands.interactive.interactive_terminal", return_value=False)
        self.menu = self.start_patch("ww_manager.commands.interactive.build_selection_menu")
        self.confirm = self.start_patch("ww_manager.commands.interactive.confirm_clean", return_value=True)
        self.start_patch("ww_manager.cli._auto_install_completion")
        self.start_patch("ww_manager.cli.setup_logging")
        self.start_patch("ww_manager.cli.check_pypi_version_silent")
        self.start_patch(
            "ww_manager.cli.load_app_config",
            return_value={"default_path": str(self.root)},
        )
        real_get = settings.get
        self.start_patch(
            "ww_manager.base.settings.get",
            side_effect=lambda key: str(self.root) if key == "default_path" else real_get(key),
        )

    def start_patch(self, target, **kwargs):
        patcher = patch(target, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def invoke(self, *args):
        return CliRunner().invoke(app, list(args))

    def test_non_interactive_prints_category_summary(self):
        result = self.invoke("clean")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("服务器差异缓存", result.output)
        self.assertIn("预下载和补丁缓存", result.output)
        self.assertIn("校验md5缓存", result.output)

    def test_menu_flow_deletes_selected_target_after_confirm(self):
        self.terminal.return_value = True
        self.menu.return_value.run.side_effect = [
            MenuOption(clean.CATEGORY_SERVERS, "服务器差异缓存"),
            MenuOption("server:global", "国际服 · 差异缓存"),
            None,
        ]

        result = self.invoke("clean")

        self.assertEqual(result.exit_code, 0, result.output)
        # 删完之后二级菜单会重算占用并回到一级菜单等下一次选择。
        self.assertEqual(self.menu.call_count, 3)
        self.assertIn("清理什么资源", self.menu.call_args_list[0].kwargs["title"])
        self.assertEqual(self.menu.call_args_list[1].kwargs["title"], "服务器差异缓存")
        self.assertEqual(self.menu.call_args_list[1].kwargs["shortcuts"], interactive.back_shortcuts())
        options = self.menu.call_args_list[1].args[0]
        chosen = next(option for option in options if option.key == "server:global")
        self.assertIn("释放", chosen.description)
        self.assertEqual(chosen.details, "", "菜单只留一行占用说明，路径在确认页列出")
        prompt = self.confirm.call_args.args[0]
        self.assertEqual(prompt.label, "国际服")
        self.assertEqual(prompt.key, "server:global")
        self.assertIn(str(self.root / ".ww_manager/diff_cache/global"), prompt.paths[0].as_posix())
        self.assertNotIn("diff_cache", chosen.details)
        self.assertFalse((self.root / ".ww_manager/diff_cache/global").exists())

    def test_yes_skips_confirmation(self):
        self.terminal.return_value = True
        self.menu.return_value.run.side_effect = [
            MenuOption(clean.CATEGORY_SERVERS, "服务器差异缓存"),
            MenuOption("server:global", "国际服 · 差异缓存"),
            None,
        ]

        result = self.invoke("clean", "--yes")

        self.assertEqual(result.exit_code, 0, result.output)
        self.confirm.assert_not_called()
        self.assertFalse((self.root / ".ww_manager/diff_cache/global").exists())

    def test_yes_still_confirms_uninstall(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"appId": "10003", "bundles": {}}', encoding="utf-8")
        (self.root / "Client/Content/Paks/a.pak").parent.mkdir(parents=True)
        (self.root / "Client/Content/Paks/a.pak").write_bytes(b"pak")
        (self.root / ".ww_manager/diff_cache/global/a.pak").unlink()
        shutil.rmtree(self.root / ".ww_manager/diff_cache/global")
        self.confirm.return_value = False
        self.terminal.return_value = True
        self.menu.return_value.run.side_effect = [
            MenuOption(clean.CATEGORY_SERVERS, "服务器差异缓存"),
            MenuOption("uninstall:cn", "官服 · 卸载游戏本体"),
            None,
            None,
        ]

        result = self.invoke("clean", "--yes")
        self.assertEqual(result.exit_code, 0, result.output)
        self.confirm.assert_called_once()
        self.assertTrue((self.root / "Client/Content/Paks/a.pak").exists())

    def test_empty_category_reports_nothing_to_clean(self):
        self.terminal.return_value = True
        self.menu.return_value.run.side_effect = [MenuOption(clean.CATEGORY_TEMPS, "临时文件"), None]

        result = self.invoke("clean")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.menu.call_count, 2)
        self.assertIn("清理什么资源", self.menu.call_args_list[1].kwargs["title"])

    def test_current_server_row_is_blocked(self):
        (self.root / "launcherDownloadConfig.json").write_text('{"appId": "10004", "bundles": {}}', encoding="utf-8")
        (self.root / ".ww_manager/diff_cache/bilibili").mkdir(parents=True)
        self.terminal.return_value = True
        self.menu.return_value.run.side_effect = [
            MenuOption(clean.CATEGORY_SERVERS, "服务器差异缓存"),
            None,
        ]

        result = self.invoke("clean")

        self.assertEqual(result.exit_code, 0, result.output)
        options = self.menu.call_args_list[1].args[0]
        current = next(option for option in options if option.key == "server:bilibili")
        self.assertIn("请先 ww checkout", current.blocked_reason)

    def test_back_shortcut_returns_to_category_menu_without_deleting(self):
        self.terminal.return_value = True
        self.menu.return_value.run.side_effect = [
            MenuOption(clean.CATEGORY_SERVERS, "服务器差异缓存"),
            MenuOption("server:global", "国际服 · 差异缓存", action="back"),
            None,
        ]

        result = self.invoke("clean")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(self.menu.call_args_list[2].kwargs["title"], "清理什么资源")
        self.assertTrue((self.root / ".ww_manager/diff_cache/global/a.pak").exists())
        self.confirm.assert_not_called()


class ConfirmCleanTests(unittest.TestCase):
    def setUp(self):
        self.target = clean.CleanTarget(
            "server:bilibili",
            "哔哩哔哩服 · 卸载游戏本体",
            (Path("/games/ww/Client"),),
            cleanup=clean.CLEANUP_UNINSTALL,
            server="bilibili",
        )
        self.usage = clean.Usage(files=3, logical=8, exclusive=8)

    def test_uninstall_requires_server_name(self):
        with patch("ww_manager.commands.interactive.typer.prompt", return_value="bilibili") as prompt:
            self.assertTrue(interactive.confirm_clean(self.target, self.usage))
        self.assertIn("输入服务器名 bilibili 确认", prompt.call_args.args[0])

    def test_uninstall_rejects_other_answer(self):
        for answer in ("", " yes", "global", "bilibili "):
            with self.subTest(answer=answer):
                with patch("ww_manager.commands.interactive.typer.prompt", return_value=answer):
                    if answer.strip() == "bilibili":
                        self.assertTrue(interactive.confirm_clean(self.target, self.usage))
                    else:
                        self.assertFalse(interactive.confirm_clean(self.target, self.usage))

    def test_uninstall_does_not_use_yes_no_prompt(self):
        with patch("ww_manager.commands.interactive.typer.prompt", return_value="bilibili"):
            with patch("ww_manager.commands.interactive.typer.confirm") as confirm:
                interactive.confirm_clean(self.target, self.usage)
        confirm.assert_not_called()
