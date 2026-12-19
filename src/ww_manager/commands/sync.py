"""ww sync / ww download：把公共资源与画质档位对齐到官方清单。

同时改动两套记录，执行顺序固定：

1. 确定版本，公共包与画质包必须同为 index 版本；
2. 只读校验，算出下载清单；
3. 检查合计磁盘空间；
4. 写文件前把相关分包标成「更新未完成」；
5. 全部复核通过后登记版本、切换默认档位；
6. 清理官方清单已没有的旧文件。
"""

import hashlib
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple
from urllib.parse import quote, urljoin

from rich.progress import BarColumn, Progress, TextColumn, TimeRemainingColumn

from ww_manager.base.errors import ConfigError, IncrementalError, NetworkError, WWError
from ww_manager.base.i18n import t
from ww_manager.base.paths import STATE
from ww_manager.base.paths import game_path as _game_path
from ww_manager.base.paths import resource_rel_path as _resource_rel_path
from ww_manager.base.verify import check_files
from ww_manager.commands import resource as resource_cmd
from ww_manager.game.hashes import MD5Cache
from ww_manager.game.tiers import RESOURCE_TIERS
from ww_manager.ui.console import console as shared_console

logger = logging.getLogger("WW_Manager")


class SyncDeps(Protocol):
    """同步用例用到的管理器能力，只列它真正碰的东西。"""

    game_folder: Path
    server_type: str
    md5_cache: MD5Cache

    # 这三样在 WGameManager 上是惰性只读 property，协议里也必须是只读，
    # 否则「协议要求可写、实现只提供 getter」静态检查就过不了。
    @property
    def launcher_info(self) -> Any: ...
    @property
    def game_index(self) -> Dict[str, Any]: ...
    @property
    def cdn_node(self) -> str: ...

    def _managed_path(self, relative: str) -> Path: ...
    def _validate_tier(self, tier: str) -> str: ...
    def current_resource_tier(self) -> str: ...
    def _read_local_config(self) -> Dict[str, Any]: ...
    def _read_resource_state(self) -> Dict[str, Any]: ...
    def _unregister_installed_tier(self, tier: str, cfg: Dict[str, Any]) -> None: ...
    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None: ...
    def _update_local_config(self, tier: Optional[str] = None, *, tier_switched: bool = True) -> None: ...
    def get_bundle_config(self, config_url: Optional[str] = None) -> Dict[str, Any]: ...
    def _prepare_resource_tier(
        self, tier: str, config_url: Optional[str] = None, *, bundle: Optional[dict] = None
    ) -> dict: ...
    def _base_manifest(self, resources: Any, tier: str) -> List[dict]: ...
    def _install_resource_tier(
        self,
        tier: str,
        prepared: dict,
        force_check_md5: bool = False,
        *,
        force_space: bool = False,
        cache: Optional[MD5Cache] = None,
        tasks: Optional[List[dict]] = None,
        verify: bool = True,
    ) -> None: ...
    def _register_installed_tier(self, tier: str, version: str, bundle: Dict[str, Any]) -> None: ...
    def _check_download_space(self, tasks: List[dict], force_space: bool = False) -> None: ...
    def _batch_download(self, tasks: List[dict], cache: Optional[MD5Cache] = None) -> int: ...


def download_full(deps: SyncDeps, tier: str = "hd", force_space: bool = False) -> None:
    """按显式档位初始化，成功后记住选择供后续同步使用。"""
    tier = deps._validate_tier(tier)
    logger.info(
        t(
            "准备下载 {server} 服 {tier} 客户端到: {path}",
            server=deps.server_type,
            tier=tier.upper(),
            path=deps.game_folder,
        )
    )
    sync_files(deps, force_check_md5=False, tier=tier, force_space=force_space)

    logger.info(t("{server} 服完整客户端下载完毕！", server=deps.server_type))


def _hd_in_base_manifest(deps: SyncDeps) -> bool:
    """3.8 起 HD 走独立 resourcePacks.hd，老 index 才并进全量清单。"""
    return any(
        tuple(p.lower() for p in Path(str(item.get("dest", ""))).parts[:3]) == ("client", "content", "hd")
        for item in (deps.game_index.get("resource") or [])
        if isinstance(item, dict)
    )


def _verification_entries(res_list: List[dict], prepared: Optional[dict]) -> List[Tuple[str, int, str]]:
    """本轮校验涉及的全部文件：公共资源加所选画质档位。"""
    entries = [(item["dest"], int(item["size"]), item["md5"]) for item in res_list]
    if prepared:
        entries += [(item["dest"], int(item["size"]), item["md5"]) for item in prepared["resources"]]
    return entries


def _verification_fingerprint(entries: List[Tuple[str, int, str]]) -> str:
    """清单内容指纹：路径、大小、md5 排序后哈希。"""
    digest = hashlib.sha256()
    for dest, size, md5 in sorted(entries):
        digest.update(f"{dest}\0{size}\0{md5}\n".encode())
    return digest.hexdigest()


def _verification_unchanged(deps: SyncDeps, tier: str, entries: List[Tuple[str, int, str]]) -> bool:
    """上次整轮校验的清单与当前一致，且每个文件大小未变，可跳过哈希复核。"""
    record = deps._read_resource_state().get("verified")
    if not isinstance(record, dict):
        return False
    if record.get("server") != deps.server_type or record.get("tier") != tier:
        return False
    if record.get("fingerprint") != _verification_fingerprint(entries):
        return False
    for dest, size, _md5 in entries:
        try:
            path = deps._managed_path(dest)
            if not path.is_file() or path.stat().st_size != size:
                return False
        except (OSError, IncrementalError):
            return False
    return True


def _record_verification(deps: SyncDeps, tier: str, entries: List[Tuple[str, int, str]]) -> None:
    state = deps._read_resource_state()
    state["verified"] = {
        "server": deps.server_type,
        "tier": tier,
        "fingerprint": _verification_fingerprint(entries),
    }
    deps._write_local_json(STATE, state)


def sync_files(
    deps: SyncDeps,
    force_check_md5: bool = False,
    tier: Optional[str] = None,
    force_space: bool = False,
) -> None:
    tier = deps._validate_tier(tier) if tier is not None else deps.current_resource_tier()
    # 确保获取的是当前版本的配置
    default_info = deps.launcher_info["default"]
    res_base = default_info.get("resourcesBasePath") or default_info.get("baseUrl")
    if not res_base:
        raise WWError(t("无法获取资源路径配置 (resourcesBasePath 和 baseUrl 均为空)"))
    hd_in_base = _hd_in_base_manifest(deps)
    prepared = None
    if not (tier == "hd" and hd_in_base):
        bundle = deps.get_bundle_config()
        packs = bundle.get("resourcePacks")
        if isinstance(packs, dict) and tier in packs:
            prepared = deps._prepare_resource_tier(tier, bundle=bundle)
        else:
            logger.warning(t("渠道未提供 {tier} 档位清单，本次只校验公共资源", tier=tier.upper()))
    res_list = deps._base_manifest(deps.game_index["resource"], tier)
    deps._read_local_config()
    deps._read_resource_state()

    entries = _verification_entries(res_list, prepared)
    needs_check = force_check_md5 or not _verification_unchanged(deps, tier, entries)

    tasks = []
    tier_tasks: List[dict] = []
    if needs_check:
        logger.info(t("正在校验文件 (可能需要几分钟)..."))
    else:
        logger.info(t("清单与文件大小自上次校验后未变化，跳过哈希复核（--recheck 强制全量）"))

    with Progress(
        TextColumn("[progress.description]{task.description}", justify="left"),
        BarColumn(bar_width=40),
        "[progress.percentage]{task.percentage:>3.1f}%",
        TimeRemainingColumn(),
        expand=True,
        transient=True,  # 进度条完成后自动消失
        console=shared_console,
    ) as progress:
        # 公共资源与档位文件放在同一轮校验和同一份下载清单里。
        if force_check_md5:
            for item in res_list:
                deps.md5_cache.clear(deps._managed_path(item["dest"]))

        def _base_path(item):
            try:
                return _game_path(deps.game_folder, item["dest"])
            except IncrementalError as e:
                raise ConfigError(t("非法基础资源路径: {dest}", dest=item["dest"])) from e

        common_entries = [(item["dest"], _base_path(item), int(item["size"]), item["md5"]) for item in res_list]
        tier_entries = resource_cmd.tier_verification_entries(deps, prepared) if prepared and needs_check else []
        if prepared and needs_check and force_check_md5:
            for _, path, _, _ in tier_entries:
                deps.md5_cache.clear(path)
        status = (
            check_files(
                common_entries + tier_entries,
                cache=deps.md5_cache,
                progress=progress,
                description=t("校验游戏文件"),
            )
            if needs_check
            else {item["dest"]: "ok" for item in res_list}
        )

        for item in res_list:
            if status.get(item["dest"]) == "ok":
                continue
            dest_path = _base_path(item)
            expected_size = int(item["size"])
            expected_md5 = item["md5"]
            logger.debug(t("校验失败: {dest}", dest=item["dest"]))
            url = urljoin(deps.cdn_node, f"{res_base}/{item['dest']}")
            download_info = {
                "url": quote(url, safe=":/"),
                "path": dest_path,
                "size": expected_size,
                "md5": expected_md5,
            }
            # 官方给了 100 MiB 分块 md5 时，已存在的文件可以只补坏块。
            if item.get("chunkInfos") and dest_path.is_file():
                download_info["chunkInfos"] = item["chunkInfos"]
            tasks.append(download_info)

        if prepared and needs_check:
            tier_tasks = resource_cmd.tier_download_tasks(deps, prepared, status)
            deps.md5_cache.save()

    # 组合安装在写入基础资源前检查公共文件与所选档位的合计需求。
    deps._check_download_space(tasks + tier_tasks, force_space)
    if tasks:
        for pack in ("common", "hd") if tier == "hd" else ("common",):
            resource_cmd.mark_pack_incomplete(deps, pack)
    if prepared and tier_tasks:
        resource_cmd.mark_pack_incomplete(deps, tier)
        deps._unregister_installed_tier(tier, deps._read_local_config())
    all_tasks = tasks + tier_tasks
    if all_tasks:
        failed = deps._batch_download(all_tasks)
        if failed:
            deps.md5_cache.save()
            if tasks and not tier_tasks:
                raise NetworkError(t("基础资源下载失败，未更新版本记录；请重跑下载命令或 ww sync"))
            if tier_tasks and not tasks:
                raise NetworkError(
                    t(
                        "{failed} 个文件下载失败，{tier} 档位未完成；请重跑 ww resource {tier} 续传",
                        failed=failed,
                        tier=tier,
                    )
                )
            raise NetworkError(t("下载失败，未更新版本记录；请重跑下载命令或 ww sync"))
    elif not tasks:
        logger.info(t("基础资源校验通过，无需下载。"))
    # 下载器返回成功并不等于正式文件一定完整，登记前再次核对公共与档位文件。
    # 下载器落盘前算过的 MD5 已回填缓存，这里命中缓存只比大小，不再重算一遍。
    if needs_check:
        recheck_entries = [
            (item["dest"], deps._managed_path(item["dest"]), int(item["size"]), item["md5"]) for item in res_list
        ] + tier_entries
        status = check_files(recheck_entries, cache=deps.md5_cache, description=t("复核下载文件"))
        bad_common = next((item["dest"] for item in res_list if status.get(item["dest"]) != "ok"), None)
        if bad_common is not None:
            deps.md5_cache.save()
            raise NetworkError(t("基础资源校验失败: {dest}；请重跑下载命令或 ww sync", dest=bad_common))
        if prepared:
            bad_tier = next(
                (dest for dest, _path, _size, _md5 in tier_entries if status.get(dest) != "ok"),
                None,
            )
            if bad_tier is not None:
                deps.md5_cache.save()
                deps._unregister_installed_tier(tier, deps._read_local_config())
                raise NetworkError(
                    t(
                        "组合安装未完成，请重跑原 download/sync 命令续传: {err}",
                        err=t("档位文件校验失败: {dest}", dest=bad_tier),
                    )
                )
    deps.md5_cache.save()
    if prepared:
        try:
            deps._install_resource_tier(
                tier,
                prepared,
                force_check_md5,
                force_space=force_space,
                cache=deps.md5_cache,
                tasks=[],
                verify=not needs_check,
            )
        except NetworkError as e:
            raise NetworkError(t("组合安装未完成，请重跑原 download/sync 命令续传: {err}", err=e)) from e
    if tier == "hd" and hd_in_base:
        # 老结构：HD 已包含在渠道全量清单中，无需再拉取独立画质配置。
        deps._register_installed_tier(
            tier, default_info["version"], {"bundles": {"HD": {"resourcePacks": ["common", "hd"]}}}
        )
    deps._update_local_config(tier=tier, tier_switched=prepared is not None or (tier == "hd" and hd_in_base))
    state = deps._read_resource_state()
    state["active_tier"] = tier
    deps._write_local_json(STATE, state)

    # Issue #19: 清理已从 manifest 移除的旧文件（如升级后残留的旧 pak）。
    # UE 会挂载 Paks 目录下所有 .pak，过期文件会覆盖新文件导致启动失败。
    cleanup_stale_files(deps, res_list)
    _record_verification(deps, tier, entries)


def cleanup_stale_files(deps: SyncDeps, res_list: List[dict]) -> None:
    """删除本工具管理过、但已不在当前 manifest 中的旧文件（Issue #19）。

    跳过 Saved/ 和 Client/Content/{SD,HD,UHD}：档位包由档位清单管理，
    公共清单不会列出。不在 md5 缓存中的文件一律保留。
    """
    # 1) 当前 manifest 声明的全部相对路径（POSIX 风格）
    expected_dests = set()
    top_dirs = set()
    for item in res_list:
        try:
            rel = _resource_rel_path(item["dest"])
        except IncrementalError:
            continue
        rel_str = rel.as_posix()
        expected_dests.add(rel_str)
        if rel.parent != Path("."):
            top_dirs.add(rel.parts[0])  # 顶层目录名，如 Client / Engine

    if not top_dirs:
        return

    removed = []
    for top in sorted(top_dirs):
        scan_root = deps.game_folder / top
        if not scan_root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(scan_root):
            # 跳过隐藏目录、Saved/（存档与运行时资源）与画质档位目录。
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "Saved"]
            relative = Path(dirpath).relative_to(deps.game_folder)
            if tuple(p.lower() for p in relative.parts) == ("client", "content"):
                dirnames[:] = [d for d in dirnames if d.lower() not in RESOURCE_TIERS]
            for name in filenames:
                if name.startswith(".") or name.endswith((".temp", ".bak", ".tmp")):
                    continue
                full = Path(dirpath) / name
                rel_str = full.relative_to(deps.game_folder).as_posix()
                if rel_str in expected_dests:
                    continue
                # 只清理本工具校验/下载过的文件。
                if rel_str in deps.md5_cache.cache:
                    removed.append((full, rel_str))

    for full, rel_str in removed:
        try:
            full.unlink()
            deps.md5_cache.clear(full)
            logger.debug(t("已清理已从 manifest 移除的旧文件: {path}", path=rel_str))
        except OSError as e:
            logger.warning(t("清理旧文件失败 {path}: {err}", path=rel_str, err=e))
    if removed:
        logger.info(t("清理完成: 共删除 {count} 个已废弃文件", count=len(removed)))
        # clear() 只改内存，不落盘会让下次清理再命中。
        deps.md5_cache.save()
