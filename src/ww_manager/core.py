# core.py
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

from rich.progress import (
    Progress,
)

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
from ww_manager.base.paths import (
    LAUNCHER_CONFIG,
    MD5_CACHE,
    SERVER_DIFF_CACHE_DIR,
    SERVER_DIFF_CACHE_MANIFEST,
    STATE,
)
from ww_manager.commands import checkout as checkout_cmd
from ww_manager.commands import resource as resource_cmd
from ww_manager.commands import sync as sync_cmd
from ww_manager.config import (
    SERVER_CONFIGS,
    resource_config_urls,
)
from ww_manager.game.hashes import MD5Cache
from ww_manager.game.official import base_manifest, normalize_channel_index, tier_manifest
from ww_manager.game.tiers import RESOURCE_TIERS, validate_tier
from ww_manager.incremental import IncrementalManager
from ww_manager.ui.progress import create_download_progress

logger = logging.getLogger("WW_Manager")

# 兼容重导出：cli 与既有测试仍从 core 取这些异常类型。
__all__ = [
    "WGameManager",
    "ConfigError",
    "DiskSpaceError",
    "IncrementalError",
    "NetworkError",
    "WWError",
]


# --- 核心管理器 ---
class WGameManager:
    def __init__(self, game_folder: Path, server_type: str):
        if server_type not in SERVER_CONFIGS:
            raise ConfigError(f"无效的服务器类型: {server_type}")

        self.game_folder = game_folder.resolve()
        self.server_type = server_type
        self.config = SERVER_CONFIGS[server_type]
        self._workspace: Optional[Workspace] = None
        # 升级到新布局后第一次创建管理器就把旧版散在根目录的托管文件搬进 .ww_manager/。
        # 只移动本工具写过的文件，见 Workspace.migrate。
        self.workspace.migrate()

        self.md5_cache = MD5Cache(self.game_folder / MD5_CACHE, self.game_folder)

        # 服务器差异缓存目录（游戏目录内集中管理）
        self.diff_cache_dir = self.game_folder / SERVER_DIFF_CACHE_DIR
        self.diff_cache_manifest = self.diff_cache_dir / SERVER_DIFF_CACHE_MANIFEST

        self._launcher_info = None
        self._cdn_node = None
        self._game_index = None

    @property
    def workspace(self) -> Workspace:
        """游戏目录的受限视图。

        ``game_folder`` 是可替换的普通属性（测试与部分调用方会直接赋值），所以这里
        按当前值惰性重建，避免缓存的 Workspace 指向旧目录。
        """
        if self._workspace is None or self._workspace.root != Path(self.game_folder).resolve():
            self._workspace = Workspace(self.game_folder)
            self._workspace.migrate()
        return self._workspace

    @property
    def launcher_info(self):
        if not self._launcher_info:
            logger.info(f"正在获取 {self.server_type} 服配置...")
            for url in self.config.get("api_urls") or (self.config["api_url"],):
                data = self._http_get_json(url)
                if isinstance(data, dict) and (data.get("default") or data.get("resourcePacks")):
                    self._launcher_info = self._normalize_channel_index(data)
                    break
            if not self._launcher_info:
                raise NetworkError("无法获取启动器配置信息")
        return self._launcher_info

    @property
    def cdn_node(self):
        if not self._cdn_node:
            nodes = self.launcher_info["default"].get("cdnList", [])
            valid_nodes = [n for n in nodes if n.get("K1") == 1 and n.get("K2") == 1]
            if not valid_nodes:
                raise NetworkError("没有可用的 CDN 节点")
            best = max(valid_nodes, key=lambda x: x["P"])
            self._cdn_node = best["url"]
            logger.info(f"使用 CDN: {self._cdn_node}")
        return self._cdn_node

    @property
    def game_index(self):
        if not self._game_index:
            uri = self.launcher_info["default"]["config"]["indexFile"]
            url = urljoin(self.cdn_node, uri)
            logger.info("下载文件清单 (Index)...")
            self._game_index = self._http_get_json(url)
            if not self._game_index:
                raise NetworkError("无法下载文件清单")
        return self._game_index

    def _http_get_json(self, url: str) -> Optional[Any]:
        """控制面 JSON 请求（测试会 patch 这一层，故保留为方法）。"""
        return request_json(url)

    def _batch_download(self, tasks: List[dict], cache: Optional[MD5Cache] = None) -> int:
        """批量下载，返回失败的文件数 (0 = 全部成功)"""
        if not tasks:
            logger.info("没有文件需要下载")
            return 0

        total_size = sum(t["size"] for t in tasks)
        logger.info(f"准备下载 {len(tasks)} 个文件，总大小: {total_size / 1024 / 1024:.2f} MB")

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
            raise ConfigError("资源档位配置地址为空")
        logger.info("正在获取资源档位配置...")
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
        raise NetworkError("无法获取有效的官方画质配置，请检查网络或更新工具后重试")

    def _managed_path(self, relative: str) -> Path:
        """游戏目录内的受限路径：拒绝路径穿越与软链接，避免写到管理范围之外。"""
        return self.workspace.path(relative)

    def _read_local_config(self) -> Dict[str, Any]:
        path = self._managed_path(LAUNCHER_CONFIG)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("bundles", {}), dict):
                raise ValueError("配置或 bundles 不是 JSON 对象")
            return data
        except (OSError, ValueError) as e:
            raise ConfigError(f"无法读取本地配置，拒绝覆盖: {e}") from e

    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None:
        """原子替换单个配置文件，失败时保留旧文件。"""
        self.workspace.write_json(relative, data)

    def _read_resource_state(self) -> Dict[str, Any]:
        """档位选择由工具显式维护，不从目录或游戏启动参数推断。"""
        path = self._managed_path(STATE)
        if not path.exists():
            return {"active_tier": "hd", "versions": {}, "incomplete": []}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("active_tier") not in (*RESOURCE_TIERS, None):
                raise ValueError("当前档位非法")
            if not isinstance(data.get("versions"), dict) or not isinstance(data.get("incomplete", []), list):
                raise ValueError("分包版本记录非法")
            if any(not isinstance(v, str) or not v for v in data["versions"].values()):
                raise ValueError("分包版本必须为非空字符串")
            return data
        except (OSError, ValueError) as e:
            raise ConfigError(f"无法读取档位选择记录，拒绝猜测当前档位: {e}") from e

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

    def _tier_is_current(self, tier: str, version: str) -> bool:
        return resource_cmd._tier_is_current(self, tier, version)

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
        """删除用户明确选择的整个档位目录、独立缓存及两处安装记录。"""
        resource_cmd.remove_resource_tier(self, tier)

    def remind_resource_tiers(self) -> None:
        """仅提醒版本落后或更新中断的档位，同版本切服不重复警告。"""
        resource_cmd.remind_resource_tiers(self)

    def download_full(self, tier: str = "hd", force_space: bool = False) -> None:
        """按显式档位初始化，成功后记住选择供后续同步使用。"""
        sync_cmd.download_full(self, tier=tier, force_space=force_space)

    # --- ww checkout：服务器切换（实现在 commands/checkout.py，这里只留接缝）---

    def checkout(self, target_server: str, force_sync: bool = False, force_space: bool = False) -> None:
        checkout_cmd.checkout(self, target_server, force_sync=force_sync, force_space=force_space)

    def _detect_current_server(self) -> str:
        return checkout_cmd._detect_current_server(self)

    def _fetch_server_context(self, server: str) -> Dict[str, Any]:
        return checkout_cmd._fetch_server_context(self, server)

    @staticmethod
    def _compute_diff_sets(src_res: List[Dict], dst_res: List[Dict]):
        return checkout_cmd.compute_diff_sets(src_res, dst_res)

    def _checkout_via_cache(self, src, dst, src_ctx, dst_ctx, *, force_space: bool = False) -> None:
        checkout_cmd._checkout_via_cache(self, src, dst, src_ctx, dst_ctx, force_space=force_space)

    def _load_cache_manifest(self) -> Dict[str, Any]:
        return checkout_cmd._load_cache_manifest(self)

    def _save_cache_manifest(self, manifest: Dict[str, Any]) -> None:
        checkout_cmd._save_cache_manifest(self, manifest)

    def _reset_diff_cache(self) -> None:
        checkout_cmd._reset_diff_cache(self)

    def _server_cache_path(self, server: str, dest: str) -> Path:
        return checkout_cmd._server_cache_path(self, server, dest)

    def _safe_md5(self, path: Path) -> Optional[str]:
        return checkout_cmd._safe_md5(self, path)

    def _backup_src_to_cache(self, src: str, dest: str) -> None:
        checkout_cmd._backup_src_to_cache(self, src, dest)

    def _isolate_src_only(self, src: str, dest: str) -> None:
        checkout_cmd._isolate_src_only(self, src, dest)

    def _download_diff_dst(self, dst: str, to_download, dst_ctx, *, force_space: bool = False) -> int:
        return checkout_cmd._download_diff_dst(self, dst, to_download, dst_ctx, force_space=force_space)

    def _update_local_config(self, tier: Optional[str] = None):
        # 优先使用 launcher_info 中的版本，如果获取不到则保持原状或报错
        if self._launcher_info:
            v = self.launcher_info["default"]["version"]
            # 只更新基础版本字段，保留档位登记和用户自定义字段。
            cfg = self._read_local_config()
            cfg.update({"version": v, "appId": self.config["appId"], "group": "default"})
            self._write_local_json(LAUNCHER_CONFIG, cfg)
            self._record_resource_pack("common", v)
            if (tier or self._read_resource_state()["active_tier"]) == "hd":
                self._record_resource_pack("hd", v)
            logger.info(f"本地配置已更新: {self.server_type} ({v})")

    def download_incremental(self, config_url: Optional[str] = None, force_space: bool = False) -> bool:
        """统一下载 common + 当前档位；渠道未开放的分包不会降级到 HD。"""
        from .resource_updates import ResourceUpdater

        return ResourceUpdater(self).download(config_url, force_space=force_space)

    def apply_incremental(self, force_space: bool = False) -> bool:
        """应用已固定的分包更新计划；回退下载也检查空间。"""
        from .resource_updates import ResourceUpdater

        updater = ResourceUpdater(self)
        if updater.has_pending_plan():
            return updater.apply(force_space=force_space)
        if self.current_resource_tier() != "hd":
            raise ConfigError("未找到当前档位的分包更新计划，请先运行 ww incremental")
        manager = IncrementalManager(
            self.game_folder,
            self.server_type,
            self.launcher_info,
            self.cdn_node,
            force_space=force_space,
            space_check=self._check_download_space,
        )
        try:
            success = manager.apply_incremental()
            if success:
                version = manager.get_current_version()
                if version:
                    self._record_resource_pack("common", version)
                    self._record_resource_pack("hd", version)
            return success
        except IncrementalError as e:
            logger.error(f"增量更新应用失败: {e}")
            return False

    def verify_new_version(self, force_space: bool = False) -> bool:
        """校验并修复已应用更新的文件，不混用其它档位索引。"""
        from .resource_updates import HISTORY, ResourceUpdater

        updater = ResourceUpdater(self)
        if updater.has_pending_plan() or self._managed_path(HISTORY).is_file():
            return updater.verify(force_space=force_space)
        if self.current_resource_tier() != "hd":
            raise ConfigError("没有所选档位的分包更新记录，请使用 ww resource <tier> 全量校验")
        manager = IncrementalManager(
            self.game_folder,
            self.server_type,
            self.launcher_info,
            self.cdn_node,
            force_space=force_space,
            space_check=self._check_download_space,
        )
        try:
            return manager.verify_new_version()
        except IncrementalError as e:
            logger.error(f"校验失败: {e}")
            return False
