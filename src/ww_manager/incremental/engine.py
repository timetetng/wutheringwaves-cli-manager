# incremental/engine.py
"""整包差分引擎：krpdiff 增量包的下载与应用，支持 cn / global / bilibili。"""

import contextlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Protocol, Sequence, Set, Tuple

from rich.progress import Progress, TaskID

from ww_manager.base.download import (
    DownloadSession,
    available_disk_space,
    check_space_requirement,
    download_single_file,
)
from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.base.fs import Workspace
from ww_manager.base.http import content_length, request_json
from ww_manager.base.i18n import t
from ww_manager.base.paths import (
    CACHE_DIR,
    INCREMENTAL_DIR,
    INDEX_FILE,
    LAUNCHER_CONFIG,
    PACKS_SUBDIR,
    TIER_CONTENT_DIRS,
    VERSION_INFO,
)
from ww_manager.base.paths import game_path as _game_path
from ww_manager.base.paths import is_diff_resource as _is_diff_resource
from ww_manager.base.paths import resource_rel_path as _resource_rel_path
from ww_manager.base.verify import DigestCacheLike, check_files, file_matches, file_md5
from ww_manager.incremental.appliers import (
    check_hpatchz_requirements,
    check_patch_applier,
    get_hpatchz_path,
    get_krpatch_path,
)
from ww_manager.incremental.protocol import (
    build_index_url,
    build_krpdiff_url,
    group_size,
    join_resource_url,
    merge_patch_configs,
    pick_patch,
    resource_base_for_item,
)
from ww_manager.incremental.run import ApplyRun, ApplyStats
from ww_manager.incremental.scheduler import (
    DownloadBatch,
    apply_workers,
    krpatch_display_paths,
    log_krpatch_paths,
    run_apply_jobs,
)
from ww_manager.ui.progress import (
    GroupActivityTracker,
    create_apply_progress,
    create_download_progress,
    emit_progress_log,
)
from ww_manager.ui.report import report_apply

logger = logging.getLogger("WW_Manager")

__all__ = ["IncrementalManager", "announce_migration_totals"]


def announce_migration_totals(patch_count: int, complete_count: int) -> None:
    """按合并后的计数各输出一行迁移开始日志。"""
    if patch_count:
        logger.info(t("{tag}开始迁移{noun}: 共 {count} 个", tag="", noun=t("增量输出"), count=patch_count))
    if complete_count:
        logger.info(t("{tag}开始迁移{noun}: 共 {count} 个", tag="", noun=t("完整资源文件"), count=complete_count))


class _DigestCache(DigestCacheLike, Protocol):
    def set(self, file_path: Path, md5: str) -> None: ...
    def clear(self, file_path: Path) -> None: ...
    def drop_where(self, predicate: Callable[[str], bool]) -> int: ...


def _calculate_file_md5(file_path: Path) -> str:
    """计算文件 MD5（统一走 verify 模块，块大小与摘要构造只留一份）"""
    try:
        return file_md5(file_path)
    except OSError as e:
        raise IncrementalError(t("无法校验文件 {path}: {e}", path=file_path, e=e)) from e


def _backup_path(path: Path) -> Path:
    """获取替换文件时使用的备份路径"""
    return path.with_suffix(path.suffix + ".bak")


def _safe_replace_file(src: Path, dest: Path, error_callback: Optional[Callable[[str], None]] = None) -> bool:
    """用已校验文件替换目标文件，失败时尽量恢复原文件"""
    backup = _backup_path(dest)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if backup.exists():
            backup.unlink()
        if dest.exists():
            shutil.move(dest, backup)
        shutil.move(src, dest)
        if backup.exists():
            backup.unlink()
        return True
    except Exception as e:
        message = t("替换文件失败: {dest} ({e})", dest=dest, e=e)
        if error_callback:
            error_callback(message)
        else:
            logger.error(message)
        try:
            if dest.exists() and backup.exists():
                dest.unlink()
            if backup.exists() and not dest.exists():
                shutil.move(backup, dest)
        except Exception as restore_error:
            message = t("恢复备份失败: {dest} ({e})", dest=dest, e=restore_error)
            if error_callback:
                error_callback(message)
            else:
                logger.error(message)
        return False


class IncrementalManager:
    """统一的增量更新管理器，支持 cn、global、bilibili"""

    def __init__(
        self,
        game_folder: Path,
        server_type: str,
        api_data: Dict,
        cdn_base: str,
        pack_name: Optional[str] = None,
        *,
        force_space: bool = False,
        space_check: Optional[Callable[[List[dict], bool], None]] = None,
        digest_cache: Optional[_DigestCache] = None,
    ):
        self.game_folder = game_folder
        # 写回启动器配置走受限视图：原子替换，且拒绝经过软链接的路径。
        self.workspace = Workspace(game_folder)
        self.server_type = server_type
        self.cdn_base = cdn_base.rstrip("/")
        self.api_data = api_data
        self.force_space = force_space
        self._space_check = space_check
        self.digest_cache = digest_cache
        self.tool_cache_dir = game_folder / CACHE_DIR
        self.cache_dir = self.tool_cache_dir
        self.download_dir = game_folder / INCREMENTAL_DIR
        self.pack_name = pack_name
        if pack_name is not None:
            if pack_name not in ("common", *TIER_CONTENT_DIRS):
                raise IncrementalError(t("非法资源包名称: {pack}", pack=pack_name))
            self.cache_dir = self.cache_dir / PACKS_SUBDIR / pack_name
            self.download_dir = self.download_dir / PACKS_SUBDIR / pack_name
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._index_file: Optional[Dict] = None
        # 应用阶段的全部可变状态；prepare_apply 会换成新的一份。
        self.run = ApplyRun()
        # _probe_download_state 的缓存：一次命令里只算一遍缓存文件的 MD5。
        self._probe: Optional[Dict[str, Any]] = None

    @property
    def result_key(self) -> str:
        """应用结果归档用的键：分包名；整包差分没有分包名，用 default。"""
        return self.pack_name or "default"

    @property
    def default_config(self) -> Dict:
        """获取默认配置（始终可用）"""
        return (self.api_data.get("default") or {}).get("config", {})

    @property
    def predownload_config(self) -> Dict:
        """获取预下载配置（仅在预下载开放期间存在）。

        真实 3.8 渠道 index 把 predownload 写成显式 null，
        不能靠 get(key, {}) 的默认值兜底。
        """
        return (self.api_data.get("predownload") or {}).get("config", {})

    @property
    def index_file(self) -> Optional[Dict]:
        """获取 indexFile.json（懒加载）"""
        if self._index_file is None:
            self._index_file = self._load_index_file()
        return self._index_file

    def _load_index_file(self) -> Optional[Dict]:
        """加载 indexFile.json"""
        patch_info = self._find_matching_patch()
        if not patch_info:
            return None

        index_url = self._build_index_url(patch_info)
        if not index_url:
            return None

        return request_json(index_url)

    def _get_all_patch_configs(self) -> List[Dict]:
        """predownload 与 default 的 patchConfig 合并（同版本以 predownload 为准）。"""
        return merge_patch_configs(self.predownload_config, self.default_config)

    def _find_matching_patch(self) -> Optional[Dict]:
        """从 patchConfig 中找到匹配当前版本的增量配置。"""
        configs = self._get_all_patch_configs()
        if not configs:
            logger.debug(t("patchConfig 为空（predownload 和 default 均无 patchConfig）"))
            return None
        current_version = self.get_current_version()
        if not current_version:
            logger.debug(t("无法获取当前游戏版本（launcherDownloadConfig.json 不存在或无效）"))
            return None
        patch = pick_patch(configs, current_version)
        if patch is None:
            available = [p.get("version") for p in configs]
            logger.debug(
                t(
                    "当前版本 {current} 不在 {count} 个 patchConfig 中，可用版本范围: {first} ~ {last}",
                    current=current_version,
                    count=len(available),
                    first=available[0],
                    last=available[-1],
                )
            )
            return None
        logger.debug(
            t(
                "匹配到增量配置: version={version}, indexFile={index}, baseUrl={base}, size={size}MB",
                version=current_version,
                index=str(patch.get("indexFile", "N/A"))[:80],
                base=patch.get("baseUrl", "N/A"),
                size=f"{patch.get('size', 0) / 1024 / 1024:.0f}",
            )
        )
        return patch

    def _build_index_url(self, patch_info: Dict) -> Optional[str]:
        """构建 indexFile URL"""
        url = build_index_url(self.cdn_base, patch_info)
        if url is None:
            logger.debug(t("patch_info 中缺少 indexFile 字段"))
            return None
        logger.debug(f"indexFile URL: {url}")
        return url

    def _build_krpdiff_url(self, krpdiff_name: str) -> str:
        """构建 krpdiff 下载 URL"""
        url = build_krpdiff_url(
            self.cdn_base,
            krpdiff_name,
            patch_info=self._find_matching_patch(),
            default_base_url=self.default_config.get("baseUrl", ""),
        )
        logger.debug(f"krpdiff URL: {url}")
        return url

    def get_current_version(self) -> Optional[str]:
        """获取当前版本；读不出来按「不知道」处理。"""
        try:
            data = self.workspace.read_json(LAUNCHER_CONFIG) or {}
        except ConfigError:
            return None
        version = data.get("version") if isinstance(data, dict) else None
        return version if isinstance(version, str) and version else None

    def get_target_version(self) -> str:
        """获取目标版本（优先 predownload，回退 default）"""
        return self.predownload_config.get("version") or self.default_config.get("version", "")

    def get_group_infos(self) -> List[Dict]:
        """获取 groupInfos 列表"""
        if not self.index_file:
            return []
        return self.index_file.get("groupInfos", [])

    def get_index_url(self) -> Optional[str]:
        """获取增量更新 indexFile 的 URL"""
        patch_info = self._find_matching_patch()
        if not patch_info:
            return None
        return self._build_index_url(patch_info)

    def _get_group_size(self, group: Dict) -> int:
        """输出总量，用作「大组先跑」的排序键。"""
        return group_size(group)

    def _get_resource_base_for_item(self, item: Dict, fallback_base: Optional[str] = None) -> Optional[str]:
        """单个资源文件的前缀：自己带 fromFolder 就用它，否则退到本包的资源根。"""
        return resource_base_for_item(item, fallback_base) or self._find_resource_base()

    def _build_resource_url(self, item: Dict, fallback_base: Optional[str] = None) -> Optional[str]:
        """构建完整资源文件下载 URL"""
        res_base = self._get_resource_base_for_item(item, fallback_base)
        if not res_base:
            return None
        return join_resource_url(self.cdn_base, res_base, item["dest"])

    def _full_resource_base(self) -> Optional[str]:
        """完整资源文件所在的全量目录。

        3.8 起补丁 baseUrl 是 <pack>/<ver>/resources（只有 krpdiff），完整文件在
        <ver>/zip/。
        """
        base = self.default_config.get("baseUrl")
        if base:
            return base.rstrip("/")
        for path in (self.download_dir / INDEX_FILE, self.cache_dir / INDEX_FILE):
            if not path.exists():
                continue
            try:
                resources = json.loads(path.read_text(encoding="utf-8")).get("resource", [])
            except Exception:
                continue
            if resources:
                from_folder = resources[0].get("fromFolder", "")
                if from_folder:
                    return from_folder.rstrip("/")
        return self._find_resource_base()

    def _get_staged_complete_path(self, download_dir: Path, dest: str) -> Path:
        """获取完整资源在增量下载目录中的缓存路径"""
        return download_dir / "resources" / _resource_rel_path(dest)

    def _get_staged_patch_path(self, download_dir: Path, dest: str) -> Path:
        """获取增量包输出或回退下载文件的缓存路径"""
        return download_dir / "krpdiff_temp" / _resource_rel_path(dest)

    def _get_repair_download_path(self, dest: str) -> Path:
        """获取校验修复下载使用的临时缓存路径"""
        return self.cache_dir / "repair_download_temp" / _resource_rel_path(dest)

    def _is_file_verified(self, path: Path, expected_size: int, expected_md5: str, *, use_cache: bool = True) -> bool:
        """检查本地文件是否符合预期大小和 MD5；摘要缓存给出时只重算未命中的文件。"""
        if self.digest_cache is None or not use_cache:
            return file_matches(path, expected_size, expected_md5)
        try:
            if not path.is_file() or path.stat().st_size != expected_size:
                return False
        except OSError:
            return False
        if not expected_md5:
            return True
        return self.digest_cache.get(path) == expected_md5.lower()

    def _remember_digest(self, path: Path, expected_md5: Optional[str]) -> None:
        if self.digest_cache is not None and expected_md5:
            self.digest_cache.set(path, expected_md5)

    def _record_moved_digest(self, staged_path: Path, game_path: Path, expected_md5: Optional[str]) -> None:
        if self.digest_cache is None or not expected_md5:
            return
        self.digest_cache.set(game_path, expected_md5)
        self.digest_cache.clear(staged_path)

    def _drop_digest_prefix(self, directory: Path) -> None:
        if self.digest_cache is None:
            return
        try:
            prefix = directory.relative_to(self.game_folder).as_posix().rstrip("/") + "/"
        except ValueError:
            return
        self.digest_cache.drop_where(lambda key: key.startswith(prefix))

    def staged_groups_pending(self, groups: List[Dict]) -> List[Dict]:
        """返回 staging 输出缺失或校验未通过的差分组，集中并发核对摘要缓存。"""
        entries = []
        keys_by_group: Dict[int, List[str]] = {}
        for index, group in enumerate(groups):
            dst_files = group.get("dstFiles") or []
            keys: List[str] = []
            for slot, item in enumerate(dst_files):
                try:
                    path = self._get_staged_patch_path(self.download_dir, item["dest"])
                    size = int(item["size"])
                    md5 = item["md5"]
                except (KeyError, TypeError, ValueError):
                    keys = []
                    break
                key = f"{index}:{slot}"
                keys.append(key)
                entries.append((key, path, size, md5))
            keys_by_group[index] = keys
        status = check_files(entries, cache=self.digest_cache) if entries else {}
        pending = []
        for index, group in enumerate(groups):
            keys = keys_by_group.get(index) or []
            if not keys or not all(status.get(key) == "ok" for key in keys):
                pending.append(group)
        return pending

    def _is_staged_patch_verified_in_this_run(self, dest: str, staged_path: Path, expected_size: int) -> bool:
        """判断 staged patch 是否已在本次 apply 中校验过，可避免迁移阶段重复读大文件算 MD5。"""
        return (
            self.run.is_staged_verified(dest) and staged_path.exists() and staged_path.stat().st_size == expected_size
        )

    def check_download_space(self, tasks: List[dict]) -> None:
        if not tasks:
            return
        if self._space_check is not None:
            self._space_check(tasks, self.force_space)
            return
        # DownloadSpaceError 继承 DiskSpaceError，CLI 据此区分「腾空间」与「可重试」。
        check_space_requirement(tasks, available_disk_space(self.game_folder), self.force_space)

    def staging_space_tasks(self, groups: Optional[List[Dict]] = None) -> List[dict]:
        """返回差分组输出到 staging 的空间需求，供预下载流水线预检。"""
        if groups is None:
            groups = self.get_group_infos()
        tasks = []
        for group in groups:
            for item in group.get("dstFiles", []):
                tasks.append(
                    {
                        "path": self._get_staged_patch_path(self.download_dir, item["dest"]),
                        "size": int(item["size"]),
                    }
                )
        return tasks

    def _probe_download_state(self, *, refresh: bool = False) -> Dict[str, Any]:
        """一次算清「缓存里哪些已经好了」，后面所有判断都用这份结果。

        大 pak 的 MD5 是秒级开销；同一个包在一次命令里原本要被算三四遍（预检一遍、
        plan_download 的 krpdiff 一遍、完整文件再两遍）。探针跟着引擎实例走——
        一个引擎对象只服务一次命令，两次调用之间没有下载发生。
        """
        if self._probe is not None and not refresh:
            return self._probe

        if self._index_file is None:
            logger.info(t("正在获取增量更新信息: {version}", version=self.get_current_version() or ""))
            url = self.get_index_url()
            self._index_file = request_json(url) if url else None
        if not self._index_file:
            raise IncrementalError(t("无法获取增量更新索引，未开始下载"))
        resources = self._index_file.get("resource", [])
        by_dest = {item["dest"]: item for item in resources if item.get("dest")}
        transfers = []
        for group in self.get_group_infos():
            dest = group.get("dest")
            if not dest:
                continue
            item = by_dest.get(dest, {})
            size = int(item.get("size") or 0)
            if not size:
                size = content_length(self._build_krpdiff_url(dest)) or 0
            transfers.append((dest, self.download_dir / _resource_rel_path(dest), size, item.get("md5")))

        targets = []
        for item in resources:
            if _is_diff_resource(item["dest"]):
                continue
            targets.append(
                (
                    item["dest"],
                    [
                        _game_path(self.game_folder, item["dest"]),
                        self._get_staged_complete_path(self.download_dir, item["dest"]),
                    ],
                    int(item["size"]),
                    item["md5"],
                )
            )

        # 传输文件和正式文件放在同一批里并发校验：原本逐个文件单线程算 MD5，
        # 一个包几百个文件时这里能拉满磁盘。size 为 0 表示 HEAD 没拿到大小，按未知处理。
        entries = [(f"t{index}", path, size or None, md5) for index, (_, path, size, md5) in enumerate(transfers)]
        for index, (_, paths, size, md5) in enumerate(targets):
            entries += [(f"f{index}-{slot}", path, size, md5) for slot, path in enumerate(paths)]
        status = check_files(entries, cache=self.digest_cache, description=t("预检增量文件"))

        tasks = []
        transfer_state = {}
        for index, (dest, path, size, _) in enumerate(transfers):
            transfer_state[dest] = status.get(f"t{index}")
            if status.get(f"t{index}") == "ok":
                continue
            tasks.append({"path": path, "size": size or None})
        complete_state = {}
        for index, (dest, paths, size, _) in enumerate(targets):
            complete_state[dest] = {path.as_posix(): status.get(f"f{index}-{slot}") for slot, path in enumerate(paths)}
            if any(status.get(f"f{index}-{slot}") == "ok" for slot in range(len(paths))):
                continue
            tasks.append({"path": paths[1], "size": size})

        self._probe = {"tasks": tasks, "transfer": transfer_state, "complete": complete_state}
        return self._probe

    def pending_download_tasks(self) -> List[dict]:
        """只读预检待传输资源；供多包合计检查和国际服下载复用。

        每次调用都重新探测（调用方可能刚补好文件），结果同时缓存给紧随其后的
        plan_download 复用——那条路径上两次探测之间不会有文件变化。
        """
        return list(self._probe_download_state(refresh=True)["tasks"])

    def plan_download(self) -> Optional[Dict[str, Any]]:
        """检查本地缓存、登记下载记录并返回待下载作业；不启动任何下载线程。

        作业清单可以交给 DownloadBatch，把 common 与画质包合并成一条进度条下载。
        返回 None 表示索引或缓存检查不通过，调用方不应继续下载。
        """
        current_version = self.get_current_version()
        if not current_version:
            logger.error(t("无法获取当前版本"))
            return None

        index_url = self.get_index_url()
        if not index_url:
            logger.error(
                t(
                    "无法获取增量更新索引URL。可能原因：\n"
                    "  1. 当前版本不在 patchConfig 中（版本太旧或太新）\n"
                    "  2. 网络连接异常\n"
                    "  请先运行 'ww sync' 更新到最新版本后再试。"
                )
            )
            return None

        if self._index_file is None:
            logger.info(t("正在获取增量更新信息: {version}", version=current_version))
            index_data = request_json(index_url)
        else:
            index_data = self._index_file
        if not index_data:
            logger.error(t("获取增量更新索引失败"))
            return None

        self._index_file = index_data

        group_infos = self.get_group_infos()
        # 分包热修复允许空清单，也允许只有完整文件或删除项而没有二进制差分组。
        logger.debug(t("找到 {count} 个增量更新组", count=len(group_infos)))

        # 在写下载记录、清理失效缓存或启动任意下载线程前检查整批资源。
        probe = self._probe_download_state()
        self.check_download_space(probe["tasks"])
        download_dir = self.download_dir
        download_dir.mkdir(parents=True, exist_ok=True)

        version_info = {
            "from_version": current_version,
            "to_version": self.get_target_version(),
            "server": self.server_type,
        }
        try:
            (download_dir / INDEX_FILE).write_text(json.dumps(index_data, indent=2), encoding="utf-8")
            (download_dir / VERSION_INFO).write_text(json.dumps(version_info, indent=4), encoding="utf-8")
        except OSError as e:
            logger.error(t("无法保存增量下载记录: {e}", e=e))
            return None

        resources = index_data.get("resource", [])
        resource_by_dest = {r["dest"]: r for r in resources if r.get("dest")}
        complete_files = [r for r in resources if not _is_diff_resource(r["dest"])]
        res_base = self._full_resource_base()
        if not res_base:
            logger.debug(t("无法确定全量资源目录，将逐个使用资源的 fromFolder"))

        logger.debug(t("正在检查本地增量更新资源缓存..."))

        pending_groups = []
        skipped_groups = []
        total_size = 0
        pending_size = 0

        for group in group_infos:
            krpdiff_name = group.get("dest")
            if not krpdiff_name:
                continue
            krpdiff_path = download_dir / _resource_rel_path(krpdiff_name)
            krpdiff_url = self._build_krpdiff_url(krpdiff_name)
            krpdiff_info = resource_by_dest.get(krpdiff_name, {})
            expected_size = int(krpdiff_info.get("size") or 0)
            expected_md5 = krpdiff_info.get("md5")
            if not expected_size:
                expected_size = content_length(krpdiff_url) or 0

            # 校验结论来自上面那一遍预检：这里不再重算 MD5。
            # 只有真的比对过大小或 MD5 才算「已完成」——两个都未知时「ok」只代表文件在，
            # 不能当作已验证（旧代码在这种情况下会重下）。
            if probe["transfer"].get(krpdiff_name) == "ok" and (expected_size or expected_md5):
                logger.debug(t("跳过已完成的增量包: {pack}", pack=krpdiff_name))
                skipped_groups.append(krpdiff_name)
                continue
            if krpdiff_path.exists():
                logger.info(t("文件大小或 MD5 异常，重新下载: {pack}", pack=krpdiff_name))
                krpdiff_path.unlink()

            pending_groups.append((group, krpdiff_path, krpdiff_url, expected_size, expected_md5))
            if expected_size:
                resume_size = 0
                temp_path = krpdiff_path.with_suffix(krpdiff_path.suffix + ".temp")
                if temp_path.exists():
                    temp_size = temp_path.stat().st_size
                    if temp_size < expected_size or (
                        temp_size == expected_size
                        and (not expected_md5 or _calculate_file_md5(temp_path) == expected_md5)
                    ):
                        resume_size = temp_size
                    else:
                        logger.info(t("临时增量包大小或 MD5 异常，将重新下载: {pack}", pack=krpdiff_name))
                        temp_path.unlink()
                pending_size += expected_size - resume_size

        total_size = sum(item[3] for item in pending_groups)

        complete_tasks = []
        complete_ready_count = 0
        complete_total_count = len(complete_files)
        if complete_files:
            for item in complete_files:
                expected_size = int(item["size"])
                expected_md5 = item["md5"]
                game_path = _game_path(self.game_folder, item["dest"])
                staged_path = self._get_staged_complete_path(download_dir, item["dest"])

                # 同上：两处校验结论都来自预检那一遍。
                ready = probe["complete"].get(item["dest"], {})
                if ready.get(game_path.as_posix()) == "ok" or ready.get(staged_path.as_posix()) == "ok":
                    complete_ready_count += 1
                    continue
                if staged_path.exists():
                    logger.info(t("缓存完整文件校验失败，将重新下载: {dest}", dest=item["dest"]))
                    staged_path.unlink()

                url = self._build_resource_url(item, res_base)
                if not url:
                    logger.error(t("无法构建完整文件下载 URL: {dest}", dest=item["dest"]))
                    return None
                complete_tasks.append(
                    {
                        "url": url,
                        "path": staged_path,
                        "size": expected_size,
                        "dest": item["dest"],
                        "md5": expected_md5,
                    }
                )
            if complete_tasks:
                complete_total = sum(t["size"] for t in complete_tasks)
                total_size += complete_total

        return {
            "patch_jobs": pending_groups,
            "complete_jobs": complete_tasks,
            "patch_total": len(group_infos),
            "patch_skipped": len(skipped_groups),
            "complete_total": complete_total_count,
            "complete_ready": complete_ready_count,
            "pending_patch_bytes": pending_size,
            "pending_complete_bytes": sum(t["size"] for t in complete_tasks),
            "total_bytes": total_size,
        }

    def download_incremental(self) -> bool:
        """单个分包自成一批下载（旧调用方与测试仍用这个入口）。"""
        plan = self.plan_download()
        if plan is None:
            return False
        return DownloadBatch([self], [plan]).run()

    def _download_file(
        self,
        url: str,
        dest: Path,
        expected_size: int,
        expected_md5: Optional[str] = None,
        progress: Optional[Progress] = None,
        overall_task_id: Optional[TaskID] = None,
        session: Optional[DownloadSession] = None,
    ) -> bool:
        """复用通用下载器；expected_size <= 0 时只能靠 expected_md5 校验完整性。"""
        self.check_download_space([{"path": dest, "size": expected_size or None}])
        ok = download_single_file(
            url, dest, expected_size, progress, overall_task_id, expected_md5=expected_md5, session=session
        )
        if ok:
            self._remember_digest(dest, expected_md5)
        return ok

    def _migrate_staged(
        self,
        targets: List[Dict],
        resolve_staged: Callable[[str], Path],
        *,
        progress: Optional[Progress],
        stats: Optional["ApplyStats"],
        label: Optional[str],
        noun: str,
        empty_note: Optional[str] = None,
        already_verified: Optional[Callable[[str, Path, int], bool]] = None,
        announce: bool = True,
    ) -> bool:
        """把 staging 里的文件逐个换成游戏目录里的正式文件。

        完整资源与增量输出两条路径原本各写了约 90 行、骨架完全一样，区别只有三点：
        取哪个 staging 路径、要不要先做一次「本次运行内已校验」的快速判定、空集时说什么。
        这三件事由参数传进来，迁移与统计的逻辑只留一份。
        """
        if progress is None:
            with create_apply_progress() as own_progress:
                return self._migrate_staged(
                    targets,
                    resolve_staged,
                    progress=own_progress,
                    stats=stats or ApplyStats(),
                    label=label,
                    noun=noun,
                    empty_note=empty_note,
                    already_verified=already_verified,
                    announce=announce,
                )
        stats = stats or ApplyStats()
        tag = f"[{label}] " if label else ""
        if not targets:
            if empty_note and announce:
                logger.info(f"{tag}{empty_note}")
            return True

        moved_count = 0
        skipped_count = 0
        failed = []

        if announce:
            logger.info(t("{tag}开始迁移{noun}: 共 {count} 个", tag=tag, noun=noun, count=len(targets)))
        task_id = progress.add_task(t("[bold cyan]{tag}迁移{noun}", tag=tag, noun=noun), total=len(targets))

        try:
            for item in targets:
                dest = item["dest"]
                expected_size = int(item["size"])
                expected_md5 = item["md5"]
                game_path = _game_path(self.game_folder, dest)
                staged_path = resolve_staged(dest)
                progress.update(
                    task_id,
                    description=t("[bold cyan]{tag}{noun}: {name}", tag=tag, noun=noun, name=Path(dest).name[:60]),
                )

                try:
                    staged_ok = (
                        already_verified(dest, staged_path, expected_size) if already_verified else False
                    ) or self._is_file_verified(staged_path, expected_size, expected_md5)
                    if staged_ok:
                        if _safe_replace_file(
                            staged_path,
                            game_path,
                            lambda msg: emit_progress_log(progress, "ERROR", msg),
                        ):
                            self._record_moved_digest(staged_path, game_path, expected_md5)
                            moved_count += 1
                        else:
                            failed.append(dest)
                        continue

                    if self._is_file_verified(game_path, expected_size, expected_md5):
                        skipped_count += 1
                        continue

                    emit_progress_log(
                        progress,
                        "ERROR",
                        t("{noun}缓存缺失或校验失败: {dest}", noun=noun, dest=dest),
                    )
                    failed.append(dest)
                finally:
                    progress.advance(task_id)
        finally:
            progress.remove_task(task_id)

        if failed:
            logger.error(t("{tag}{noun}迁移失败: {files}", tag=tag, noun=noun, files=failed))
            return False

        stats.moved += moved_count
        stats.reused += skipped_count
        logger.debug(
            t(
                "{tag}{noun}迁移完成: 更新={moved}, 已是目标版本={skipped}",
                tag=tag,
                noun=noun,
                moved=moved_count,
                skipped=skipped_count,
            )
        )
        return True

    def staged_migration_counts(self) -> Tuple[int, int]:
        """返回待迁移的差分组输出数与完整资源文件数。"""
        return len(self._staged_patch_targets()), len(self._staged_complete_targets())

    def _staged_complete_targets(self) -> List[Dict]:
        """返回索引中需要完整下载、不走差分组输出的资源项。"""
        resources = (self.index_file or {}).get("resource", [])
        return [r for r in resources if not _is_diff_resource(r["dest"])]

    def _staged_patch_targets(self) -> List[Dict]:
        """返回需要从差分组输出迁移的目标项，排除由完整资源覆盖的路径。"""
        resources = (self.index_file or {}).get("resource", [])
        complete_dests = {r["dest"] for r in resources if r.get("dest") and not _is_diff_resource(r["dest"])}
        patch_targets = []
        for group in self.get_group_infos():
            for dst_info in group.get("dstFiles", []):
                dest = dst_info["dest"]
                if dest in complete_dests:
                    # 官方逻辑中普通资源文件优先，patch 输出不覆盖这些完整资源。
                    continue
                patch_targets.append(dst_info)
        return patch_targets

    def _apply_staged_complete_files(
        self,
        download_dir: Path,
        *,
        progress: Optional[Progress] = None,
        stats: Optional["ApplyStats"] = None,
        label: Optional[str] = None,
        announce: bool = True,
    ) -> bool:
        """将下载阶段缓存的完整资源文件迁移到游戏目录；传入 progress 时并入同一个进度条。"""
        return self._migrate_staged(
            self._staged_complete_targets(),
            lambda dest: self._get_staged_complete_path(download_dir, dest),
            progress=progress,
            stats=stats,
            label=label,
            noun=t("完整资源文件"),
            announce=announce,
        )

    def _apply_delete_files(
        self,
        delete_files: List[str],
        *,
        quiet: bool = False,
        stats: Optional["ApplyStats"] = None,
    ) -> int:
        """按清单删除补丁，返回成功删除的普通文件数。

        quiet 为 True 时省略逐文件日志，stats 给出时累计删除数。
        indexFile.json 的 deleteFiles 字段明确列出应删除的旧资源
        残留会导致 UE 挂载覆盖新文件、热更卡死
        """
        removed = 0
        failed = 0
        for dest in delete_files or []:
            try:
                rel = _resource_rel_path(dest)
            except IncrementalError:
                logger.debug(t("跳过非法 deleteFiles 路径: {dest}", dest=dest))
                continue
            full = self.game_folder / rel
            if not full.exists():
                logger.debug(t("deleteFiles 目标不存在，跳过: {dest}", dest=dest))
                continue
            if full.is_dir():
                logger.debug(t("跳过 deleteFiles 目录: {dest}", dest=dest))
                continue
            try:
                full.unlink()
                removed += 1
            except OSError as e:
                failed += 1
                logger.debug(t("删除废弃文件失败 {dest}: {e}", dest=dest, e=e))
        if stats is not None:
            stats.deleted += removed
        if removed and not quiet and stats is None:
            logger.warning(t("已清理 {count} 个废弃补丁", count=removed))
        if failed:
            logger.warning(t("{count} 个废弃补丁删除失败", count=failed))
        return removed

    def _apply_staged_patch_files(
        self,
        download_dir: Path,
        *,
        progress: Optional[Progress] = None,
        stats: Optional["ApplyStats"] = None,
        label: Optional[str] = None,
        announce: bool = True,
    ) -> bool:
        """将已校验的增量输出文件统一迁移到游戏目录；传入 progress 时并入同一个进度条。"""
        return self._migrate_staged(
            self._staged_patch_targets(),
            lambda dest: self._get_staged_patch_path(download_dir, dest),
            progress=progress,
            stats=stats,
            label=label,
            noun=t("增量输出"),
            empty_note=t("没有需要迁移的增量输出文件"),
            already_verified=self._is_staged_patch_verified_in_this_run,
            announce=announce,
        )

    def apply_incremental(self) -> bool:
        """应用已下载的增量更新包；单包入口，自带进度条与一份统计。"""
        stats = ApplyStats()
        progress = create_apply_progress()
        with progress:
            ok = self.apply_into(progress, stats)
        report_apply(stats)
        return ok

    def prepare_apply(
        self,
        label: Optional[str] = None,
        *,
        warn_failures: bool = False,
        announce: bool = True,
        select_applier: bool = True,
    ) -> Optional[List[Dict]]:
        """检查下载缓存与索引、按需选好补丁器，返回按输出总量降序排列的 group 列表。

        返回 None 表示本包当前不能应用（缺缓存、版本或服务器不符）；此时不应写任何游戏文件。
        warn_failures 为 True 时失败原因只记录警告并省略应用开始日志，用于不改游戏目录的预生成流程。
        announce 为 False 时省略准备与补丁器日志，由调用方合并输出；select_applier 为 False 时
        只读取缓存与索引，调用方可在确认仍需合并后再选补丁器。
        """
        tag = f"[{label}] " if label else ""
        log_failure = logger.warning if warn_failures else logger.error
        if announce and not warn_failures:
            logger.info(t("{tag}正在准备应用增量更新...", tag=tag))
        download_dir = self.download_dir
        version_file = download_dir / VERSION_INFO

        if not download_dir.exists() or not version_file.exists():
            log_failure(t("{tag}未找到增量更新包，请先执行 'ww incremental' 下载", tag=tag))
            return None

        try:
            version_info = json.loads(version_file.read_text(encoding="utf-8"))
        except Exception:
            log_failure(t("{tag}增量更新版本信息损坏", tag=tag))
            return None

        if version_info.get("server") != self.server_type:
            log_failure(
                t(
                    "{tag}服务器不匹配: 预期 {expected}, 实际 {actual}",
                    tag=tag,
                    expected=version_info.get("server"),
                    actual=self.server_type,
                )
            )
            return None

        if announce and not warn_failures:
            logger.info(
                t(
                    "{tag}开始应用增量更新: {source} -> {target}",
                    tag=tag,
                    source=version_info.get("from_version"),
                    target=version_info.get("to_version"),
                )
            )
        index_file = download_dir / INDEX_FILE
        if not index_file.exists():
            log_failure(t("{tag}无法找到 indexFile.json", tag=tag))
            return None

        try:
            self._index_file = json.loads(index_file.read_text(encoding="utf-8"))
        except Exception:
            log_failure(t("{tag}无法解析 indexFile.json", tag=tag))
            return None

        # 每次应用都从空状态开始：上一次失败留在 staging 的文件必须重新校验。
        self.run = ApplyRun(version_info=version_info)
        group_infos = self.get_group_infos()
        if group_infos and select_applier:
            self.configure_applier(label=label, announce=announce, warn_failures=warn_failures)

        # 大文件优先：按 group 输出总量降序，让最大的先启动。
        return sorted(group_infos, key=lambda g: self._get_group_size(g), reverse=True)

    def configure_applier(
        self, *, label: Optional[str] = None, announce: bool = True, warn_failures: bool = False
    ) -> None:
        """为当前差分组选择并初始化补丁器；已经选过时直接返回。"""
        if self.run.applier is not None:
            return
        self.run.applier = self._select_applier()
        if self.run.applier == "krpatch":
            if announce and not warn_failures:
                tag = f"[{label}] " if label else ""
                log_krpatch_paths(krpatch_display_paths([self]), tag=tag)
        elif self.run.applier == "hpatchz":
            is_ok, error_msg = check_hpatchz_requirements()
            if not is_ok:
                raise IncrementalError(error_msg)
            if announce and not warn_failures:
                logger.info(t("正在准备 hpatchz 工具..."))
            self.run.hpatchz_path = get_hpatchz_path(self.tool_cache_dir)
        else:
            raise IncrementalError(check_patch_applier(self.tool_cache_dir)[1])

    def run_apply_jobs(
        self,
        jobs: List[tuple],
        progress: Progress,
        tracker: "GroupActivityTracker",
        overall_task: Optional[TaskID] = None,
        tag: str = "",
    ) -> Dict[str, Dict[str, str]]:
        """把作业交给 scheduler 的线程池驱动。"""
        return run_apply_jobs(jobs, progress, tracker, overall_task, tag)

    def migrate_outputs(
        self, progress: Progress, stats: "ApplyStats", label: Optional[str] = None, *, announce: bool = True
    ) -> bool:
        """迁移已校验的输出、删除废弃补丁、登记版本并清理下载目录。

        announce 为 False 时省略迁移开始与删除日志，由调用方合并输出。
        """
        tag = f"[{label}] " if label else ""
        download_dir = self.download_dir
        index_file = download_dir / INDEX_FILE

        if not self._apply_staged_patch_files(
            download_dir, progress=progress, stats=stats, label=label, announce=announce
        ):
            if announce:
                logger.warning(t("{tag}增量输出迁移失败，请运行 'ww sync' 修复。", tag=tag))
            return False

        if not self._apply_staged_complete_files(
            download_dir, progress=progress, stats=stats, label=label, announce=announce
        ):
            if announce:
                logger.warning(t("{tag}完整文件迁移失败，请运行 'ww sync' 修复。", tag=tag))
            return False

        delete_files = (self.index_file or {}).get("deleteFiles", [])
        if delete_files:
            self._apply_delete_files(delete_files, quiet=not announce, stats=stats)

        logger.debug(t("{tag}正在保存索引并清理临时目录...", tag=tag))
        saved_index = self.cache_dir / INDEX_FILE
        if index_file.exists():
            shutil.copy2(index_file, saved_index)
            logger.debug(t("{tag}已保存索引到缓存", tag=tag))

        # 先提交分包断点；登记失败时保留下载目录，允许继续校验和应用。
        self._update_local_version(self.run.target_version)
        try:
            shutil.rmtree(download_dir)
            self._drop_digest_prefix(download_dir)
            logger.debug(t("{tag}已清理增量下载目录", tag=tag))
        except OSError as e:
            # 已完成迁移和版本登记；仅临时清理失败不应伪装成更新失败。
            logger.warning(t("{tag}增量更新已完成，但临时下载目录清理失败: {e}", tag=tag, e=e))

        self._cleanup_cache_dir()
        logger.debug(t("{tag}已清理缓存临时目录", tag=tag))

        return True

    def apply_into(self, progress: Progress, stats: "ApplyStats", label: Optional[str] = None) -> bool:
        """单包应用入口：自带总进度任务，结束后统计累加进 stats。"""
        tag = f"[{label}] " if label else ""
        stats.remember_pack(label)
        all_groups = self.prepare_apply(label, select_applier=False)
        if all_groups is None:
            return False
        group_infos = self.staged_groups_pending(all_groups)
        premerged = len(all_groups) - len(group_infos)
        if premerged:
            stats.record_premerged(label, premerged)
        if group_infos:
            self.configure_applier()
            max_workers = max(1, min(apply_workers(), len(group_infos)))
            logger.info(
                t(
                    "{tag}开始合并 {count} 个增量包，并发 {workers} 个；部分大文件可能耗时数分钟，请勿中断进程。",
                    tag=tag,
                    count=len(group_infos),
                    workers=max_workers,
                )
            )

            tracker = GroupActivityTracker(progress)
            task_id = progress.add_task(
                t("{tag}[bold cyan]应用增量包", tag=tag), total=len(group_infos), kind="overall"
            )
            results = self.run_apply_jobs([(self, group) for group in group_infos], progress, tracker, task_id, tag)
            tracker.close()
            progress.remove_task(task_id)
            stats.add(label, results.get(self.result_key, {}))
        if stats.failed:
            return False
        if not self.migrate_outputs(progress, stats, label):
            stats.record_migration_failure(label)
            return False
        return True

    def _apply_single_group(
        self,
        group: Dict,
        download_dir: Path,
        log_info,
        log_warning,
        log_error,
        status_callback: Optional[Callable[[str], None]] = None,
        *,
        mutate_game: bool = True,
        session: Optional[DownloadSession] = None,
    ) -> tuple:
        """应用单个增量更新组；mutate_game 为 False 时只写 staging，不改游戏目录。"""
        krpdiff_name = group.get("dest")
        src_files = group.get("srcFiles", [])
        dst_files = group.get("dstFiles", [])

        def set_status(msg: str):
            if status_callback:
                status_callback(msg)

        set_status(t("检查资源信息"))
        if not krpdiff_name or not src_files or not dst_files:
            return krpdiff_name, "failed"

        def fallback_all() -> tuple:
            """整组回退为完整下载：数失败文件并把「有失败」翻成 failed。

            这段判断原本在 5 处一模一样地展开（源缺失/MD5 不符/krpatch 失败/hpatchz 失败/
            源不可用），改其中一处的返回值就会和其余几处不一致。
            """
            failed_count = self._fallback_download_group(
                dst_files, download_dir, log_info, log_error, set_status, session=session
            )
            return krpdiff_name, "failed" if failed_count > 0 else "success"

        # 检查是否所有 dst 文件都已经是最新版本（跳过已完成的分组）
        set_status(t("检查目标文件"))
        dst_by_md5 = {d["md5"]: d for d in dst_files}
        all_dst_done = True
        for dst_info in dst_files:
            dst_full = _game_path(self.game_folder, dst_info["dest"])
            if not dst_full.exists() or dst_full.stat().st_size != int(dst_info["size"]):
                all_dst_done = False
                break
        if all_dst_done:
            # 大小匹配，抽样第一个文件做 MD5 确认，避免在跳过路径上重复校验所有 dstFiles。
            set_status(t("校验目标文件"))
            first_dst_full = _game_path(self.game_folder, dst_files[0]["dest"])
            if _calculate_file_md5(first_dst_full) == dst_files[0]["md5"]:
                log_info(t("所有文件已为目标版本，跳过 {count} 个文件", count=len(dst_files)))
                return krpdiff_name, "skipped"

        # 上次 apply 中断时输出可能已经在 staging 里；校验通过就直接复用，避免重跑大补丁
        staged_outputs = [(d, self._get_staged_patch_path(download_dir, d["dest"])) for d in dst_files]
        if all(p.exists() and p.stat().st_size == int(d["size"]) for d, p in staged_outputs):
            set_status(t("校验已暂存的输出"))
            if all(self._is_file_verified(p, int(d["size"]), d["md5"]) for d, p in staged_outputs):
                for d, _ in staged_outputs:
                    self.run.mark_staged_verified(d["dest"])
                log_info(t("复用上次已校验的增量输出: {count} 个文件", count=len(dst_files)))
                return krpdiff_name, "success"

        # 检查第一个源文件的状态（决定运行 hpatchz 还是回退下载）
        set_status(t("检查源文件"))
        first_src = src_files[0]
        first_src_path = first_src["dest"]
        first_src_md5 = first_src["md5"]
        first_src_full = _game_path(self.game_folder, first_src_path)
        backup_path = _backup_path(first_src_full)

        # 只计算一次 MD5，缓存复用
        first_local_md5 = None
        if first_src_full.exists():
            first_local_md5 = _calculate_file_md5(first_src_full)
        elif backup_path.exists():
            first_local_md5 = _calculate_file_md5(backup_path)

        if first_local_md5 is None:
            # 源文件不存在，回退下载所有 dst 文件
            set_status(t("源文件缺失，回退下载 {count} 个文件", count=len(dst_files)))
            logger.debug(
                t(
                    "源文件不存在: {src}, 回退下载 {count} 个文件",
                    src=first_src_path,
                    count=len(dst_files),
                )
            )
            return fallback_all()

        # 检查 MD5：必须是 src 版本或已经是 dst 版本
        if first_local_md5 in dst_by_md5:
            # 已经是目标版本，但其他 dst 文件可能缺失（多文件 group 场景）
            # 仍需运行 hpatchz 来生成其他输出文件
            pass
        elif first_local_md5 != first_src_md5:
            # 源文件与索引记录的旧版本不同（例如另一渠道的原装文件），整组回退为完整下载，不中断整次更新。
            set_status(t("源文件校验失败，回退下载 {count} 个文件", count=len(dst_files)))
            log_warning(
                t(
                    "源文件 MD5 不匹配: {src} (期望 {expected}... 或 dst MD5, 实际 {actual}...)，"
                    "回退全量下载 {count} 个文件",
                    src=first_src_path,
                    expected=first_src_md5[:16],
                    actual=first_local_md5[:16],
                    count=len(dst_files),
                )
            )
            return fallback_all()

        # 从备份恢复
        if backup_path.exists() and not first_src_full.exists():
            if not mutate_game:
                set_status(t("源文件待恢复，回退下载 {count} 个文件", count=len(dst_files)))
                log_warning(
                    t(
                        "源文件缺失且存在中断备份，预合并补丁不改游戏目录，回退下载 {count} 个文件",
                        count=len(dst_files),
                    )
                )
                return fallback_all()
            set_status(t("恢复中断文件"))
            try:
                shutil.move(backup_path, first_src_full)
            except OSError as e:
                log_error(t("无法恢复中断的更新 {src}: {e}", src=first_src_path, e=e))
                return krpdiff_name, "failed"
            log_info(t("恢复中断的更新: {src}", src=first_src_path))
            first_local_md5 = _calculate_file_md5(first_src_full)

        set_status(t("检查增量包"))
        krpdiff_path = download_dir / _resource_rel_path(krpdiff_name)
        if not krpdiff_path.exists():
            log_error(t("增量包不存在: {pack}", pack=krpdiff_name))
            return krpdiff_name, "failed"

        patch_temp_dir = self.cache_dir / "patch_temp"
        patch_temp_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="ww_patch_", dir=patch_temp_dir) as temp_dir:
            set_status(t("准备临时目录"))
            output_dir = Path(temp_dir) / "output"
            output_dir.mkdir(parents=True, exist_ok=True)

            if self.run.applier == "krpatch" and self.run.krpatch_path is not None:
                source_error = self._ensure_patch_sources(src_files, mutate_game=mutate_game)
                if source_error:
                    set_status(t("源文件不可用，回退下载 {count} 个文件", count=len(dst_files)))
                    log_warning(t("{error}，回退全量下载 {count} 个文件", error=source_error, count=len(dst_files)))
                    return fallback_all()

                # krpatch 直接读游戏目录、直接写临时输出目录（不再 copy 源文件），
                # 用官方 index 的 md5 作为 --expect 真值，同时在二进制内逐文件比对。
                verified_dests, needs_fallback, patch_error = self._run_krpatch(
                    krpdiff_path, output_dir, dst_files, status_callback=set_status
                )
                if patch_error:
                    set_status(t("krpatch 失败，回退下载 {count} 个文件", count=len(dst_files)))
                    log_warning(
                        t(
                            "krpatch 应用失败，回退到完整下载: {src} 等 {count} 个文件（{error}）",
                            src=first_src_path,
                            count=len(dst_files),
                            error=patch_error,
                        )
                    )
                    return fallback_all()
            else:
                verified_dests, needs_fallback = set(), set()
                if not self._run_hpatchz(
                    krpdiff_path,
                    output_dir,
                    src_files,
                    status_callback=set_status,
                    error_callback=log_error,
                ):
                    set_status(t("hpatchz 失败，回退下载 {count} 个文件", count=len(dst_files)))
                    log_warning(
                        t(
                            "hpatchz 应用失败，回退到完整下载: {src} 等 {count} 个文件",
                            src=first_src_path,
                            count=len(dst_files),
                        )
                    )
                    return fallback_all()

            # 输出已就位，缓存到 staging，最后统一迁移到游戏目录
            set_status(t("缓存输出文件"))
            fail_count = 0
            for index, dst_info in enumerate(dst_files, 1):
                set_status(t("缓存输出 {index}/{count}", index=index, count=len(dst_files)))
                dst_rel_path = dst_info["dest"]
                output_file = output_dir / _resource_rel_path(dst_rel_path)
                staged_path = self._get_staged_patch_path(download_dir, dst_rel_path)
                dest_key = self._krpatch_key(dst_rel_path)

                if dest_key in needs_fallback:
                    set_status(t("输出与官方校验不一致，回退下载 {index}/{count}", index=index, count=len(dst_files)))
                    log_warning(t("输出文件与官方 md5 不一致: {dest}, 回退下载", dest=dst_rel_path))
                    if not self._download_full_file_to_stage(dst_info, staged_path, log_error, session=session):
                        fail_count += 1
                        log_error(t("回退下载也失败: {dest}", dest=dst_rel_path))
                    continue

                if not output_file.exists():
                    set_status(t("输出缺失，回退下载 {index}/{count}", index=index, count=len(dst_files)))
                    log_warning(t("输出文件未生成: {dest}, 回退下载", dest=dst_rel_path))
                    if not self._download_full_file_to_stage(dst_info, staged_path, log_error, session=session):
                        fail_count += 1
                        log_error(t("回退下载也失败: {dest}", dest=dst_rel_path))
                    continue

                # krpatch 已用 --expect 对过官方 md5，不再重复读一遍大文件。
                if dest_key not in verified_dests:
                    set_status(t("校验输出 {index}/{count}", index=index, count=len(dst_files)))
                    if not self._is_file_verified(output_file, int(dst_info["size"]), dst_info["md5"], use_cache=False):
                        set_status(t("输出校验失败，回退下载 {index}/{count}", index=index, count=len(dst_files)))
                        log_warning(t("输出文件校验失败: {dest}, 回退下载", dest=dst_rel_path))
                        if not self._download_full_file_to_stage(dst_info, staged_path, log_error, session=session):
                            fail_count += 1
                            log_error(t("回退下载也失败: {dest}", dest=dst_rel_path))
                        continue

                staged_path.parent.mkdir(parents=True, exist_ok=True)
                if staged_path.exists():
                    staged_path.unlink()
                shutil.move(output_file, staged_path)
                self._record_moved_digest(output_file, staged_path, dst_info.get("md5"))
                self.run.mark_staged_verified(dst_rel_path)

            if fail_count > 0:
                return krpdiff_name, "partial_failed"

            return krpdiff_name, "success"

    def _fallback_download_group(
        self,
        dst_files: List[Dict],
        download_dir: Path,
        log_info,
        log_error,
        set_status: Callable[[str], None],
        *,
        session: Optional[DownloadSession] = None,
    ) -> int:
        """整组回退为完整文件下载，返回失败个数。"""
        failed_count = 0
        for index, dst_info in enumerate(dst_files, 1):
            set_status(t("回退下载 {index}/{count}", index=index, count=len(dst_files)))
            staged_path = self._get_staged_patch_path(download_dir, dst_info["dest"])
            if not self._download_full_file_to_stage(dst_info, staged_path, log_error, session=session):
                failed_count += 1
                log_error(t("下载失败: {dest}", dest=dst_info["dest"]))
            else:
                log_info(t("已缓存完整文件: {dest}", dest=dst_info["dest"]))
        return failed_count

    def _download_full_file_to_stage(
        self,
        dst_info: Dict,
        staged_path: Path,
        error_callback: Optional[Callable[[str], None]] = None,
        *,
        session: Optional[DownloadSession] = None,
    ) -> bool:
        """下载完整文件到指定缓存路径，不直接修改游戏目录"""
        dest = dst_info["dest"]
        expected_md5 = dst_info["md5"]
        expected_size = int(dst_info["size"])

        if self._is_file_verified(staged_path, expected_size, expected_md5):
            self.run.mark_staged_verified(dest)
            return True
        self.check_download_space([{"path": staged_path, "size": expected_size}])
        if staged_path.exists():
            staged_path.unlink()

        url = self._build_resource_url(dst_info, fallback_base=self._full_resource_base())
        if not url:
            message = t("无法获取资源路径")
            if error_callback:
                error_callback(message)
            else:
                logger.error(message)
            return False

        logger.debug(t("下载完整文件到缓存: {dest}", dest=dest))
        success = self._download_and_verify(
            url,
            staged_path,
            expected_size,
            expected_md5,
            error_callback=error_callback,
            suppress_success_log=True,
            session=session,
        )
        if success:
            self._remember_digest(staged_path, expected_md5)
            self.run.mark_staged_verified(dest)
        return success

    KRPATCH_MIN_TIMEOUT = 600.0
    # krpatch 吞吐的保守下限（MiB/s），用于推算单组超时。
    KRPATCH_MIN_MB_PER_S = 20.0

    def _select_applier(self) -> Optional[str]:
        """选补丁应用器：优先原生 krpatch，否则回退 wine + hpatchz。

        WW_APPLIER=hpatchz 可强制旧路径（调试/对照用）。
        """
        forced = (os.environ.get("WW_APPLIER") or "").strip().lower()
        if forced in ("hpatchz", "wine"):
            return "hpatchz" if check_hpatchz_requirements()[0] else None
        if forced not in ("", "auto", "krpatch"):
            logger.warning(t("未知的 WW_APPLIER={value}，按 auto 处理", value=forced))

        krpatch = get_krpatch_path(self.tool_cache_dir)
        if krpatch is not None:
            self.run.krpatch_path = krpatch
            return "krpatch"
        if forced == "krpatch":
            return None
        return "hpatchz" if check_hpatchz_requirements()[0] else None

    def _krpatch_key(self, dest: str) -> str:
        """统一容器/清单路径的比较键（都走 '/' 分隔的相对路径）。"""
        return _resource_rel_path(dest).as_posix()

    def _ensure_patch_sources(self, src_files: List[Dict], *, mutate_game: bool = True) -> Optional[str]:
        """krpatch 直接读游戏目录，动手前要确认真实源文件都在。

        返回 None 表示就绪；否则返回不能继续的原因（调用方整组回退全量下载）。
        mutate_game 为 False 时不从 .bak 恢复源文件，只返回缺失原因。
        """
        for src in src_files:
            rel_path = _resource_rel_path(src["dest"])
            path = self.game_folder / rel_path
            if path.exists():
                continue
            backup = _backup_path(path)
            if not backup.exists():
                return t("源文件缺失: {dest}", dest=src["dest"])
            if not mutate_game:
                return t("源文件缺失且存在中断备份: {dest}", dest=src["dest"])
            try:
                shutil.move(backup, path)
            except OSError as e:
                return t("无法恢复中断的更新 {dest}: {e}", dest=src["dest"], e=e)
            logger.info(t("恢复中断的更新: {dest}", dest=src["dest"]))
        return None

    def _krpatch_timeout(self, dst_files: List[Dict]) -> float:
        """按输出字节数给 krpatch 超时；环境变量 WW_KRPATCH_TIMEOUT 可覆盖。"""
        override = os.environ.get("WW_KRPATCH_TIMEOUT")
        if override:
            try:
                # 显式覆盖按原意生效（调试/慢盘用），只挡掉非正数
                return max(1.0, float(override))
            except ValueError:
                logger.warning(t("WW_KRPATCH_TIMEOUT 不是数字: {value}，已忽略", value=override))
        total = sum(int(item.get("size") or 0) for item in dst_files)
        return max(self.KRPATCH_MIN_TIMEOUT, total / (self.KRPATCH_MIN_MB_PER_S * (1 << 20)))

    def _run_krpatch(
        self,
        krpdiff_path: Path,
        output_dir: Path,
        dst_files: List[Dict],
        status_callback: Optional[Callable[[str], None]] = None,
    ) -> Tuple[set, set, Optional[str]]:
        """用原生 krpatch 应用一个分组。

        返回 (verified_dests, needs_fallback, error)：
        verified_dests 是已经在二进制内部与官方 md5 对过的输出（不必再读一遍）；
        needs_fallback 是输出对不上或缺失、要回退完整下载的文件；
        error 非空表示整个分组不可用（旧文件缺失、补丁损坏、超时……）。
        """
        all_dests = {self._krpatch_key(item["dest"]) for item in dst_files}

        def set_status(msg: str):
            if status_callback:
                status_callback(msg)

        if self.run.krpatch_path is None:
            return set(), all_dests, t("未配置 krpatch 路径")

        patch_temp_dir = self.cache_dir / "patch_temp"
        patch_temp_dir.mkdir(parents=True, exist_ok=True)
        stem = Path(krpdiff_path).stem
        expect_path = patch_temp_dir / f"expect_{stem}.tsv"
        result_path = patch_temp_dir / f"result_{stem}.json"

        try:
            lines = []
            for item in dst_files:
                dest = str(item["dest"]).replace("\\", "/")
                lines.append(f"{dest}\t{int(item['size'])}\t{item['md5']}\n")
            expect_path.write_text("".join(lines), encoding="utf-8")
        except (OSError, KeyError, ValueError) as e:
            return set(), all_dests, t("无法写入期望值表: {e}", e=e)

        cmd = [
            str(self.run.krpatch_path),
            "apply",
            "--old-root",
            str(self.game_folder),
            "--out-root",
            str(output_dir),
            "--workers",
            "1",
            "--expect",
            str(expect_path),
            "--json",
            str(result_path),
            str(krpdiff_path),
        ]
        logger.debug(f"Running krpatch: {' '.join(cmd)}")
        set_status(t("应用差分"))
        timeout = self._krpatch_timeout(dst_files)
        tail: List[str] = []
        progress_state: List[int] = []
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as e:
            return set(), all_dests, t("无法启动 krpatch: {e}", e=e)

        def drain_stderr(stream) -> None:
            # 进度行用 \r 刷新，按块读再取最后一个百分比，不依赖行边界
            buf = ""
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                buf = (buf + chunk)[-4096:]
                matches = re.findall(r"(\d+(?:\.\d+)?)%", buf)
                if matches:
                    pct = int(float(matches[-1]))
                    if not progress_state or progress_state[-1] != pct:
                        progress_state.append(pct)
                tail.append(chunk)
                if len(tail) > 16:
                    del tail[:-16]

        reader = threading.Thread(target=drain_stderr, args=(proc.stderr,), daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout
        shown = -1
        try:
            while True:
                try:
                    proc.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    if progress_state and progress_state[-1] != shown:
                        shown = progress_state[-1]
                        set_status(t("应用差分 {percent}%", percent=shown))
                    if time.monotonic() > deadline:
                        proc.kill()
                        proc.wait(timeout=10)
                        return (
                            set(),
                            all_dests,
                            t(
                                "krpatch 超时（{seconds}s），可用 WW_KRPATCH_TIMEOUT 调大",
                                seconds=int(timeout),
                            ),
                        )
        finally:
            reader.join(timeout=5)
            if proc.stderr is not None:
                proc.stderr.close()
            stderr_text = "".join(tail)
            with contextlib.suppress(OSError):
                expect_path.unlink()

        set_status(t("检查 krpatch 结果"))
        data = None
        if result_path.exists():
            try:
                data = json.loads(result_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            finally:
                with contextlib.suppress(OSError):
                    result_path.unlink()

        if proc.returncode not in (0, 3) or not isinstance(data, dict):
            detail = ""
            if isinstance(data, dict):
                groups = data.get("groups") or []
                first = groups[0] if groups else {}
                detail = str(first.get("error") or "")
            if not detail:
                detail = stderr_text.strip().splitlines()[-1] if stderr_text.strip() else ""
            if detail:
                return set(), all_dests, t("退出码 {code}：{detail}", code=proc.returncode, detail=detail)
            return set(), all_dests, t("退出码 {code}", code=proc.returncode)

        files: Dict[str, Dict] = {}
        for group in data.get("groups") or []:
            for item in group.get("files") or []:
                try:
                    files[self._krpatch_key(item["path"])] = item
                except (IncrementalError, KeyError):
                    continue

        verified: set = set()
        needs_fallback: set = set()
        for item in dst_files:
            key = self._krpatch_key(item["dest"])
            entry = files.get(key)
            if entry is None:
                needs_fallback.add(key)
            elif entry.get("matched") is True:
                verified.add(key)
            elif entry.get("matched") is False:
                needs_fallback.add(key)
            # matched 为 None（期望值表没覆盖到）时留给 Python 侧自己校验
        if needs_fallback:
            logger.debug(t("krpatch 输出待回退: {files}", files=sorted(needs_fallback)))
        return verified, needs_fallback, None

    def _run_hpatchz(
        self,
        krpdiff_path: Path,
        output_dir: Path,
        src_files: List[Dict],
        temp_olddir: Optional[Path] = None,
        status_callback: Optional[Callable[[str], None]] = None,
        error_callback: Optional[Callable[[str], None]] = None,
    ) -> bool:
        """运行 hpatchz 应用增量包

        Args:
            krpdiff_path: 增量包路径
            output_dir: 输出目录
            src_files: 源文件列表（包含 dest 和 md5）
            temp_olddir: 预创建的临时源文件目录
            status_callback: 状态回调，用于刷新当前增量包子任务
            error_callback: 错误日志回调，用于在 Rich Progress 上方统一输出
        """

        def set_status(msg: str):
            if status_callback:
                status_callback(msg)

        def emit_error(msg: str):
            if error_callback:
                error_callback(msg)
            else:
                logger.error(msg)

        # 自己建的临时源文件目录由自己在 finally 清理；调用方预建的目录仍由调用方负责。
        owns_olddir = temp_olddir is None
        if temp_olddir is None:
            set_status(t("准备 hpatchz 源文件"))
            # 为当前 group 创建临时源文件目录
            patch_temp_dir = self.cache_dir / "patch_temp"
            patch_temp_dir.mkdir(parents=True, exist_ok=True)
            temp_olddir = patch_temp_dir / f"olddir_{Path(krpdiff_path).stem}"
            try:
                if temp_olddir.exists():
                    shutil.rmtree(temp_olddir)
                temp_olddir.mkdir(parents=True)
            except OSError as e:
                emit_error(t("无法准备 hpatchz 源文件目录: {e}", e=e))
                return False
        olddir = temp_olddir

        try:
            if owns_olddir:
                # 复制所有源文件到临时目录
                for index, src_file in enumerate(src_files, 1):
                    set_status(t("复制源文件 {index}/{count}", index=index, count=len(src_files)))
                    src_rel_path = _resource_rel_path(src_file["dest"])
                    src_full_path = self.game_folder / src_rel_path
                    dst_full_path = olddir / src_rel_path

                    if src_full_path.exists():
                        dst_full_path.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_full_path, dst_full_path)
            return self._invoke_hpatchz(olddir, krpdiff_path, output_dir, set_status, emit_error)
        finally:
            if owns_olddir:
                shutil.rmtree(olddir, ignore_errors=True)

    def _invoke_hpatchz(
        self,
        olddir: Path,
        krpdiff_path: Path,
        output_dir: Path,
        set_status: Callable[[str], None],
        emit_error: Callable[[str], None],
    ) -> bool:
        """跑 hpatchz 命令并判定结果；源文件目录的准备与清理由调用方负责。"""
        if platform.system() == "Windows":
            cmd = [
                str(self.run.hpatchz_path),
                "-f",
                str(olddir.absolute()) + "/",
                str(krpdiff_path.absolute()),
                str(output_dir.absolute()) + "/",
            ]
        else:
            cmd = [
                "wine",
                str(self.run.hpatchz_path),
                "-f",
                str(olddir.absolute()) + "/",
                str(krpdiff_path.absolute()),
                str(output_dir.absolute()) + "/",
            ]

        set_status(t("运行 hpatchz"))
        logger.debug(f"Running hpatchz: {' '.join(cmd)}")
        timeout = self._hpatchz_timeout(krpdiff_path)
        result = None
        for attempt in range(1, 4):
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
                )
            except subprocess.TimeoutExpired:
                emit_error(
                    t(
                        "hpatchz 超时 ({seconds}s，补丁 {size}MB)，可用环境变量 WW_HPATCHZ_TIMEOUT 调大",
                        seconds=int(timeout),
                        size=f"{krpdiff_path.stat().st_size / (1 << 20):.0f}",
                    )
                )
                return False
            if result.returncode == 0:
                break
            stderr = result.stderr or ""
            # 多个 hpatchz 同时冷启动时会抢 wineserver，重试即可
            if attempt < 3 and ("wine server" in stderr or "cannot connect to it" in stderr):
                emit_error(
                    t(
                        "wine server 未就绪，{seconds}s 后重试（{attempt}/3）",
                        seconds=attempt * 3,
                        attempt=attempt,
                    )
                )
                time.sleep(attempt * 3)
                continue
            break

        set_status(t("检查 hpatchz 结果"))
        if result is None:
            emit_error(t("hpatchz 未能启动"))
            return False
        if result.returncode != 0:
            emit_error(t("hpatchz 运行失败: {error}", error=result.stderr))
            return False

        return True

    HPATCHZ_MIN_TIMEOUT = 600.0
    HPATCHZ_TIMEOUT_PER_MB = 4.0
    HPATCHZ_MAX_TIMEOUT = 6 * 3600.0

    def _hpatchz_timeout(self, krpdiff_path: Path) -> float:
        """按补丁体积给 hpatchz 超时；wine 下大补丁可能跑几十分钟。"""
        override = os.environ.get("WW_HPATCHZ_TIMEOUT")
        if override:
            try:
                return max(60.0, float(override))
            except ValueError:
                logger.warning(t("WW_HPATCHZ_TIMEOUT 不是数字: {value}，已忽略", value=override))
        try:
            size_mb = krpdiff_path.stat().st_size / (1 << 20)
        except OSError:
            size_mb = 0.0
        return min(
            self.HPATCHZ_MAX_TIMEOUT,
            max(self.HPATCHZ_MIN_TIMEOUT, size_mb * self.HPATCHZ_TIMEOUT_PER_MB),
        )

    def _get_cached_target_version(self, download_dir: Path) -> Optional[str]:
        """从增量下载元信息或 API 配置获取目标版本"""
        version_file = download_dir / VERSION_INFO
        if version_file.exists():
            try:
                target_version = json.loads(version_file.read_text(encoding="utf-8")).get("to_version")
                if target_version:
                    return target_version
            except Exception:
                pass
        return self.get_target_version() or None

    def collect_verification(self) -> Optional[Dict[str, Any]]:
        """读取增量索引并返回待校验的新版本文件；索引不可用时记录错误并返回 None。"""
        download_dir = self.download_dir
        index_file = download_dir / INDEX_FILE
        cache_index_file = self.cache_dir / INDEX_FILE

        if not index_file.exists() and not cache_index_file.exists():
            logger.error(t("未找到增量更新的 indexFile.json，请先执行 'ww incremental' 下载"))
            return None
        index_file = index_file if index_file.exists() else cache_index_file
        try:
            index_data = json.loads(index_file.read_text(encoding="utf-8"))
        except Exception:
            logger.error(t("无法解析 indexFile.json"))
            return None

        expected_files = {}
        for group in index_data.get("groupInfos", []):
            for item in group.get("dstFiles", []):
                dest = item.get("dest")
                if dest and item.get("md5") and item.get("size") is not None and not _is_diff_resource(dest):
                    expected_files[dest] = item
        for item in index_data.get("resource", []):
            dest = item.get("dest")
            if dest and item.get("md5") and item.get("size") is not None and not _is_diff_resource(dest):
                # resource 中的完整资源优先，贴近 BugFix File 使用 Resource File 的处理。
                expected_files[dest] = item

        if not expected_files:
            logger.error(t("indexFile.json 中没有可校验的新版本游戏文件"))
            return None
        return {
            "index": index_data,
            "files": list(expected_files.values()),
            "by_dest": expected_files,
            "target": self._get_cached_target_version(download_dir),
        }

    def verify_new_version(self) -> bool:
        """校验新版本文件状态，用于增量更新后的检查。"""
        return verify_engines([self])

    def _cleanup_cache_dir(self) -> None:
        """清理缓存中的临时目录（patch_temp、回退下载、修复下载等）"""
        temp_subdirs = ["patch_temp", "full_download_temp", "repair_download_temp"]
        cleaned = 0
        for name in temp_subdirs:
            subdir = self.cache_dir / name
            if subdir.exists():
                try:
                    shutil.rmtree(subdir)
                    cleaned += 1
                except OSError as e:
                    logger.warning(t("无法清理临时目录 {path}: {e}", path=subdir, e=e))
        if cleaned:
            logger.debug(t("已清理 {count} 个缓存临时目录", count=cleaned))

    def _find_resource_base(self) -> Optional[str]:
        """从 indexFile.json 或 API 配置获取资源路径前缀"""
        download_dir = self.download_dir
        index_file = download_dir / INDEX_FILE
        cache_index_file = self.cache_dir / INDEX_FILE

        if index_file.exists() or cache_index_file.exists():
            if not index_file.exists():
                index_file = cache_index_file
            try:
                data = json.loads(index_file.read_text(encoding="utf-8"))
                resources = data.get("resource", [])
                if resources:
                    from_folder = resources[0].get("fromFolder", "")
                    if from_folder:
                        return from_folder.rstrip("/")
            except Exception:
                pass

        patch_info = self._find_matching_patch()
        if patch_info:
            base_url = patch_info.get("baseUrl", "")
            if base_url:
                return base_url.rstrip("/")

        default_base = self.default_config.get("baseUrl", "")
        if default_base:
            return default_base.rstrip("/")

        return None

    def _download_and_verify(
        self,
        url: str,
        dest: Path,
        expected_size: int,
        expected_md5: Optional[str],
        progress: Optional[Progress] = None,
        overall_task_id: Optional[TaskID] = None,
        error_callback: Optional[Callable[[str], None]] = None,
        suppress_success_log: bool = False,
        session: Optional[DownloadSession] = None,
    ) -> bool:
        """下载单个文件并校验 MD5（大文件自动分段）；不给 progress 时不显示进度条。"""
        self.check_download_space([{"path": dest, "size": expected_size}])

        def emit_error(msg: str) -> None:
            if error_callback:
                error_callback(msg)
            elif progress is not None:
                emit_progress_log(progress, "ERROR", msg)
            else:
                logger.error(msg)

        if not download_single_file(
            url,
            dest,
            expected_size,
            progress,
            overall_task_id,
            expected_md5=expected_md5,
            log_error=emit_error,
            session=session,
        ):
            return False
        self._remember_digest(dest, expected_md5)
        if not suppress_success_log:
            logger.info(t("修复成功: {name}", name=dest.name))
        return True

    def _update_local_version(self, version_or_data):
        """更新本地版本，可接收版本字符串或 indexFile.json 数据"""
        if isinstance(version_or_data, dict):
            new_version = version_or_data.get("version") or version_or_data.get("to_version")
            if not new_version:
                group_infos = version_or_data.get("groupInfos", [])
                if not group_infos:
                    logger.warning(t("无法获取 groupInfos 信息"))
                    return
                krpdiff_name = Path(group_infos[0]["dest"]).stem
                parts = krpdiff_name.split("_")
                new_version = parts[1] if len(parts) >= 2 else None
        else:
            new_version = version_or_data

        if not new_version:
            logger.warning(t("无法获取新版本号"))
            return

        try:
            data = self.workspace.read_json(LAUNCHER_CONFIG)
        except ConfigError as e:
            logger.error(t("更新本地版本失败: {e}", e=e))
            return
        if not isinstance(data, dict):
            logger.debug(t("本地没有启动器配置，跳过版本登记"))
            return
        data["version"] = new_version
        try:
            self.workspace.write_json(LAUNCHER_CONFIG, data)
        except ConfigError as e:
            logger.error(t("更新本地版本失败: {e}", e=e))
            return
        logger.info(t("本地版本已更新: {version}", version=new_version))


class _RepairTarget(NamedTuple):
    plan_index: int
    engine: "IncrementalManager"
    item: Dict[str, Any]
    final_path: Path


class _StagedRepair(NamedTuple):
    target: _RepairTarget
    staged_path: Path


class _RepairDownload(NamedTuple):
    target: _RepairTarget
    staged_path: Path
    url: str


def verify_engines(engines: Sequence["IncrementalManager"]) -> bool:
    """一次校验多个分包的增量目标文件，共用校验和修复进度。

    首个失败分包之前已完成的分包登记版本，失败分包及其后续不登记。
    """
    plans: List[Tuple["IncrementalManager", Dict[str, Any]]] = []
    for engine in engines:
        plan = engine.collect_verification()
        if plan is None:
            return False
        plans.append((engine, plan))

    total_files = sum(len(plan["files"]) for _engine, plan in plans)
    logger.info(t("正在校验 {count} 个新版本文件...", count=total_files))
    entries = []
    for plan_index, (engine, plan) in enumerate(plans):
        for item in plan["files"]:
            entries.append(
                (
                    f"{plan_index}:{item['dest']}",
                    _game_path(engine.game_folder, item["dest"]),
                    int(item["size"]),
                    item["md5"],
                )
            )
    caches = {
        id(engine.digest_cache): engine.digest_cache for engine, _plan in plans if engine.digest_cache is not None
    }
    shared_cache = next(iter(caches.values())) if len(caches) == 1 else None
    with create_download_progress() as progress:
        status = check_files(entries, progress=progress, description=t("校验文件"), cache=shared_cache)

    repairs: List[_RepairTarget] = []
    ok_total = 0
    inconsistent_total = 0
    missing_total = 0
    for plan_index, (engine, plan) in enumerate(plans):
        inconsistent = []
        missing = []
        for item in plan["files"]:
            state = status.get(f"{plan_index}:{item['dest']}")
            if state == "ok":
                ok_total += 1
            elif state == "missing":
                missing.append(item["dest"])
            else:
                inconsistent.append(item["dest"])
        inconsistent_total += len(inconsistent)
        missing_total += len(missing)
        for dest in inconsistent + missing:
            item = plan["by_dest"][dest]
            size = int(item["size"])
            final_path = _game_path(engine.game_folder, dest)
            if engine._is_file_verified(final_path, size, item["md5"]):
                continue
            repairs.append(_RepairTarget(plan_index, engine, item, final_path))

    logger.info(
        t(
            "校验完成: 正常={ok}, 不一致={inconsistent}, 缺失={missing}",
            ok=ok_total,
            inconsistent=inconsistent_total,
            missing=missing_total,
        )
    )

    if not repairs:
        for engine, plan in plans:
            delete_files = plan["index"].get("deleteFiles", [])
            if delete_files:
                engine._apply_delete_files(delete_files)
            engine._update_local_version(plan["target"] or plan["index"])
        logger.info(t("所有游戏文件状态正常"))
        return True

    logger.warning(t("需要修复的游戏文件: {files}", files=[target.item["dest"] for target in repairs]))
    res_bases = {engine: engine._full_resource_base() for engine, _plan in plans}
    downloadable: List[_RepairDownload] = []
    prepopulated: List[_StagedRepair] = []
    url_errors: List[Tuple[int, str]] = []
    space_tasks: Dict["IncrementalManager", List[dict]] = {}
    for target in repairs:
        engine, item, final_path = target.engine, target.item, target.final_path
        size = int(item["size"])
        dest = item["dest"]
        staged_path = engine._get_repair_download_path(dest)
        if engine._is_file_verified(staged_path, size, item["md5"]):
            prepopulated.append(_StagedRepair(target, staged_path))
            continue
        url = engine._build_resource_url(item, res_bases[engine])
        if not url:
            url_errors.append((target.plan_index, dest))
            continue
        downloadable.append(_RepairDownload(target, staged_path, url))
        space_tasks.setdefault(engine, []).append({"path": staged_path, "size": size})

    for engine, pending in space_tasks.items():
        engine.check_download_space(pending)
    for engine, plan in plans:
        delete_files = plan["index"].get("deleteFiles", [])
        if delete_files:
            engine._apply_delete_files(delete_files)

    repair_count = 0
    fail_count = len(url_errors)
    failed_plans: Set[int] = {plan_index for plan_index, _dest in url_errors}
    for staged in prepopulated:
        target = staged.target
        if _safe_replace_file(staged.staged_path, target.final_path, lambda msg: logger.error("%s", msg)):
            target.engine._record_moved_digest(staged.staged_path, target.final_path, target.item["md5"])
            repair_count += 1
            logger.info(t("修复成功: {dest}", dest=target.item["dest"]))
        else:
            fail_count += 1
            failed_plans.add(target.plan_index)
            logger.error(t("修复失败: {dest}", dest=target.item["dest"]))

    if downloadable:
        for task in downloadable:
            if task.staged_path.exists():
                task.staged_path.unlink()
        total_size = sum(int(task.target.item["size"]) for task in downloadable)
        with create_download_progress() as progress:
            overall_task = progress.add_task(t("修复文件"), total=total_size)
            for _plan_index, dest in url_errors:
                emit_progress_log(progress, "ERROR", t("无法构建修复文件下载 URL: {dest}", dest=dest))

            def repair_one(task: _RepairDownload) -> Tuple[bool, int, str]:
                target = task.target
                engine, item, final_path = target.engine, target.item, target.final_path
                staged_path = task.staged_path
                size = int(item["size"])
                dest = item["dest"]
                try:
                    if not download_single_file(
                        task.url, staged_path, size, progress, overall_task_id=overall_task, expected_md5=item["md5"]
                    ):
                        return False, target.plan_index, dest
                    if not engine._is_file_verified(staged_path, size, item["md5"]):
                        emit_progress_log(progress, "ERROR", t("修复文件校验失败: {dest}", dest=dest))
                        if staged_path.exists():
                            staged_path.unlink()
                        return False, target.plan_index, dest
                    if not _safe_replace_file(
                        staged_path, final_path, lambda msg: emit_progress_log(progress, "ERROR", msg)
                    ):
                        return False, target.plan_index, dest
                    engine._record_moved_digest(staged_path, final_path, item["md5"])
                    return True, target.plan_index, dest
                except Exception as e:
                    emit_progress_log(progress, "ERROR", t("下载失败 {name}: {e}", name=Path(dest).name, e=e))
                    if staged_path.exists():
                        staged_path.unlink()
                    return False, target.plan_index, dest

            with ThreadPoolExecutor(max_workers=min(2, len(downloadable))) as executor:
                futures = [executor.submit(repair_one, task) for task in downloadable]
                for future in as_completed(futures):
                    success, plan_index, dest = future.result()
                    if success:
                        repair_count += 1
                        emit_progress_log(progress, "INFO", t("修复成功: {dest}", dest=dest))
                    else:
                        fail_count += 1
                        failed_plans.add(plan_index)
                        emit_progress_log(progress, "ERROR", t("修复失败: {dest}", dest=dest))
    else:
        for _plan_index, dest in url_errors:
            logger.error(t("无法构建修复文件下载 URL: {dest}", dest=dest))

    logger.info(t("修复完成: 成功={ok}, 失败={failed}", ok=repair_count, failed=fail_count))
    if fail_count == 0:
        for engine, plan in plans:
            engine._update_local_version(plan["target"] or plan["index"])
        return True
    first_failed = min(failed_plans) if failed_plans else len(plans)
    for plan_index, (engine, plan) in enumerate(plans):
        if plan_index >= first_failed:
            break
        engine._update_local_version(plan["target"] or plan["index"])
    return False
