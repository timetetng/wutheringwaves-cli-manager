"""ww resource：SD / HD / UHD 档位包的安装、校验、切换与移除。

resource_tier_status / resource_menu_data 只读，不联网也不改记录。档位完整
以 STATE 的版本记录与启动器记录一致为准，目录存在不代表已安装。
"""

import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple
from urllib.parse import quote, urljoin

from ww_manager.base.disk_usage import free_bytes, human_size, subtree_sizes, sync_filesystem
from ww_manager.base.errors import CodedError, ConfigError, NetworkError, WWError, as_context
from ww_manager.base.i18n import t
from ww_manager.base.paths import (
    LAUNCHER_CONFIG,
    SAVED_RESOURCES_DIR,
    SAVED_RESOURCES_VIDEO_DIR,
    SERVER_DIFF_CACHE_DIR,
    SERVER_DIFF_CACHE_RESERVED,
    STATE,
    md5_cache_for_tier,
    tier_content_dir,
    tier_marker,
    tier_marker_candidates,
)
from ww_manager.base.verify import check_files
from ww_manager.game.hashes import MD5Cache
from ww_manager.game.tiers import (
    RESOURCE_TIERS,
    TIER_INSTALLED,
    TIER_MENU_ORDER,
    TIER_MISSING,
    TIER_UNFINISHED,
    TIER_UNVERIFIED,
)

logger = logging.getLogger("WW_Manager")


class ResourceDeps(Protocol):
    """档位用例用到的管理器能力，只列它真正碰的东西。

    这是显式契约：改 WGameManager 的属性名而没同步这里，mypy 会报错，
    不会等到运行时才发现。
    """

    game_folder: Path
    server_type: str
    md5_cache: MD5Cache

    def _managed_path(self, relative: str) -> Path: ...
    def _read_local_config(self) -> Dict[str, Any]: ...
    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None: ...
    def _read_resource_state(self) -> Dict[str, Any]: ...
    def _record_resource_pack(self, pack: str, version: str, incomplete: bool = False) -> None: ...
    def current_resource_tier(self) -> str: ...
    def resource_pack_version(self, pack: str) -> Optional[str]: ...
    def get_bundle_config(self, config_url: Optional[str] = None) -> Dict[str, Any]: ...
    def _http_get_json(self, url: str) -> Optional[Any]: ...
    def _validate_tier(self, tier: str) -> str: ...
    def _tier_manifest(self, tier: str, resources: Any, version: Optional[str] = None) -> List[dict]: ...
    def _batch_download(self, tasks: List[dict], cache: Optional[MD5Cache] = None) -> int: ...
    def _check_download_space(self, tasks: List[dict], force_space: bool = False) -> None: ...
    # 下面这组在档位用例内部互相调用，定义在本模块，管理器上是一行委托。
    def _prepare_resource_tier(
        self, tier: str, config_url: Optional[str] = None, *, bundle: Optional[dict] = None
    ) -> dict: ...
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
    def _resource_download_tasks(
        self,
        tier: str,
        prepared: dict,
        force_check_md5: bool = False,
        *,
        cache: Optional[MD5Cache] = None,
        progress: Optional[Any] = None,
    ) -> List[dict]: ...
    def resource_tier_status(self) -> List[dict]: ...
    def _register_installed_tier(self, tier: str, version: str, bundle: Dict[str, Any]) -> None: ...
    def _unregister_installed_tier(self, tier: str, cfg: Dict[str, Any]) -> None: ...
    def _cleanup_tier_stale_files(self, tier: str, resources: List[dict], cache: MD5Cache) -> None: ...


def download_resource_tier(
    deps: ResourceDeps,
    tier: str,
    config_url: Optional[str] = None,
    force_check_md5: bool = False,
    force_space: bool = False,
) -> None:
    """下载并验证档位基础包；force_space 只绕过空间检查。"""
    tier = deps._validate_tier(tier)
    prepared = deps._prepare_resource_tier(tier, config_url)
    deps._install_resource_tier(tier, prepared, force_check_md5, force_space=force_space)


class TierTaskDeps(Protocol):
    """清单校验与下载任务构造只依赖的游戏目录视图。"""

    def _managed_path(self, relative: str) -> Path: ...


class TierWriteDeps(TierTaskDeps, Protocol):
    """档位记录写入所需的配置读写能力。"""

    def _read_local_config(self) -> Dict[str, Any]: ...
    def _read_resource_state(self) -> Dict[str, Any]: ...
    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None: ...


def mark_pack_incomplete(deps: TierWriteDeps, pack: str) -> None:
    """把分包标成未完成，不改写已有版本记录。"""
    state = deps._read_resource_state()
    state["incomplete"] = sorted(set(state.get("incomplete", [])) | {pack})
    deps._write_local_json(STATE, state)


def tier_verification_entries(deps: TierTaskDeps, prepared: dict) -> List[Tuple[object, Path, int, str]]:
    """档位清单对应的校验项，路径与大小按清单解析。"""
    return [
        (item["dest"], deps._managed_path(item["dest"]), int(item["size"]), item["md5"])
        for item in prepared["resources"]
    ]


def tier_download_tasks(deps: TierTaskDeps, prepared: dict, status: Dict[object, str]) -> List[dict]:
    """按校验结果筛出档位需要下载的文件及完整 URL。"""
    tasks = []
    for item in prepared["resources"]:
        if status.get(item["dest"]) == "ok":
            continue
        source = f"{prepared['base'].strip('/')}/{item['source']}"
        path = deps._managed_path(item["dest"])
        task = {
            "url": quote(urljoin(prepared["cdn"], source), safe=":/"),
            "path": path,
            "size": item["size"],
            "md5": item["md5"],
        }
        if item.get("chunkInfos") and path.is_file():
            task["chunkInfos"] = item["chunkInfos"]
        tasks.append(task)
    return tasks


def _resource_download_tasks(
    deps: ResourceDeps,
    tier: str,
    prepared: dict,
    force_check_md5: bool = False,
    *,
    cache: Optional[MD5Cache] = None,
    progress: Optional[Any] = None,
) -> List[dict]:
    """校验档位文件并返回需要下载的项；校验走与基础资源同一套并发逻辑。"""
    if cache is None:
        cache = deps.md5_cache
    entries = tier_verification_entries(deps, prepared)
    if force_check_md5:
        for _, path, _, _ in entries:
            cache.clear(path)
    status = check_files(entries, cache=cache, progress=progress, description=t("校验 {tier} 档位", tier=tier.upper()))
    return tier_download_tasks(deps, prepared, status)


def _tier_is_current(states: Dict[str, dict], tier: str, version: str) -> bool:
    """按已取到的档位状态表判断；状态表只读一次。"""
    state = states.get(tier) or {}
    return state.get("state") == TIER_INSTALLED and state.get("version") == version


def resource_menu_data(deps: ResourceDeps) -> List[dict]:
    """只读获取官方清单与本地情况；不保存哈希缓存或改变安装记录。"""
    states = {s["tier"]: s for s in deps.resource_tier_status()}
    bundle = deps.get_bundle_config()
    logger.info(t("正在读取各档位清单与本地文件，首次可能需要一些时间..."))
    rows = []
    for tier in TIER_MENU_ORDER:
        state = states[tier]
        try:
            prepared = deps._prepare_resource_tier(tier, bundle=bundle)
            installed = _tier_is_current(states, tier, prepared["version"])
            tasks = [] if installed else deps._resource_download_tasks(tier, prepared)
            rows.append(
                {
                    **state,
                    "installed": installed,
                    "prepared": prepared,
                    "total_size": sum(i["size"] for i in prepared["resources"]),
                    "download_size": sum(t["size"] for t in tasks),
                    "error": None,
                }
            )
        except (WWError, OSError) as e:
            rows.append({**state, "installed": False, "prepared": None, "error": str(e)})
    return rows


def use_resource_tier(deps: ResourceDeps, tier: str) -> None:
    """把默认档位切到已完整安装的档位；只改默认选择，不重新校验文件。"""
    tier = deps._validate_tier(tier)
    row = next((item for item in deps.resource_tier_status() if item["tier"] == tier), None)
    if row is None or row.get("state") != TIER_INSTALLED:
        raise CodedError("tier_not_installed", f"tier is not fully installed: {tier}")
    state = deps._read_resource_state()
    state["active_tier"] = tier
    deps._write_local_json(STATE, state)


def select_resource_tier(deps: ResourceDeps, tier: str, prepared: dict, force_space: bool = False) -> None:
    """菜单确认：同版本完整登记仅切换默认；其它情况校验、修复后选定。"""
    tier = deps._validate_tier(tier)
    if _tier_is_current({s["tier"]: s for s in deps.resource_tier_status()}, tier, prepared["version"]):
        state = deps._read_resource_state()
        state["active_tier"] = tier
        deps._write_local_json(STATE, state)
        logger.info(
            t(
                "已选定 {tier} 为默认档位（没有重新校验）；启动游戏时用 -krqlv={tier_arg}",
                tier=tier.upper(),
                tier_arg=tier,
            )
        )
    else:
        deps._install_resource_tier(tier, prepared, force_space=force_space)


def _prepare_resource_tier(
    deps: ResourceDeps,
    tier: str,
    config_url: Optional[str] = None,
    *,
    bundle: Optional[dict] = None,
) -> dict:
    """只读预检，组合安装须在公共文件下载前确认画质清单有效。"""
    deps._read_resource_state()
    bundle = deps.get_bundle_config(config_url) if bundle is None else bundle
    if not isinstance(bundle, dict):
        raise ConfigError(t("资源档位配置必须为 JSON 对象"))
    packs = bundle.get("resourcePacks") or {}
    if not isinstance(packs, dict):
        raise ConfigError(t("resourcePacks 必须为 JSON 对象"))
    bundles = bundle.get("bundles", {})
    if not isinstance(bundles, dict) or not isinstance(bundles.get(tier.upper(), {}), dict):
        raise ConfigError(t("bundles 档位登记配置错误"))
    if tier not in packs:
        raise ConfigError(
            t("当前渠道不提供 {tier} 档位包，可用: {packs}", tier=tier, packs=", ".join(packs) or t("无"))
        )
    pack = packs[tier]
    if not isinstance(pack, dict):
        raise ConfigError(t("档位配置必须为 JSON 对象"))
    try:
        version = pack["version"]
        base = pack["baseUrl"]
        index = pack["indexFile"]
        if not all(isinstance(v, str) and v for v in (version, base, index)):
            raise ValueError(t("档位版本、资源路径或清单地址为空"))
        nodes = [n for n in bundle.get("cdnList", []) if n.get("K1") == 1 and n.get("K2") == 1]
        if not nodes:
            raise ValueError(t("没有可用的 CDN 节点"))
        cdn = max(nodes, key=lambda n: n["P"])["url"]
    except (KeyError, TypeError, ValueError) as e:
        raise ConfigError(t("档位配置错误: {err}", err=e)) from e
    manifest = deps._http_get_json(urljoin(cdn, index))
    if not isinstance(manifest, dict):
        raise NetworkError(t("无法下载资源档位清单"))
    resources = deps._tier_manifest(tier, manifest.get("resource"), version)
    deps._read_local_config()
    deps._managed_path(tier_marker(tier))
    deps._managed_path(md5_cache_for_tier(tier))
    return {"bundle": bundle, "version": version, "resources": resources, "cdn": cdn, "base": base}


def _install_resource_tier(
    deps: ResourceDeps,
    tier: str,
    prepared: dict,
    force_check_md5: bool = False,
    *,
    force_space: bool = False,
    cache: Optional[MD5Cache] = None,
    tasks: Optional[List[dict]] = None,
    verify: bool = True,
) -> None:
    bundle, version = prepared["bundle"], prepared["version"]
    resources = prepared["resources"]
    cfg = deps._read_local_config()
    if cache is None:
        cache = deps.md5_cache
    if tasks is None:
        logger.info(
            t("正在校验 {tier} v{version}: {count} 个文件", tier=tier.upper(), version=version, count=len(resources))
        )
        tasks = deps._resource_download_tasks(tier, prepared, force_check_md5, cache=cache)
    deps._check_download_space(tasks, force_space)
    deps.game_folder.mkdir(parents=True, exist_ok=True)
    if tasks:
        # 正式文件即将改变，旧安装标记不能继续宣称该档位完整。
        mark_pack_incomplete(deps, tier)
        deps._unregister_installed_tier(tier, cfg)
        failed = deps._batch_download(tasks, cache=cache)
        if failed:
            cache.save()
            raise NetworkError(
                t(
                    "{failed} 个文件下载失败，{tier} 档位未完成；请重跑 ww resource {tier} 续传",
                    failed=failed,
                    tier=tier,
                )
            )

    # 对所有正式文件校验，确保下载器结果与清单一致后才清理、登记。
    # 刚下载的文件命中下载器回填的摘要，这里只比大小，不再重读一遍大盘。
    if verify:
        status = check_files(
            [(item["dest"], deps._managed_path(item["dest"]), int(item["size"]), item["md5"]) for item in resources],
            cache=cache,
            description=t("复核 {tier} 档位", tier=tier.upper()),
        )
        bad = next((dest for dest, state in status.items() if state != "ok"), None)
        if bad is not None:
            deps._unregister_installed_tier(tier, cfg)
            cache.save()
            raise NetworkError(t("档位文件校验失败: {dest}", dest=bad))
    deps._cleanup_tier_stale_files(tier, resources, cache)
    cache.save()
    deps._register_installed_tier(tier, version, bundle)
    deps._record_resource_pack(tier, version)
    state = deps._read_resource_state()
    state["active_tier"] = tier
    deps._write_local_json(STATE, state)
    logger.info(
        t(
            "{tier} 档位已校验，设为工具当前档位。启动游戏时用 -krqlv={tier_arg}。",
            tier=tier.upper(),
            tier_arg=tier,
        )
    )


def _cleanup_tier_stale_files(deps: ResourceDeps, tier: str, resources: List[dict], cache: MD5Cache) -> None:
    """仅删除独立缓存里曾管理过的旧资源，保留用户自行放置的文件。"""
    expected = {i["dest"] for i in resources}
    prefix = f"{tier_content_dir(tier)}/"
    for relative in list(cache.cache):
        if relative in expected or not relative.startswith(prefix):
            continue
        path = deps._managed_path(relative)
        try:
            if path.is_file():
                path.unlink()
                logger.debug(t("已清理档位旧文件: {path}", path=relative))
            cache.clear(path)
        except OSError as e:
            raise as_context(e, t("清理档位旧文件失败 {path}: {err}", path=relative, err=e)) from e


def _register_installed_tier(deps: ResourceDeps, tier: str, version: str, bundle: Dict[str, Any]) -> None:
    """全部校验成功后更新两处官方启动器记录，保留其它配置。"""
    cfg = deps._read_local_config()
    packs = bundle.get("bundles", {}).get(tier.upper(), {}).get("resourcePacks") or [tier]
    cfg.setdefault("bundles", {})[tier.upper()] = {
        "version": version,
        "state": "",
        "resourcePacks": packs,
    }
    deps._write_local_json(tier_marker(tier), {"packName": tier, "version": version})
    deps._write_local_json(LAUNCHER_CONFIG, cfg)


def _unregister_installed_tier(deps: TierWriteDeps, tier: str, cfg: Dict[str, Any]) -> None:
    """使残缺档位不再保留有效安装标记，不影响其它档位和基础版本。"""
    marker = deps._managed_path(tier_marker(tier))
    try:
        marker.unlink(missing_ok=True)
    except OSError as e:
        raise ConfigError(t("移除档位版本标记失败: {err}", err=e)) from e
    if tier.upper() in cfg.get("bundles", {}):
        del cfg["bundles"][tier.upper()]
        deps._write_local_json(LAUNCHER_CONFIG, cfg)


def resource_tier_status(deps: ResourceDeps) -> List[dict]:
    """只读取本地登记与目录，不联网，也不把目录存在等同于完整安装。"""
    cfg = deps._read_local_config()
    selection = deps._read_resource_state()
    states = []
    for tier in RESOURCE_TIERS:
        record = cfg.get("bundles", {}).get(tier.upper(), {})
        directory = deps._managed_path(tier_content_dir(tier))
        data: Dict[str, Any] = {}
        for relative in tier_marker_candidates(tier):
            marker = deps._managed_path(relative)
            if not marker.is_file():
                continue
            try:
                candidate = json.loads(marker.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(candidate, dict):
                data = candidate
                break
        version = record.get("version", "") if isinstance(record, dict) else ""
        registered = bool(version and data.get("version") == version and data.get("packName") == tier)
        present = directory.is_dir() and any(directory.iterdir())
        state = TIER_INSTALLED if registered and present else (TIER_UNVERIFIED if present or version else TIER_MISSING)
        if tier in selection.get("incomplete", []):
            state = TIER_UNFINISHED
        states.append(
            {
                "tier": tier,
                "version": version,
                "state": state,
                "present": present,
                "active": selection["active_tier"] == tier,
            }
        )
    return states


def tier_owned_paths(game_dir: Path, tier: str) -> List[str]:
    """档位在磁盘上占用的全部相对路径：内容目录、版本化可选包、Video 档位目录、各服缓存副本。

    只列实际存在的条目。安装登记与摘要文件由调用方另行处理。
    """
    root = Path(game_dir)
    suffix = f"_{tier.upper()}"
    content = tier_content_dir(tier)
    video_name = SAVED_RESOURCES_VIDEO_DIR.rsplit("/", 1)[-1]
    paths: List[str] = []
    scopes = [""]
    diff_cache = root / SERVER_DIFF_CACHE_DIR
    if diff_cache.is_dir():
        scopes.extend(
            f"{SERVER_DIFF_CACHE_DIR}/{child.name}"
            for child in sorted(diff_cache.iterdir())
            if child.is_dir() and child.name not in SERVER_DIFF_CACHE_RESERVED
        )
    for scope in scopes:
        base = root / scope
        if (base / content).is_symlink() or (base / content).exists():
            paths.append(f"{scope}/{content}" if scope else content)
        saved = base / SAVED_RESOURCES_DIR
        if not saved.is_dir():
            continue
        for saved_dir in sorted(saved.iterdir()):
            if not saved_dir.is_dir():
                continue
            if saved_dir.name.lower() == video_name.lower():
                paths.extend(
                    entry.relative_to(root).as_posix()
                    for entry in sorted(saved_dir.iterdir())
                    if entry.is_dir() and entry.name.lower() == tier.lower()
                )
                continue
            paths.extend(
                entry.relative_to(root).as_posix()
                for entry in sorted(saved_dir.iterdir())
                if entry.name.upper().endswith(suffix)
            )
    return paths


def _tier_cache_key_pattern(tier: str) -> re.Pattern[str]:
    """摘要键的档位归属规则：内容目录、Saved 下的 _<TIER> 条目或 Video/<tier> 目录。

    按规则匹配而不是按目录是否存在，已删目录遗留的摘要键也能清掉。
    """
    content = re.escape(tier_content_dir(tier))
    saved = re.escape(SAVED_RESOURCES_DIR)
    suffix = re.escape(f"_{tier.upper()}")
    video = re.escape(f"{SAVED_RESOURCES_VIDEO_DIR}/{tier}")
    return re.compile(
        rf"^(?:{re.escape(SERVER_DIFF_CACHE_DIR)}/[^/]+/)?"
        rf"(?:{content}(?:/|$)|{saved}/[^/]+/[^/]*{suffix}(?:/|$)|(?i:{video})(?:/|$))"
    )


def _tier_footprint(paths: List[Path]) -> Tuple[int, int]:
    """档位路径的文件数与逻辑字节数；删除前拿来报告规模。"""
    files = 0
    logical = 0
    for path in paths:
        count, size = subtree_sizes(path)
        files += count
        logical += size
    return files, logical


def _freed_bytes(game_dir: Path, before: Optional[int]) -> Optional[int]:
    """删除后实际回到可用空间里的字节数；无法可靠读取时返回 None。

    btrfs 的释放要等事务提交，所以先同步文件系统再读可用空间。
    """
    if before is None:
        return None
    sync_filesystem(game_dir)
    after = free_bytes(game_dir)
    if after is None:
        return None
    return max(after - before, 0)


def remove_resource_tier(deps: ResourceDeps, tier: str) -> None:
    """删除该档位的全部落盘内容、各服缓存副本、摘要与安装记录。"""
    tier = deps._validate_tier(tier)
    selection = deps._read_resource_state()
    selection["versions"].pop(tier, None)
    selection["incomplete"] = [p for p in selection.get("incomplete", []) if p != tier]
    if selection["active_tier"] == tier:
        selection["active_tier"] = None
    deps._write_local_json(STATE, selection)
    cfg = deps._read_local_config()
    relatives = tier_owned_paths(deps.game_folder, tier)
    paths = [deps._managed_path(relative) for relative in relatives]
    legacy_cache = deps._managed_path(md5_cache_for_tier(tier))
    files, logical = _tier_footprint(paths)
    free_before = free_bytes(deps.game_folder)
    # 先撤销完整安装标记，即使删除中途失败也不谎报完整。
    deps._unregister_installed_tier(tier, cfg)
    try:
        for path in paths:
            if path.is_symlink() or not path.is_dir():
                path.unlink(missing_ok=True)
            else:
                shutil.rmtree(path)
        legacy_cache.unlink(missing_ok=True)
    except OSError as e:
        raise as_context(e, t("删除 {tier} 档位失败: {err}", tier=tier.upper(), err=e)) from e
    pattern = _tier_cache_key_pattern(tier)
    deps.md5_cache.drop_where(lambda key: pattern.match(key) is not None)
    deps.md5_cache.save()
    freed = _freed_bytes(deps.game_folder, free_before)
    if files:
        detail = t("共 {size}（{files} 个文件，含各服缓存副本）", size=human_size(logical), files=files)
        if freed:
            detail += t("，实际释放 {size}", size=human_size(freed))
        logger.info(t("已移除 {tier} 档位，{detail}", tier=tier.upper(), detail=detail))
    else:
        logger.info(t("已移除 {tier} 档位", tier=tier.upper()))


def remind_resource_tiers(deps: ResourceDeps) -> None:
    """仅提醒版本落后或更新中断的档位，同版本切服不重复警告。"""
    version = deps._read_local_config().get("version")
    outdated = [
        state["tier"]
        for state in deps.resource_tier_status()
        if (state["present"] or state["version"]) and (state["version"] != version or state["state"] == TIER_UNFINISHED)
    ]
    if outdated:
        logger.warning(
            t(
                "档位 {tiers} 未与版本 {version} 同步；请用 ww resource 查看，ww resource <tier> 校验修复",
                tiers=", ".join(state.upper() for state in outdated),
                version=version,
            )
        )
