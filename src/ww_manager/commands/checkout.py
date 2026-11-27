"""ww checkout：在官服 / B 服之间切换，尽量用本地差异缓存代替重新下载。

函数第一个参数是 :class:`CheckoutDeps`：checkout 需要管理器提供什么，写在协议里，
不靠继承猜。``core.WGameManager`` 保留同名的一行委托，所以
``patch.object(manager, "_fetch_server_context")`` 这类方法级接缝照旧有效。

差异缓存只在官服↔B 服之间生效：两服共享大部分文件，切换时只搬运 md5 不同的部分。
国际服文件集几乎全异，直接回退到全量校验同步。
"""

import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol
from urllib.parse import quote, urljoin

from ww_manager.base.errors import ConfigError, NetworkError, WWError
from ww_manager.base.paths import LAUNCHER_CONFIG, SERVER_DIFF_CACHE_VERSION
from ww_manager.base.paths import resource_rel_path as _resource_rel_path
from ww_manager.base.verify import safe_file_md5
from ww_manager.config import APPID_TO_SERVER, DIFF_CACHE_SERVERS, SERVER_CONFIGS, parse_major_minor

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
    def _normalize_channel_index(self, data: Dict[str, Any]) -> Dict[str, Any]: ...
    def _detect_current_server(self) -> str: ...
    def _fetch_server_context(self, server: str) -> Dict[str, Any]: ...
    def _checkout_via_cache(
        self, src: str, dst: str, src_ctx: Dict[str, Any], dst_ctx: Dict[str, Any], *, force_space: bool = False
    ) -> None: ...
    def _server_cache_path(self, server: str, dest: str) -> Path: ...
    def _safe_md5(self, path: Path) -> Optional[str]: ...
    def _save_cache_manifest(self, manifest: Dict[str, Any]) -> None: ...
    def _load_cache_manifest(self) -> Dict[str, Any]: ...
    def _reset_diff_cache(self) -> None: ...
    def _backup_src_to_cache(self, src: str, dest: str) -> None: ...
    def _isolate_src_only(self, src: str, dest: str) -> None: ...
    def _download_diff_dst(self, dst: str, to_download: Any, dst_ctx: Dict[str, Any], *, force_space: bool) -> int: ...
    def _batch_download(self, tasks: List[dict]) -> int: ...
    def _check_download_space(self, tasks: List[dict], force_space: bool = False) -> None: ...
    def _read_local_config(self) -> Dict[str, Any]: ...
    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None: ...
    def _update_local_config(self, tier: Optional[str] = None) -> None: ...
    def sync_files(
        self, force_check_md5: bool = False, tier: Optional[str] = None, force_space: bool = False
    ) -> None: ...


def checkout(deps: CheckoutDeps, target_server: str, force_sync: bool = False, force_space: bool = False):
    """切换服务器。

    官服/B服适用"差异缓存"切换：
    - 每次切换都请求两服索引的 md5 清单，算出差异文件集（同名 md5 不同 +
      仅某服存在的文件）。
    - 对每个差异文件，若本地缓存已存在且 md5 匹配目标服索引 -> 直接本地拷贝恢复；
      否则从 CDN 下载并回填缓存（首次/缓存失效必然要走 CDN）。
    - 同时把当前磁盘上的源服版本备份进缓存，保证切回源服时也能本地恢复。
    - 大版本更新（major.minor 变化，如 3.4 -> 3.5）时差异文件必然变化，重置清空缓存。

    国际服(global) 文件集与国服几乎全异，不适用差异缓存，回退到全量校验同步。
    --force-sync 强制走全量 md5 校验同步兜底。
    """
    if target_server not in SERVER_CONFIGS:
        raise ConfigError(f"无效的服务器类型: {target_server}")

    src = deps._detect_current_server()
    dst = target_server

    participate = src in DIFF_CACHE_SERVERS and dst in DIFF_CACHE_SERVERS

    # 获取源服与目标服索引（源服用于对比差异与备份，目标服用于恢复/下载）
    src_ctx = deps._fetch_server_context(src)
    dst_ctx = deps._fetch_server_context(dst)

    # 让 self 指向目标服，供配置写入/后续使用
    deps.server_type = dst
    deps.config = SERVER_CONFIGS[dst]
    deps._launcher_info = dst_ctx["info"]
    deps._cdn_node = dst_ctx["cdn"]

    if src == dst:
        logger.info(f"当前已在 {dst} 服，无需切换差异文件")
        if force_sync:
            logger.info("检测到强制同步，执行全量校验同步...")
            deps.sync_files(force_check_md5=True, force_space=force_space)
        deps._update_local_config()
        return

    if participate and not force_sync:
        deps._checkout_via_cache(src, dst, src_ctx, dst_ctx, force_space=force_space)
    else:
        label = "非差异缓存适用(国际服)" if not participate else "强制同步"
        logger.info(f"{src} -> {dst}: {label}，执行全量校验同步...")
        deps.sync_files(force_check_md5=True, force_space=force_space)
        deps._update_local_config()


# 差异缓存


def _detect_current_server(deps: CheckoutDeps) -> str:
    """从本地配置读取当前已安装服；读不到则回退 deps.server_type。"""
    cfg_file = deps.game_folder / LAUNCHER_CONFIG
    if cfg_file.exists():
        try:
            d = json.loads(cfg_file.read_text(encoding="utf-8"))
            srv = APPID_TO_SERVER.get(d.get("appId"))
            if srv:
                return srv
        except Exception:
            pass
    return deps.server_type


def _fetch_server_context(deps: CheckoutDeps, server: str) -> Dict[str, Any]:
    """获取指定服的索引上下文，独立于 deps.server_type。

    返回 {version, cdn, res_base, resource, info}。
    """
    if server not in SERVER_CONFIGS:
        raise ConfigError(f"无效的服务器类型: {server}")
    cfg = SERVER_CONFIGS[server]
    info = None
    # api_urls 是可选的备用入口列表；统一成字符串再遍历，别把元组里的类型漏进来。
    urls = [str(u) for u in (cfg.get("api_urls") or (cfg["api_url"],))]
    for url in urls:
        data = deps._http_get_json(url)
        if isinstance(data, dict) and (data.get("default") or data.get("resourcePacks")):
            info = deps._normalize_channel_index(data)
            break
    if not info:
        raise NetworkError(f"无法获取 {server} 服启动器配置信息")
    default = info.get("default") or {}
    version = default.get("version", "")
    nodes = default.get("cdnList", [])
    valid = [n for n in nodes if n.get("K1") == 1 and n.get("K2") == 1]
    if not valid:
        raise NetworkError(f"{server} 服没有可用的 CDN 节点")
    cdn = max(valid, key=lambda x: x["P"])["url"]
    res_base = (default.get("resourcesBasePath") or default.get("baseUrl") or "").rstrip("/")
    uri = (default.get("config") or {}).get("indexFile")
    if not uri:
        raise NetworkError(f"{server} 服配置缺少文件清单地址")
    idx = deps._http_get_json(urljoin(cdn, uri))
    if not idx:
        raise NetworkError(f"无法下载 {server} 服文件清单")
    return {
        "version": version,
        "cdn": cdn,
        "res_base": res_base,
        "resource": idx.get("resource", []),
        "info": info,
    }


def compute_diff_sets(src_res: List[Dict], dst_res: List[Dict]):
    """对比两服文件清单。

    返回 (same, diff_or_new, only_src)：
     - same:        两服同名且 md5 相同（共享文件，无需处理）
     - diff_or_new: 目标服需要的版本文件（同名 md5 不同 或 仅目标服存在）
     - only_src:    仅源服存在（切到目标服后应隔离/移除）
    """
    src_map = {i["dest"]: i for i in src_res}
    dst_map = {i["dest"]: i for i in dst_res}
    same, diff_or_new, only_src = [], [], []
    for d in set(src_map) | set(dst_map):
        s = src_map.get(d)
        t = dst_map.get(d)
        if t is None:
            only_src.append(d)
        elif s is None or s["md5"] != t["md5"]:
            diff_or_new.append(d)
        else:
            same.append(d)
    return same, diff_or_new, only_src


def _checkout_via_cache(deps: CheckoutDeps, src: str, dst: str, src_ctx, dst_ctx, *, force_space: bool = False) -> None:
    same, diff_or_new, only_src = compute_diff_sets(src_ctx["resource"], dst_ctx["resource"])

    # 大版本更新判定：major.minor 变化则重置清空差异缓存
    major = parse_major_minor(dst_ctx["version"])
    manifest = deps._load_cache_manifest()
    cached_major = tuple(manifest.get("major_minor") or ())
    reset_cache = bool(major and cached_major and tuple(major) != cached_major)
    dst_map = {item["dest"]: item for item in dst_ctx["resource"]}
    pending = []
    for dest in diff_or_new:
        item = dst_map[dest]
        cache = deps._server_cache_path(dst, dest)
        if reset_cache or deps._safe_md5(cache) != item["md5"]:
            pending.append({"path": deps.game_folder / _resource_rel_path(dest), "size": int(item["size"])})
    # 在清缓存、备份或恢复第一个游戏文件之前拒绝明显不足的下载。
    deps._check_download_space(pending, force_space)
    if reset_cache and major is not None:
        old = ".".join(map(str, cached_major))
        new = ".".join(map(str, major))
        logger.info(f"检测到大版本更新 {old} -> {new}，重置差异缓存...")
        deps._reset_diff_cache()
        manifest = deps._load_cache_manifest()

    logger.info(f"分析 {src} ↔ {dst} 差异: 共享 {len(same)}，差异 {len(diff_or_new)}，仅{src}存在 {len(only_src)}")

    # 1) 备份源服当前磁盘版本 + 恢复/收集目标服差异文件
    to_download = []  # (dest, size, md5)
    restored = 0
    dst_map = {i["dest"]: i for i in dst_ctx["resource"]}
    for d in diff_or_new:
        item = dst_map[d]
        deps._backup_src_to_cache(src, d)
        dst_cache = deps._server_cache_path(dst, d)
        if dst_cache.exists() and deps._safe_md5(dst_cache) == item["md5"]:
            # 缓存命中：本地恢复
            dest_path = deps.game_folder / _resource_rel_path(d)
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dst_cache, dest_path)
            deps.md5_cache.clear(dest_path)
            restored += 1
        else:
            to_download.append((d, item["size"], item["md5"]))

    # 2) 下载缺失/失效的目标服版本并回填缓存
    downloaded = deps._download_diff_dst(dst, to_download, dst_ctx, force_space=force_space)

    # 3) 隔离仅源服存在的文件（备份到缓存后从游戏目录移除）
    for d in only_src:
        deps._isolate_src_only(src, d)

    # 4) 记录缓存版本与大版本号
    manifest["version"] = SERVER_DIFF_CACHE_VERSION
    if major:
        manifest["major_minor"] = list(major)
    deps._save_cache_manifest(manifest)

    logger.info(f"切换完成: 本地恢复 {restored}，下载 {downloaded}，隔离 {len(only_src)}，共享 {len(same)}")

    deps._update_local_config()


def _load_cache_manifest(deps: CheckoutDeps) -> Dict[str, Any]:
    if deps.diff_cache_manifest.exists():
        try:
            with open(deps.diff_cache_manifest, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"读取差异缓存清单失败，将重建: {e}")
    return {}


def _save_cache_manifest(deps: CheckoutDeps, manifest: Dict[str, Any]) -> None:
    try:
        deps.diff_cache_dir.mkdir(parents=True, exist_ok=True)
        with open(deps.diff_cache_manifest, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
    except Exception as e:
        logger.error(f"保存差异缓存清单失败: {e}")


def _reset_diff_cache(deps: CheckoutDeps) -> None:
    """大版本更新时清空整个差异缓存目录（差异文件集必然变化）。"""
    try:
        if deps.diff_cache_dir.exists():
            shutil.rmtree(deps.diff_cache_dir, ignore_errors=True)
        logger.info(f"差异缓存已重置: {deps.diff_cache_dir}")
    except Exception as e:
        logger.error(f"重置差异缓存失败: {e}")


def _server_cache_path(deps: CheckoutDeps, server: str, dest: str) -> Path:
    """某服某文件的缓存路径：<cache_dir>/<server>/<rel_path>"""
    return deps.diff_cache_dir / server / _resource_rel_path(dest)


def _safe_md5(deps: CheckoutDeps, path: Path) -> Optional[str]:
    if not path.exists() or not path.is_file():
        return None
    return safe_file_md5(path)


def _backup_src_to_cache(deps: CheckoutDeps, src: str, dest: str) -> None:
    """把当前磁盘上的源服版本备份进缓存，供切回源服时秒级恢复。"""
    game_path = deps.game_folder / _resource_rel_path(dest)
    if not game_path.is_file():
        return
    cache_path = deps._server_cache_path(src, dest)
    if cache_path.is_file():
        return  # 已缓存
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(game_path, cache_path)
    logger.debug(f"已备份源服版本: {dest} -> {cache_path}")


def _isolate_src_only(deps: CheckoutDeps, src: str, dest: str) -> None:
    """仅源服存在的文件：切到目标服后不再需要，备份进缓存并从游戏目录移除。"""
    game_path = deps.game_folder / _resource_rel_path(dest)
    if not game_path.is_file():
        return
    cache_path = deps._server_cache_path(src, dest)
    if not cache_path.is_file():
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(game_path, cache_path)
    try:
        os.remove(game_path)
    except OSError as e:
        raise WWError(f"隔离源服文件失败 {game_path}: {e}") from e
    deps.md5_cache.clear(game_path)
    logger.debug(f"已隔离仅{src}存在的文件: {dest}")


def _download_diff_dst(deps: CheckoutDeps, dst: str, to_download, dst_ctx, *, force_space: bool = False) -> int:
    """下载目标服差异文件到游戏目录并回填缓存。to_download: (dest, size, md5)。"""
    if not to_download:
        return 0
    total = sum(t[1] for t in to_download)
    logger.debug(f"待下载差异文件: {len(to_download)} 个，{total / 1024 / 1024:.2f} MiB")

    tasks = []
    for d, size, _md5 in to_download:
        url = urljoin(dst_ctx["cdn"], f"{dst_ctx['res_base']}/{d}")
        tasks.append(
            {
                "url": quote(url, safe=":/"),
                "path": deps.game_folder / _resource_rel_path(d),
                "size": size,
                "md5": _md5,
                "_dest": d,
            }
        )

    deps._check_download_space(tasks, force_space)
    if deps._batch_download(tasks):
        raise NetworkError("差异资源下载失败，未登记服务器切换；请重试")

    # 回填目标服缓存
    for t in tasks:
        d = t["_dest"]
        cache_path = deps._server_cache_path(dst, d)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(t["path"], cache_path)
    return len(tasks)
