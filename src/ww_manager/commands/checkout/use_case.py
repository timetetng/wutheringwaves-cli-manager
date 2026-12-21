"""ww checkout：在官服 / B 服之间切换，用本地差异缓存代替重新下载。

差异缓存只在官服↔B 服之间生效，只搬运 md5 不同的文件。涉及国际服的切换先走
.delta 的尾部差分，失败则回退全量同步。
"""

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple
from urllib.parse import quote, urljoin

from ww_manager.base import settings
from ww_manager.base.download import sweep_stale_temp
from ww_manager.base.errors import ConfigError, NetworkError, WWError, as_context
from ww_manager.base.fs import replace_with_file
from ww_manager.base.i18n import t
from ww_manager.base.paths import SERVER_DIFF_CACHE_VERSION
from ww_manager.base.paths import game_path as _game_path
from ww_manager.commands.checkout.cache import server_cache_path
from ww_manager.commands.checkout.delta import DeltaContext, DeltaServices, checkout_delta
from ww_manager.commands.checkout.policy import DEFAULT_CACHE_MODE, resolve_cache_mode
from ww_manager.config import DIFF_CACHE_SERVERS, SERVER_CONFIGS, parse_major_minor
from ww_manager.game.launcher import detect_server
from ww_manager.game.manifests import compute_diff_sets
from ww_manager.game.official import tier_manifest
from ww_manager.game.servers import channel_urls, fetch_channel_info, fetch_index, resources_base

logger = logging.getLogger("WW_Manager")


class CheckoutDeps(Protocol):
    """checkout 用到的管理器能力，只列它真正碰的东西。

    这是显式契约：改 WGameManager 的属性名而没同步这里，mypy 会报错，
    不会等到运行时才发现。
    """

    game_folder: Path
    server_type: str
    config: Dict[str, Any]
    md5_cache: Any
    diff_cache_dir: Path
    diff_cache_manifest: Path
    _launcher_info: Optional[Dict[str, Any]]
    _cdn_node: Optional[str]

    def _http_get_json(self, url: str) -> Optional[Any]: ...
    def current_server(self) -> str: ...
    def _detect_current_server(self) -> str: ...
    def _fetch_server_context(self, server: str, tier: Optional[str] = None) -> Dict[str, Any]: ...
    def _checkout_via_cache(
        self, src: str, dst: str, src_ctx: Dict[str, Any], dst_ctx: Dict[str, Any], *, force_space: bool = False
    ) -> None: ...
    def _server_cache_path(self, server: str, dest: str) -> Path: ...
    def _safe_md5(self, path: Path) -> Optional[str]: ...
    def _save_cache_manifest(self, manifest: Dict[str, Any]) -> None: ...
    def _load_cache_manifest(self) -> Dict[str, Any]: ...
    def _reset_diff_cache(self) -> None: ...
    def _backup_src_to_cache(self, src: str, dest: str, item: Optional[Dict[str, Any]] = None) -> None: ...
    def _isolate_src_only(self, src: str, dest: str) -> None: ...
    def _download_diff_dst(self, dst: str, to_download: Any, dst_ctx: Dict[str, Any], *, force_space: bool) -> int: ...
    def _batch_download(self, tasks: List[dict]) -> int: ...
    def _check_download_space(self, tasks: List[dict], force_space: bool = False) -> None: ...
    def _update_local_config(self, tier: Optional[str] = None, *, tier_switched: bool = True) -> None: ...
    def _managed_path(self, relative: str) -> Path: ...
    def _read_resource_state(self) -> Dict[str, Any]: ...
    def _record_resource_pack(self, pack: str, version: str, incomplete: bool = False) -> None: ...
    def resource_pack_version(self, pack: str) -> Optional[str]: ...
    def sync_files(
        self, force_check_md5: bool = False, tier: Optional[str] = None, force_space: bool = False
    ) -> None: ...


class _DeltaTransferAdapter:
    def __init__(self, deps: CheckoutDeps):
        self._deps = deps

    def download_diff(self, dst: str, to_download: Any, dst_ctx: Dict[str, Any], *, force_space: bool) -> int:
        return self._deps._download_diff_dst(dst, to_download, dst_ctx, force_space=force_space)

    def check_download_space(self, tasks: List[dict], force_space: bool = False) -> None:
        self._deps._check_download_space(tasks, force_space)


class _DeltaSourceAdapter:
    def __init__(self, deps: CheckoutDeps):
        self._deps = deps

    def isolate_source_only(self, src: str, dest: str) -> None:
        self._deps._isolate_src_only(src, dest)


class _DeltaConfigAdapter:
    def __init__(self, deps: CheckoutDeps):
        self._deps = deps

    def update_local_config(self, *, tier_switched: bool = True) -> None:
        self._deps._update_local_config(tier_switched=tier_switched)


def _delta_services(deps: CheckoutDeps) -> DeltaServices:
    return DeltaServices(
        context=DeltaContext(deps.game_folder, deps.diff_cache_dir, deps.md5_cache),
        transfer=_DeltaTransferAdapter(deps),
        source=_DeltaSourceAdapter(deps),
        config=_DeltaConfigAdapter(deps),
    )


def _save_md5_cache(deps: CheckoutDeps) -> None:
    """把本次切换算出的哈希写回磁盘；否则下次热切换仍会把大文件重算一遍。"""
    deps.md5_cache.save()


def checkout(
    deps: CheckoutDeps,
    target_server: str,
    force_sync: bool = False,
    force_space: bool = False,
    cache_mode: str = DEFAULT_CACHE_MODE,
):
    """切换服务器。

    官服/B服适用"差异缓存"切换：
    - 每次切换都请求两服索引的 md5 清单，算出差异文件集（同名 md5 不同 +
      仅某服存在的文件）。
    - 对每个差异文件，若本地缓存已存在且 md5 匹配目标服索引 -> 直接本地拷贝恢复；
      否则从 CDN 下载并回填缓存（首次/缓存失效必然要走 CDN）。
    - 同时把当前磁盘上的源服版本备份进缓存，保证切回源服时也能本地恢复。
    - 大版本更新（major.minor 变化，如 3.4 -> 3.5）时差异文件必然变化，重置清空缓存。

    涉及国际服(global) 的切换先尝试尾部差分：大 pak 的数据区通常相同，只按
    Range 取目标服的索引/哈希/尾部，存成可逆字节区间补丁；失败的文件退回整文件下载。
    --force-sync 强制走全量 md5 校验同步兜底。
    cache_mode 控制国际服本地缓存策略：full / patch / auto，见 delta。
    """
    if target_server not in SERVER_CONFIGS:
        raise ConfigError(t("无效的服务器类型: {server}", server=target_server))

    src = deps._detect_current_server()
    dst = target_server
    # 当前档位（HD 等）的包清单与公共清单是两份独立 index，切服必须一起对比，
    # 否则 pak 会被判成“全部不一致”，交给 sync 重下几十 GiB。
    tier = deps._read_resource_state().get("active_tier") or None

    participate = src in DIFF_CACHE_SERVERS and dst in DIFF_CACHE_SERVERS

    # 获取源服与目标服索引（源服用于对比差异与备份，目标服用于恢复/下载）
    logger.info(t("读取 {src} / {dst} 服资源 index...", src=src, dst=dst))
    src_ctx = deps._fetch_server_context(src, tier)
    dst_ctx = deps._fetch_server_context(dst, tier)

    # 让 self 指向目标服，供配置写入/后续使用
    deps.server_type = dst
    deps.config = SERVER_CONFIGS[dst]
    deps._launcher_info = dst_ctx["info"]
    deps._cdn_node = dst_ctx["cdn"]

    if src == dst:
        logger.info(t("当前已在 {dst} 服，无需切换差异文件", dst=dst))
        if force_sync:
            logger.info(t("检测到强制同步，执行全量校验同步..."))
            deps.sync_files(force_check_md5=True, force_space=force_space)
            _reset_stale_diff_cache(deps, dst_ctx.get("version"))
            _record_cache_major(deps, dst_ctx.get("version"))
        deps._update_local_config()
        _finish_checkout(deps, tier, dst_ctx)
        return

    if not force_sync and (src == "global" or dst == "global"):
        # 旧版本缓存已失效，先清掉再切换，释放的空间参与后续下载检查。
        _reset_stale_diff_cache(deps, dst_ctx.get("version"))
        try:
            checkout_delta(
                _delta_services(deps), src, dst, src_ctx, dst_ctx, force_space=force_space, cache_mode=cache_mode
            )
        except (WWError, OSError) as e:
            logger.warning(t("缓存应用未完成，退回原有流程: {e}", e=e))
        else:
            _record_cache_major(deps, dst_ctx.get("version"))
            _finish_checkout(deps, tier, dst_ctx)
            return

    if participate and not force_sync:
        deps._checkout_via_cache(src, dst, src_ctx, dst_ctx, force_space=force_space)
    else:
        label = t("非差异缓存适用(国际服)") if not participate else t("强制同步")
        logger.info(t("{src} -> {dst}: {label}，执行全量校验同步...", src=src, dst=dst, label=label))
        deps.sync_files(force_check_md5=True, force_space=force_space)
        deps._update_local_config()
        _reset_stale_diff_cache(deps, dst_ctx.get("version"))
        _record_cache_major(deps, dst_ctx.get("version"))
    _finish_checkout(deps, tier, dst_ctx)


def _finish_checkout(deps: CheckoutDeps, tier: Optional[str], dst_ctx: Dict[str, Any]) -> None:
    """切换成功后的收尾：档位覆盖提示、孤立下载中间文件清理、摘要缓存落盘。"""
    _note_tier_coverage(deps, tier, dst_ctx)
    sweep_stale_temp(deps.game_folder)
    _save_md5_cache(deps)


def resolve_checkout_cache_mode(
    deps: CheckoutDeps,
    target: str,
    explicit: Optional[str],
    *,
    ask: Callable[[], Optional[str]],
    interactive: bool,
) -> Optional[str]:
    """决定本次缓存策略；ask 由交互层提供，询问得到的选择写入用户配置。"""
    configured = settings.get("checkout.cache_mode") if settings.source("checkout.cache_mode") != "default" else None
    decision = resolve_cache_mode(
        current=deps.current_server(),
        target=target,
        explicit=explicit,
        configured=configured,
        interactive=interactive,
        ask=ask,
    )
    if decision.mode is not None and decision.save:
        try:
            settings.set_value("checkout.cache_mode", decision.mode)
        except ConfigError as e:
            logger.warning(t("缓存策略未保存: {err}", err=e))
    return decision.mode


# 差异缓存


def _detect_current_server(deps: CheckoutDeps) -> str:
    """从本地配置读取当前已安装服；读不到则回退 deps.server_type。"""
    # 与 game.launcher 共用同一个读取实现：这里多一层「回退到本次命令的 server_type」。
    return detect_server(deps.game_folder, None) or deps.server_type


def _tier_pack_entries(deps: CheckoutDeps, info: Dict[str, Any], cdn: str, tier: str) -> List[Dict[str, Any]]:
    """当前档位包的清单项（带逐条 URL），并入差异集。

    pak 在各服之间只差尾部几十字节，`tier_manifest` 归一化后交给差异集，
    大文件走 `checkout_delta` 的尾部差分，无需整包重下。
    """
    packs = info.get("resourcePacks")
    entry = packs.get(tier) if isinstance(packs, dict) else None
    if not isinstance(entry, dict):
        return []
    index = entry.get("indexFile")
    base = entry.get("baseUrl")
    version = entry.get("version")
    if not isinstance(index, str) or not index:
        return []
    if not isinstance(base, str) or not base:
        return []
    if not isinstance(version, str) or not version:
        return []
    manifest = deps._http_get_json(urljoin(cdn, index))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("resource"), list):
        raise NetworkError(t("无法下载 {tier} 档位清单", tier=tier.upper()))
    resources = tier_manifest(tier, manifest["resource"], version, deps._managed_path)
    prefix = urljoin(cdn, f"{base.strip('/')}/")
    return [{**item, "url": quote(urljoin(prefix, item["source"]), safe=":/")} for item in resources]


def _fetch_server_context(deps: CheckoutDeps, server: str, tier: Optional[str] = None) -> Dict[str, Any]:
    """获取指定服的索引上下文，独立于 deps.server_type。

    返回 {version, cdn, res_base, resource, info, tier_ok}。tier 不为空时把该档位包
    的清单并进 resource；取不到清单时退回只切公共资源，并把 tier_ok 置 False。
    """
    if server not in SERVER_CONFIGS:
        raise ConfigError(t("无效的服务器类型: {server}", server=server))
    cfg = SERVER_CONFIGS[server]
    info = fetch_channel_info(channel_urls(cfg), deps._http_get_json)
    if not info:
        raise NetworkError(t("无法获取 {server} 服启动器配置信息", server=server))
    default = info.get("default") or {}
    version = default.get("version", "")
    res_base = resources_base(info)
    index_result = fetch_index(info, deps._http_get_json)
    if not index_result:
        raise NetworkError(t("无法下载 {server} 服文件清单", server=server))
    cdn, idx = index_result
    resource = list(idx.get("resource", []))
    tier_ok = True
    if tier:
        try:
            tier_entries = _tier_pack_entries(deps, info, cdn, tier)
        except (NetworkError, ConfigError, WWError) as e:
            logger.warning(
                t(
                    "读取 {server} 服 {tier} 档位清单失败，本次只切换公共资源: {e}",
                    server=server,
                    tier=tier.upper(),
                    e=e,
                )
            )
            tier_entries, tier_ok = [], False
        if not tier_entries:
            logger.warning(t("{server} 服未提供 {tier} 档位清单，本次只切换公共资源", server=server, tier=tier.upper()))
            tier_ok = False
        resource.extend(tier_entries)
    return {
        "version": version,
        "cdn": cdn,
        "res_base": res_base,
        "resource": resource,
        "info": info,
        "tier_ok": tier_ok,
    }


def _note_tier_coverage(deps: CheckoutDeps, tier: Optional[str], dst_ctx: Dict[str, Any]) -> None:
    """没覆盖到档位包时必须把该档位记成未完成，否则状态会谎报已安装。"""
    if not tier or dst_ctx.get("tier_ok", True):
        return
    version = deps.resource_pack_version(tier) or dst_ctx.get("version", "") or ""
    deps._record_resource_pack(tier, version, incomplete=True)
    logger.warning(t("{tier} 档位包未纳入本次切换，已标记未完成；请运行 ww sync 补齐", tier=tier.upper()))


def _checkout_via_cache(deps: CheckoutDeps, src: str, dst: str, src_ctx, dst_ctx, *, force_space: bool = False) -> None:
    same, diff_or_new, only_src = compute_diff_sets(src_ctx["resource"], dst_ctx["resource"])

    # 大版本更新判定：major.minor 变化则重置清空差异缓存
    change = _major_change(deps._load_cache_manifest(), dst_ctx["version"])
    reset_cache = change is not None
    dst_map = {item["dest"]: item for item in dst_ctx["resource"]}
    pending = []
    for dest in diff_or_new:
        item = dst_map[dest]
        cache = deps._server_cache_path(dst, dest)
        if reset_cache or deps._safe_md5(cache) != item["md5"]:
            pending.append({"path": _game_path(deps.game_folder, dest), "size": int(item["size"])})
    # 在清缓存、备份或恢复第一个游戏文件之前拒绝明显不足的下载。
    deps._check_download_space(pending, force_space)
    if change is not None:
        _apply_major_reset(deps, change)

    logger.info(
        t(
            "分析 {src} ↔ {dst} 差异: 共享 {same}，差异 {diff}，仅 {src} 存在 {only}",
            src=src,
            dst=dst,
            same=len(same),
            diff=len(diff_or_new),
            only=len(only_src),
        )
    )

    # 1) 备份源服当前磁盘版本 + 恢复/收集目标服差异文件
    to_download = []  # (dest, size, md5)
    restored = 0
    src_map = {i["dest"]: i for i in src_ctx["resource"]}
    for d in diff_or_new:
        item = dst_map[d]
        deps._backup_src_to_cache(src, d, src_map.get(d))
        dst_cache = deps._server_cache_path(dst, d)
        if dst_cache.exists() and deps._safe_md5(dst_cache) == item["md5"]:
            # 缓存命中：本地恢复。用临时文件 + 原子替换，中断时不会留半截游戏文件。
            dest_path = _game_path(deps.game_folder, d)
            replace_with_file(dst_cache, dest_path)
            deps.md5_cache.set(dest_path, item["md5"])
            restored += 1
        else:
            to_download.append((d, item["size"], item["md5"]))

    # 2) 下载缺失/失效的目标服版本并回填缓存
    downloaded = deps._download_diff_dst(dst, to_download, dst_ctx, force_space=force_space)

    # 3) 隔离仅源服存在的文件（备份到缓存后从游戏目录移除）
    for d in only_src:
        deps._isolate_src_only(src, d)

    # 4) 记录缓存版本与大版本号
    _record_cache_major(deps, dst_ctx["version"])

    logger.info(
        t(
            "切换完成: 本地恢复 {restored}，下载 {downloaded}，隔离 {isolated}，共享 {same}",
            restored=restored,
            downloaded=downloaded,
            isolated=len(only_src),
            same=len(same),
        )
    )

    deps._update_local_config(tier_switched=dst_ctx.get("tier_ok", True))


def _load_cache_manifest(deps: CheckoutDeps) -> Dict[str, Any]:
    if deps.diff_cache_manifest.exists():
        try:
            with open(deps.diff_cache_manifest, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(t("读取差异缓存清单失败，将重建: {e}", e=e))
    return {}


def _save_cache_manifest(deps: CheckoutDeps, manifest: Dict[str, Any]) -> None:
    try:
        deps.diff_cache_dir.mkdir(parents=True, exist_ok=True)
        with open(deps.diff_cache_manifest, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(t("保存差异缓存清单失败: {e}", e=e))


def _reset_diff_cache(deps: CheckoutDeps) -> None:
    """大版本更新时清空整个 diff_cache（差异文件集必然变化）。

    这里会连带清掉国际服的 delta 补丁和完整文件缓存；它们都以 md5 为口径，
    清掉最多下一次重新生成，不能留旧版本文件混用。
    """
    try:
        if deps.diff_cache_dir.exists():
            shutil.rmtree(deps.diff_cache_dir, ignore_errors=True)
        logger.info(t("差异缓存已重置: {path}", path=deps.diff_cache_dir))
    except Exception as e:
        logger.error(t("重置差异缓存失败: {e}", e=e))


def _parse_major(version: Any) -> Optional[Tuple[int, int]]:
    """把版本字符串解析成 (major, minor)，不可解析时返回 None。"""
    if not isinstance(version, str):
        return None
    major = parse_major_minor(version)
    if major is None:
        return None
    return (int(major[0]), int(major[1]))


def _major_change(manifest: Dict[str, Any], version: Any) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """版本 major.minor 与缓存清单记录不一致时返回 (旧, 新)，无法判断时返回 None。"""
    new = _parse_major(version)
    if new is None:
        return None
    cached = manifest.get("major_minor") if isinstance(manifest, dict) else None
    if not isinstance(cached, (list, tuple)) or len(cached) != 2:
        return None
    if not all(isinstance(part, int) and not isinstance(part, bool) for part in cached):
        return None
    old = (int(cached[0]), int(cached[1]))
    return None if old == new else (old, new)


def _format_major(major: Tuple[int, int]) -> str:
    return ".".join(str(part) for part in major)


def _apply_major_reset(deps: CheckoutDeps, change: Tuple[Tuple[int, int], Tuple[int, int]]) -> None:
    """记录大版本变化日志并清空差异缓存。"""
    old, new = change
    logger.info(
        t(
            "检测到大版本更新 {old} -> {new}，重置差异缓存...",
            old=_format_major(old),
            new=_format_major(new),
        )
    )
    deps._reset_diff_cache()


def _reset_stale_diff_cache(deps: CheckoutDeps, version: Any) -> bool:
    """版本 major.minor 与缓存清单记录不同时清空整个差异缓存，返回是否执行了重置。"""
    change = _major_change(deps._load_cache_manifest(), version)
    if change is None:
        return False
    _apply_major_reset(deps, change)
    return True


def _record_cache_major(deps: CheckoutDeps, version: Any) -> None:
    """把本次切换到的版本 major.minor 写进缓存清单，供后续大版本判定。"""
    manifest = deps._load_cache_manifest()
    if not isinstance(manifest, dict):
        manifest = {}
    manifest["version"] = SERVER_DIFF_CACHE_VERSION
    major = _parse_major(version)
    if major is not None:
        manifest["major_minor"] = list(major)
    deps._save_cache_manifest(manifest)


def _server_cache_path(deps: CheckoutDeps, server: str, dest: str) -> Path:
    """某服某文件的缓存路径：<cache_dir>/<server>/<rel_path>"""
    return server_cache_path(deps.diff_cache_dir, server, dest)


def _safe_md5(deps: CheckoutDeps, path: Path) -> Optional[str]:
    if not path.exists() or not path.is_file():
        return None
    # MD5Cache 用 (mtime, ctime, size) 判新鲜；切换后新文件会写回缓存，
    # 下一次双向切换不必再把整棵资源树重算一遍。
    return deps.md5_cache.get(path)


def _backup_src_to_cache(deps: CheckoutDeps, src: str, dest: str, item: Optional[Dict[str, Any]] = None) -> None:
    """把当前磁盘上的源服版本备份进缓存，供切回源服时快速恢复。

    缓存存在时按清单 md5 判断是否有效；重建前确认游戏目录里的文件确实是源服版本。
    """
    game_path = _game_path(deps.game_folder, dest)
    if not game_path.is_file():
        return
    cache_path = deps._server_cache_path(src, dest)
    expected = (item or {}).get("md5")
    if cache_path.is_file() and deps._safe_md5(cache_path) == expected:
        return  # 缓存有效
    if expected and deps._safe_md5(game_path) != expected:
        return  # 游戏里已是别的版本，没有可备份的源服内容
    replace_with_file(game_path, cache_path)
    logger.debug(t("已备份源服版本: {dest} -> {cache}", dest=dest, cache=cache_path))


def _isolate_src_only(deps: CheckoutDeps, src: str, dest: str) -> None:
    """仅源服存在的文件：切到目标服后不再需要，备份进缓存并从游戏目录移除。"""
    game_path = _game_path(deps.game_folder, dest)
    if not game_path.is_file():
        return
    cache_path = deps._server_cache_path(src, dest)
    if not cache_path.is_file():
        replace_with_file(game_path, cache_path)
    try:
        os.remove(game_path)
    except OSError as e:
        raise as_context(e, t("隔离源服文件失败 {path}: {e}", path=game_path, e=e)) from e
    deps.md5_cache.clear(game_path)
    logger.debug(t("已隔离仅 {src} 存在的文件: {dest}", src=src, dest=dest))


def _download_diff_dst(deps: CheckoutDeps, dst: str, to_download, dst_ctx, *, force_space: bool = False) -> int:
    """下载目标服差异文件到游戏目录并回填缓存。to_download: (dest, size, md5)。"""
    if not to_download:
        return 0
    total = sum(t[1] for t in to_download)
    logger.debug(t("待下载差异文件: {count} 个，{size} MiB", count=len(to_download), size=f"{total / 1024 / 1024:.2f}"))

    tasks = []
    url_by_dest = {item["dest"]: item["url"] for item in (dst_ctx.get("resource") or []) if item.get("url")}
    for d, size, _md5 in to_download:
        # 档位包有自己的 baseUrl，清单项自带完整 URL；公共资源按索引的 CDN+基础路径拼。
        url = url_by_dest.get(d) or quote(urljoin(dst_ctx["cdn"], f"{dst_ctx['res_base']}/{d}"), safe=":/")
        tasks.append(
            {
                "url": url,
                "path": _game_path(deps.game_folder, d),
                "size": size,
                "md5": _md5,
                "_dest": d,
            }
        )

    deps._check_download_space(tasks, force_space)
    failed = deps._batch_download(tasks)
    # 失败也要先把已经下好的回填缓存：切换本身不登记，但这几个文件不用再下第二遍。
    for task in tasks:
        d = task["_dest"]
        if deps._safe_md5(task["path"]) == task["md5"]:
            replace_with_file(task["path"], deps._server_cache_path(dst, d))
    if failed:
        raise NetworkError(t("差异资源下载失败，未登记服务器切换；请重试"))
    return len(tasks)
