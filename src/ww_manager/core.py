# core.py
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from rich.progress import (
    Progress,
)

from ww_manager.base.disk_usage import directory_usage, human_size
from ww_manager.base.download import (
    DownloadSpaceError,
    available_disk_space,
    batch_download,
    check_space_requirement,
    format_bytes,
    space_shortage,
)
from ww_manager.base.errors import (
    ConfigError,
    DiskSpaceError,
    IncrementalError,
    NetworkError,
    WWError,
)
from ww_manager.base.fs import Workspace
from ww_manager.base.http import request_json
from ww_manager.base.i18n import t
from ww_manager.base.paths import (
    CHECKOUT_CACHE_MODE,
    LAUNCHER_CONFIG,
    MD5_CACHE,
    SERVER_DIFF_CACHE_DIR,
    SERVER_DIFF_CACHE_MANIFEST,
    STATE,
    md5_cache_for_tier,
    tier_marker,
)
from ww_manager.commands import incremental as incremental_cmd
from ww_manager.commands import resource as resource_cmd
from ww_manager.commands import sync as sync_cmd
from ww_manager.commands.checkout import api as checkout_api
from ww_manager.commands.checkout.policy import CACHE_MODES
from ww_manager.config import (
    SERVER_CONFIGS,
    resource_config_urls,
)
from ww_manager.game.hashes import MD5Cache
from ww_manager.game.official import base_manifest, normalize_channel_index, tier_manifest
from ww_manager.game.servers import channel_urls, fetch_channel_info, fetch_index, pick_cdn_node
from ww_manager.game.tiers import DEFAULT_TIER, RESOURCE_TIERS, validate_tier
from ww_manager.ui.progress import create_download_progress

logger = logging.getLogger("WW_Manager")


def _gib(size: int) -> str:
    return f"{size / 1024**3:.2f} GiB"


# 兼容重导出：cli 与既有测试仍从 core 取这些异常类型。
__all__ = [
    "ConfigError",
    "DiskSpaceError",
    "IncrementalError",
    "NetworkError",
    "WGameManager",
    "WWError",
]


# --- 核心管理器 ---
class WGameManager:
    def __init__(self, game_folder: Path, server_type: str):
        if server_type not in SERVER_CONFIGS:
            raise ConfigError(t("无效的服务器类型: {server}", server=server_type))

        self.game_folder = game_folder.resolve()
        self.server_type = server_type
        self.config = SERVER_CONFIGS[server_type]
        self._workspace: Optional[Workspace] = None
        # 升级到新布局后第一次创建管理器就把旧版散在根目录的托管文件搬进 .ww_manager/。
        # 只移动本工具写过的文件，见 Workspace.migrate。
        self.workspace.migrate()

        self.md5_cache = MD5Cache(self.game_folder / MD5_CACHE, self.game_folder)
        # 旧版按档位分开存的摘要并进这一本：切服写入的摘要也让 sync 直接命中，
        # 否则每次切服后都要把整棵资源树重新哈希一遍。
        self.md5_cache.absorb(self._managed_path(md5_cache_for_tier(t)) for t in RESOURCE_TIERS)

        # 服务器差异缓存目录（游戏目录内集中管理）
        self.diff_cache_dir = self.game_folder / SERVER_DIFF_CACHE_DIR
        self.diff_cache_manifest = self.diff_cache_dir / SERVER_DIFF_CACHE_MANIFEST

        self._launcher_info: Optional[Dict[str, Any]] = None
        self._cdn_node: Optional[str] = None
        self._game_index: Optional[Dict[str, Any]] = None

    @property
    def workspace(self) -> Workspace:
        """游戏目录的受限视图。

        game_folder 是可替换的普通属性（测试与部分调用方会直接赋值），所以这里
        按当前值惰性重建，避免缓存的 Workspace 指向旧目录。
        """
        if self._workspace is None or self._workspace.root != Path(self.game_folder).resolve():
            self._workspace = Workspace(self.game_folder)
            self._workspace.migrate()
        return self._workspace

    @property
    def launcher_info(self):
        if not self._launcher_info:
            logger.info(t("正在获取 {server} 服配置...", server=self.server_type))
            info = fetch_channel_info(channel_urls(self.config), self._http_get_json)
            if not info:
                raise NetworkError(t("无法获取启动器配置信息"))
            self._launcher_info = info
        return self._launcher_info

    @property
    def cdn_node(self):
        if not self._cdn_node:
            if not self._game_index:
                # 和 checkout 共用同一次并发探测：清单来自哪个节点，就用哪个节点下载。
                _ = self.game_index
            else:
                node = pick_cdn_node(self.launcher_info)
                if not node:
                    raise NetworkError(t("没有可用的 CDN 节点"))
                self._cdn_node = node
                logger.info(t("使用 CDN: {node}", node=self._cdn_node))
        return self._cdn_node

    @property
    def game_index(self):
        if not self._game_index:
            logger.info(t("下载文件清单 (Index)..."))
            result = fetch_index(self.launcher_info, self._http_get_json)
            if not result:
                raise NetworkError(t("无法下载文件清单"))
            self._cdn_node, self._game_index = result
            logger.info(t("使用 CDN: {node}", node=self._cdn_node))
        return self._game_index

    def _http_get_json(self, url: str) -> Optional[Any]:
        """控制面 JSON 请求（测试会 patch 这一层，故保留为方法）。"""
        return request_json(url)

    def _batch_download(self, tasks: List[dict], cache: Optional[MD5Cache] = None) -> int:
        """批量下载，返回失败的文件数 (0 = 全部成功)"""
        if not tasks:
            logger.info(t("没有文件需要下载"))
            return 0

        total_size = sum(t["size"] for t in tasks)
        logger.info(t("准备下载 {count} 个文件，总大小: {size}", count=len(tasks), size=human_size(total_size)))

        cache = cache or self.md5_cache
        progress = create_download_progress()
        prepared = [{**task, "name": str(task["path"])} for task in tasks]
        # 下载器落盘前已算过 MD5，直接回填缓存，后续复验只比大小和缓存值。
        failed, failed_names = batch_download(prepared, progress=progress, on_verified=cache.set)
        for name in failed_names:
            cache.clear(Path(name))
        return failed

    def sync_files(
        self,
        force_check_md5: bool = False,
        tier: Optional[str] = None,
        force_space: bool = False,
    ) -> None:
        """校验并对齐公共资源与所选画质档位；失败时不更新版本记录。"""
        sync_cmd.sync_files(self, force_check_md5=force_check_md5, tier=tier, force_space=force_space)

    # --- 3.7+ 资源档位 (HD/SD/UHD) 基础包下载 ---

    @staticmethod
    def _normalize_channel_index(data: Dict[str, Any]) -> Dict[str, Any]:
        """官方 index 改版后的结构归一化，规则见 game/official.py。"""
        return normalize_channel_index(data)

    def _base_manifest(self, resources: Any, tier: str) -> List[dict]:
        """基础清单校验，规则见 game/official.py。"""
        return base_manifest(resources, tier, self._managed_path)

    def _tier_manifest(self, tier: str, resources: Any, version: Optional[str] = None) -> List[dict]:
        """档位清单校验，规则见 game/official.py。"""
        return tier_manifest(tier, resources, version, self._managed_path)

    @staticmethod
    def _validate_tier(tier: str) -> str:
        return validate_tier(tier)

    def get_bundle_config(self, config_url: Optional[str] = None) -> Dict[str, Any]:
        """获取当前渠道的画质配置；优先复用 index 自带的 resourcePacks。"""
        if config_url is not None and (not isinstance(config_url, str) or not config_url):
            raise ConfigError(t("资源档位配置地址为空"))
        logger.info(t("正在获取资源档位配置..."))
        # 3.8 起 index 自带 resourcePacks；已取到的渠道配置直接复用，避免重复请求。
        if config_url is None and isinstance(self._launcher_info, dict):
            cached = self._launcher_info
            if (
                isinstance(cached.get("resourcePacks"), dict)
                and cached["resourcePacks"]
                and isinstance(cached.get("cdnList"), list)
                and cached["cdnList"]
            ):
                return cached
        for url in (config_url,) if config_url else resource_config_urls(self.server_type):
            data = self._http_get_json(url)
            if (
                isinstance(data, dict)
                and isinstance(data.get("resourcePacks"), dict)
                and data["resourcePacks"]
                and isinstance(data.get("cdnList"), list)
                and data["cdnList"]
            ):
                return data
        raise NetworkError(t("无法获取有效的官方画质配置，请检查网络或更新工具后重试"))

    def _managed_path(self, relative: str) -> Path:
        """游戏目录内的受限路径：拒绝路径穿越与软链接，避免写到管理范围之外。"""
        return self.workspace.path(relative)

    def _read_local_config(self) -> Dict[str, Any]:
        """读游戏原生配置；损坏就拒绝覆盖（下游会写回去，不能拿空 dict 顶）。"""
        try:
            data = self.workspace.read_json(LAUNCHER_CONFIG) or {}
        except ConfigError as e:
            raise ConfigError(t("无法读取本地配置: {e}", e=e)) from e
        if not isinstance(data, dict) or not isinstance(data.get("bundles", {}), dict):
            raise ConfigError(t("无法读取本地配置: 配置或 bundles 不是 JSON 对象"))
        return data

    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None:
        """原子替换单个配置文件，失败时保留旧文件。"""
        self.workspace.write_json(relative, data)

    def _read_resource_state(self) -> Dict[str, Any]:
        """档位选择由工具显式维护，不从目录或游戏启动参数推断。"""
        path = self._managed_path(STATE)
        if not path.exists():
            return {"active_tier": DEFAULT_TIER, "versions": {}, "incomplete": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("active_tier") not in (*RESOURCE_TIERS, None):
                raise ValueError(t("当前档位非法"))
            if not isinstance(data.get("versions"), dict) or not isinstance(data.get("incomplete", []), list):
                raise ValueError(t("分包版本记录非法"))
            # 老版本写过的文件可能没有这个键：缺字段等同于「没选档位」，而不是损坏。
            # 不能只靠上面的 .get() 放行——调用方都是直接下标访问，缺键会抛 KeyError，
            # 那不是 WWError，cli 一层接不住。
            data.setdefault("active_tier", None)
            data.setdefault("incomplete", [])
            if any(not isinstance(v, str) or not v for v in data["versions"].values()):
                raise ValueError(t("分包版本必须为非空字符串"))
            return data
        except (OSError, ValueError) as e:
            raise ConfigError(t("无法读取档位选择记录: {e}", e=e)) from e

    def _record_resource_pack(self, pack: str, version: str, incomplete: bool = False) -> None:
        state = self._read_resource_state()
        state["versions"][pack] = version
        if pack == "common":
            state["common_server"] = self.server_type
        pending = set(state.get("incomplete", []))
        if incomplete:
            pending.add(pack)
        else:
            pending.discard(pack)
        state["incomplete"] = sorted(pending)
        self._write_local_json(STATE, state)

    def current_resource_tier(self) -> str:
        return resource_cmd.current_resource_tier(self)

    def resource_pack_version(self, pack: str) -> Optional[str]:
        return resource_cmd.resource_pack_version(self, pack)

    def checkout_cache_usage(self) -> Tuple[int, int, int]:
        """当前 diff_cache 的文件数、逻辑大小和 btrfs 独占空间。"""
        return directory_usage(self.diff_cache_dir)

    def report_checkout_cache_usage(self) -> None:
        """切换完成后打印一行缓存摘要：文件数、逻辑空间和各服分布。"""
        files, logical, _exclusive = self.checkout_cache_usage()
        if not files:
            return
        server_sizes: Dict[str, int] = {}
        if self.diff_cache_dir.is_dir():
            for child in sorted(self.diff_cache_dir.iterdir()):
                if child.is_dir() and child.name != "delta":
                    _count, size, _exclusive = directory_usage(child)
                    if size:
                        server_sizes[child.name] = size
        parts = " / ".join(f"{name} {_gib(size)}" for name, size in server_sizes.items())
        logger.info(
            t("缓存: {count} 个文件，占用逻辑空间 {size}", count=files, size=_gib(logical))
            + (t("（{parts}）", parts=parts) if parts else "")
        )

    def available_disk_space(self) -> Optional[int]:
        """读取目标目录所在文件系统；未建目录时检查最近的现有父目录。"""
        return available_disk_space(self.game_folder)

    @staticmethod
    def format_bytes(size: int) -> str:
        return format_bytes(size)

    def space_shortage(self, required: int, free: Optional[int]) -> Optional[str]:
        return space_shortage(required, free)

    def _check_download_space(self, tasks: List[dict], force_space: bool = False) -> None:
        if not tasks:
            return
        try:
            check_space_requirement(tasks, self.available_disk_space(), force_space)
        except DownloadSpaceError as e:
            raise DiskSpaceError(str(e)) from e

    def download_resource_tier(
        self,
        tier: str,
        config_url: Optional[str] = None,
        force_check_md5: bool = False,
        force_space: bool = False,
    ) -> None:
        """下载并验证档位基础包；force_space 只绕过空间检查。"""
        resource_cmd.download_resource_tier(self, tier, config_url, force_check_md5, force_space)

    def _resource_download_tasks(
        self,
        tier: str,
        prepared: dict,
        force_check_md5: bool = False,
        *,
        cache: Optional[MD5Cache] = None,
        progress: Optional[Progress] = None,
    ) -> List[dict]:
        return resource_cmd._resource_download_tasks(
            self, tier, prepared, force_check_md5, cache=cache, progress=progress
        )

    def resource_menu_data(self) -> List[dict]:
        """只读获取官方清单与本地情况；不保存哈希缓存或改变安装记录。"""
        return resource_cmd.resource_menu_data(self)

    def select_resource_tier(self, tier: str, prepared: dict, force_space: bool = False) -> None:
        resource_cmd.select_resource_tier(self, tier, prepared, force_space)

    def _prepare_resource_tier(
        self,
        tier: str,
        config_url: Optional[str] = None,
        *,
        bundle: Optional[dict] = None,
    ) -> dict:
        return resource_cmd._prepare_resource_tier(self, tier, config_url, bundle=bundle)

    def _install_resource_tier(
        self,
        tier: str,
        prepared: dict,
        force_check_md5: bool = False,
        *,
        force_space: bool = False,
        cache: Optional[MD5Cache] = None,
        tasks: Optional[List[dict]] = None,
    ) -> None:
        resource_cmd._install_resource_tier(
            self,
            tier,
            prepared,
            force_check_md5,
            force_space=force_space,
            cache=cache,
            tasks=tasks,
        )

    def _cleanup_tier_stale_files(self, tier: str, resources: List[dict], cache: MD5Cache) -> None:
        resource_cmd._cleanup_tier_stale_files(self, tier, resources, cache)

    def _register_installed_tier(self, tier: str, version: str, bundle: Dict[str, Any]) -> None:
        resource_cmd._register_installed_tier(self, tier, version, bundle)

    def _unregister_installed_tier(self, tier: str, cfg: Dict[str, Any]) -> None:
        resource_cmd._unregister_installed_tier(self, tier, cfg)

    def resource_tier_status(self) -> List[dict]:
        """只读取本地登记与目录，不联网，也不把目录存在等同于完整安装。"""
        return resource_cmd.resource_tier_status(self)

    def remove_resource_tier(self, tier: str) -> None:
        """删除该档位的本体、各服缓存副本、独立缓存及两处安装记录。"""
        resource_cmd.remove_resource_tier(self, tier)

    def remind_resource_tiers(self) -> None:
        """仅提醒版本落后或更新中断的档位，同版本切服不重复警告。"""
        resource_cmd.remind_resource_tiers(self)

    def download_full(self, tier: str = "hd", force_space: bool = False) -> None:
        """按显式档位初始化，成功后记住选择供后续同步使用。"""
        sync_cmd.download_full(self, tier=tier, force_space=force_space)

    # --- ww checkout：服务器切换（实现在 commands/checkout/）---

    def checkout_cache_mode(self) -> Optional[str]:
        """已保存的国际服缓存策略；没有选择过或文件损坏时返回 None。"""
        try:
            data = self.workspace.read_json(CHECKOUT_CACHE_MODE) or {}
        except ConfigError:
            return None
        mode = data.get("mode") if isinstance(data, dict) else None
        return mode if mode in CACHE_MODES else None

    def save_checkout_cache_mode(self, mode: str) -> None:
        if mode not in CACHE_MODES:
            raise ConfigError(t("无效的缓存策略: {mode}", mode=mode))
        self._write_local_json(CHECKOUT_CACHE_MODE, {"mode": mode})

    def checkout(
        self,
        target_server: str,
        force_sync: bool = False,
        force_space: bool = False,
        cache_mode: str = "auto",
    ) -> None:
        checkout_api.checkout(
            self, target_server, force_sync=force_sync, force_space=force_space, cache_mode=cache_mode
        )

    def current_server(self) -> str:
        return checkout_api.detect_current_server(self)

    def _detect_current_server(self) -> str:
        return checkout_api.detect_current_server(self)

    def _fetch_server_context(self, server: str, tier: Optional[str] = None) -> Dict[str, Any]:
        return checkout_api.fetch_server_context(self, server, tier)

    @staticmethod
    def _compute_diff_sets(src_res: List[Dict], dst_res: List[Dict]):
        return checkout_api.compute_diff_sets(src_res, dst_res)

    def _checkout_via_cache(self, src, dst, src_ctx, dst_ctx, *, force_space: bool = False) -> None:
        checkout_api.checkout_via_cache(self, src, dst, src_ctx, dst_ctx, force_space=force_space)

    def _load_cache_manifest(self) -> Dict[str, Any]:
        return checkout_api.load_cache_manifest(self)

    def _save_cache_manifest(self, manifest: Dict[str, Any]) -> None:
        checkout_api.save_cache_manifest(self, manifest)

    def _reset_diff_cache(self) -> None:
        checkout_api.reset_diff_cache(self)

    def _server_cache_path(self, server: str, dest: str) -> Path:
        return checkout_api.server_cache_path(self, server, dest)

    def _safe_md5(self, path: Path) -> Optional[str]:
        return checkout_api.safe_md5(self, path)

    def _backup_src_to_cache(self, src: str, dest: str, item: Optional[Dict[str, Any]] = None) -> None:
        checkout_api.backup_src_to_cache(self, src, dest, item)

    def _isolate_src_only(self, src: str, dest: str) -> None:
        checkout_api.isolate_src_only(self, src, dest)

    def _download_diff_dst(self, dst: str, to_download, dst_ctx, *, force_space: bool = False) -> int:
        return checkout_api.download_diff_dst(self, dst, to_download, dst_ctx, force_space=force_space)

    def _update_local_config(self, tier: Optional[str] = None, *, tier_switched: bool = True) -> None:
        """把目标服的版本与安装记录写入本地配置。

        tier_switched 表示本次确实覆盖了当前档位的文件；为 False 时只更新基础版本，
        档位记录交给调用方标记未完成，不能把没切换过的档位报成已安装。
        """
        # 优先使用 launcher_info 中的版本，如果获取不到则保持原状或报错
        if self._launcher_info:
            v = self.launcher_info["default"]["version"]
            # 只更新基础版本字段，保留档位登记和用户自定义字段。
            cfg = self._read_local_config()
            cfg.update({"version": v, "appId": self.config["appId"], "group": "default"})
            self._write_local_json(LAUNCHER_CONFIG, cfg)
            self._record_resource_pack("common", v)
            target = tier or self._read_resource_state()["active_tier"]
            if target and tier_switched:
                self._record_tier_version(target, v)
            logger.info(t("本地配置已更新: {server} ({version})", server=self.server_type, version=v))

    def _record_tier_version(self, tier: str, base_version: str) -> None:
        """按 resourcePacks 登记本次已覆盖档位的版本。

        与基础版本一致时记为已安装；不一致时记该版本并标未完成，游戏要求两者一致
        才能组合安装。渠道没有该档位分包时保持原记录不动。只有原本就登记过安装的
        档位才刷新它的启动器记录，不凭空声称某个档位已安装。
        """
        packs = self.launcher_info.get("resourcePacks") or {}
        entry = packs.get(tier)
        tier_version = entry.get("version") if isinstance(entry, dict) else None
        if not tier_version:
            if tier != "hd":
                return
            # 旧结构把 HD 并进渠道全量清单，档位版本就是基础版本。
            tier_version = base_version
        if tier_version != base_version:
            logger.warning(
                t(
                    "{tier} 包版本 {version} 与基础版本 {base} 不一致，记为未完成",
                    tier=tier.upper(),
                    version=tier_version,
                    base=base_version,
                )
            )
            self._record_resource_pack(tier, tier_version, incomplete=True)
            return
        if self._managed_path(tier_marker(tier)).is_file():
            self._register_installed_tier(tier, tier_version, self.launcher_info)
        self._record_resource_pack(tier, tier_version)

    def download_incremental(self, config_url: Optional[str] = None, force_space: bool = False) -> bool:
        """统一下载 common + 当前档位；渠道未开放的分包不会降级到 HD。"""
        return incremental_cmd.download_incremental(self, config_url, force_space=force_space)

    def apply_incremental(self, force_space: bool = False) -> bool:
        """应用已固定的分包更新计划；回退下载也检查空间。"""
        return incremental_cmd.apply_incremental(self, force_space=force_space)

    def verify_new_version(self, force_space: bool = False) -> bool:
        """校验并修复已应用更新的文件，不混用其它档位索引。"""
        return incremental_cmd.verify_new_version(self, force_space=force_space)
