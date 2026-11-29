"""ww resource：SD / HD / UHD 档位包的安装、校验、切换与移除。

函数第一个参数是 :class:`ResourceDeps`：档位逻辑需要管理器提供什么，写在协议里，
不靠继承猜。``core.WGameManager`` 保留同名的一行委托，所以
``manager.download_resource_tier(...)``、``patch.object(manager, "_prepare_resource_tier")``
这些既有接缝照旧有效。

只读与写入严格分开：``resource_tier_status`` / ``resource_menu_data`` 不联网、不改记录；
只有确认要改动时才清除安装标记、下载并重新登记。目录存在从不等于完整安装——
完整性只认 ``STATE`` 里的版本记录与官方启动器记录两处一致。
"""

import json
import logging
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol
from urllib.parse import quote, urljoin

from ww_manager.base.errors import ConfigError, NetworkError, WWError, as_context
from ww_manager.base.paths import (
    LAUNCHER_CONFIG,
    STATE,
    md5_cache_for_tier,
    tier_content_dir,
    tier_marker,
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


def current_resource_tier(deps: ResourceDeps) -> str:
    tier = deps._read_resource_state()["active_tier"]
    if tier is None:
        raise ConfigError("当前档位已被移除，请先运行 ww resource <tier> 选择档位")
    return tier


def resource_pack_version(deps: ResourceDeps, pack: str) -> Optional[str]:
    state = deps._read_resource_state()
    versions = state["versions"]
    if pack in versions and (pack != "common" or state.get("common_server") == deps.server_type):
        return versions[pack]
    cfg = deps._read_local_config()
    if pack == "common" or (pack == "hd" and state["active_tier"] == "hd"):
        # 旧安装默认 HD；显式选择其它档位后不能假定 HD 也已安装。
        return cfg.get("version")
    record = cfg.get("bundles", {}).get(pack.upper(), {})
    marker = deps._managed_path(tier_marker(pack))
    try:
        data = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
        if (
            isinstance(data, dict)
            and isinstance(record, dict)
            and data.get("packName") == pack
            and data.get("version") == record.get("version")
        ):
            return record.get("version")
    except (OSError, ValueError):
        pass
    return None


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
        cache = MD5Cache(deps._managed_path(md5_cache_for_tier(tier)), deps.game_folder)
    entries = [
        (item["dest"], deps._managed_path(item["dest"]), int(item["size"]), item["md5"])
        for item in prepared["resources"]
    ]
    if force_check_md5:
        for _, path, _, _ in entries:
            cache.clear(path)
    status = check_files(entries, cache=cache, progress=progress, description=f"校验 {tier.upper()} 档位")
    tasks = []
    for item in prepared["resources"]:
        if status.get(item["dest"]) == "ok":
            continue
        source = f"{prepared['base'].strip('/')}/{item['source']}"
        tasks.append(
            {
                "url": quote(urljoin(prepared["cdn"], source), safe=":/"),
                "path": deps._managed_path(item["dest"]),
                "size": item["size"],
                "md5": item["md5"],
            }
        )
    return tasks


def _tier_is_current(states: Dict[str, dict], tier: str, version: str) -> bool:
    """按已取到的档位状态表判断（状态表的读取含读 marker 与配置，不要每档位重读一次）。"""
    state = states.get(tier) or {}
    return state.get("state") == TIER_INSTALLED and state.get("version") == version


def resource_menu_data(deps: ResourceDeps) -> List[dict]:
    """只读获取官方清单与本地情况；不保存哈希缓存或改变安装记录。"""
    states = {s["tier"]: s for s in deps.resource_tier_status()}
    bundle = deps.get_bundle_config()
    logger.info("正在读取各档位清单与本地文件，首次可能需要一些时间...")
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


def select_resource_tier(deps: ResourceDeps, tier: str, prepared: dict, force_space: bool = False) -> None:
    """菜单确认：同版本完整登记仅切换默认；其它情况校验、修复后选定。"""
    tier = deps._validate_tier(tier)
    if _tier_is_current({s["tier"]: s for s in deps.resource_tier_status()}, tier, prepared["version"]):
        state = deps._read_resource_state()
        state["active_tier"] = tier
        deps._write_local_json(STATE, state)
        logger.info(f"已选定 {tier.upper()} 默认档位（未重复校验）；游戏仍需以 -krqlv={tier} 启动")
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
        raise ConfigError("资源档位配置必须为 JSON 对象")
    packs = bundle.get("resourcePacks") or {}
    if not isinstance(packs, dict):
        raise ConfigError("resourcePacks 必须为 JSON 对象")
    bundles = bundle.get("bundles", {})
    if not isinstance(bundles, dict) or not isinstance(bundles.get(tier.upper(), {}), dict):
        raise ConfigError("bundles 档位登记配置错误")
    if tier not in packs:
        raise ConfigError(f"当前渠道不提供 {tier} 档位包，可用: {', '.join(packs) or '无'}")
    pack = packs[tier]
    if not isinstance(pack, dict):
        raise ConfigError("档位配置必须为 JSON 对象")
    try:
        version = pack["version"]
        base = pack["baseUrl"]
        index = pack["indexFile"]
        if not all(isinstance(v, str) and v for v in (version, base, index)):
            raise ValueError("档位版本、资源路径或清单地址为空")
        nodes = [n for n in bundle.get("cdnList", []) if n.get("K1") == 1 and n.get("K2") == 1]
        if not nodes:
            raise ValueError("没有可用的 CDN 节点")
        cdn = max(nodes, key=lambda n: n["P"])["url"]
    except (KeyError, TypeError, ValueError) as e:
        raise ConfigError(f"档位配置错误: {e}") from e
    manifest = deps._http_get_json(urljoin(cdn, index))
    if not isinstance(manifest, dict):
        raise NetworkError("无法下载资源档位清单")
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
) -> None:
    bundle, version = prepared["bundle"], prepared["version"]
    resources = prepared["resources"]
    cfg = deps._read_local_config()
    cache_path = deps._managed_path(md5_cache_for_tier(tier))
    if cache is None:
        cache = MD5Cache(cache_path, deps.game_folder)
    if tasks is None:
        logger.info(f"正在校验 {tier.upper()} v{version}: {len(resources)} 个文件")
        tasks = deps._resource_download_tasks(tier, prepared, force_check_md5, cache=cache)
    deps._check_download_space(tasks, force_space)
    deps.game_folder.mkdir(parents=True, exist_ok=True)
    if tasks:
        # 正式文件即将改变，旧安装标记不能继续宣称该档位完整。
        deps._record_resource_pack(tier, deps.resource_pack_version(tier) or version, incomplete=True)
        deps._unregister_installed_tier(tier, cfg)
        failed = deps._batch_download(tasks, cache=cache)
        if failed:
            cache.save()
            raise NetworkError(f"{failed} 个文件下载失败，{tier} 档位未完成；请重跑 ww resource {tier} 续传")

    # 对所有正式文件校验，确保下载器结果与清单一致后才清理、登记。
    # 刚下载的文件命中下载器回填的摘要，这里只比大小，不再重读一遍大盘。
    status = check_files(
        [(item["dest"], deps._managed_path(item["dest"]), int(item["size"]), item["md5"]) for item in resources],
        cache=cache,
        description=f"复核 {tier.upper()} 档位",
    )
    bad = next((dest for dest, state in status.items() if state != "ok"), None)
    if bad is not None:
        deps._unregister_installed_tier(tier, cfg)
        cache.save()
        raise NetworkError(f"档位文件校验失败: {bad}")
    deps._cleanup_tier_stale_files(tier, resources, cache)
    cache.save()
    deps._register_installed_tier(tier, version, bundle)
    deps._record_resource_pack(tier, version)
    state = deps._read_resource_state()
    state["active_tier"] = tier
    deps._write_local_json(STATE, state)
    logger.info(f"{tier.upper()} 档位已验证并设为工具当前档位。游戏仍需以 -krqlv={tier} 启动。")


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
                logger.debug(f"已清理档位旧文件: {relative}")
            cache.clear(path)
        except OSError as e:
            raise as_context(e, f"清理档位旧文件失败 {relative}: {e}") from e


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


def _unregister_installed_tier(deps: ResourceDeps, tier: str, cfg: Dict[str, Any]) -> None:
    """使残缺档位不再保留有效安装标记，不影响其它档位和基础版本。"""
    marker = deps._managed_path(tier_marker(tier))
    try:
        marker.unlink(missing_ok=True)
    except OSError as e:
        raise ConfigError(f"移除档位版本标记失败: {e}") from e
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
        marker = deps._managed_path(tier_marker(tier))
        directory = deps._managed_path(tier_content_dir(tier))
        try:
            data = json.loads(marker.read_text(encoding="utf-8")) if marker.is_file() else {}
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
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


def remove_resource_tier(deps: ResourceDeps, tier: str) -> None:
    """删除用户明确选择的整个档位目录、独立缓存及两处安装记录。"""
    tier = deps._validate_tier(tier)
    selection = deps._read_resource_state()
    selection["versions"].pop(tier, None)
    selection["incomplete"] = [p for p in selection.get("incomplete", []) if p != tier]
    if selection["active_tier"] == tier:
        selection["active_tier"] = None
    deps._write_local_json(STATE, selection)
    cfg = deps._read_local_config()
    directory = deps._managed_path(tier_content_dir(tier))
    cache = deps._managed_path(md5_cache_for_tier(tier))
    deps._managed_path(tier_marker(tier))
    # 先撤销完整安装标记，即使删除中途失败也不谎报完整。
    deps._unregister_installed_tier(tier, cfg)
    try:
        if directory.exists():
            shutil.rmtree(directory)
        cache.unlink(missing_ok=True)
    except OSError as e:
        raise as_context(e, f"删除 {tier.upper()} 档位失败: {e}") from e
    logger.info(f"已移除 {tier.upper()} 档位；其它档位与基础资源未修改")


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
            f"档位 {', '.join(t.upper() for t in outdated)} 未确认与基础版本 {version} 同步；"
            "请用 ww resource 查看，ww resource <tier> 校验修复"
        )
