"""分包增量编排：计划、下载、应用、校验。"""

import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Set, Tuple

from ww_manager.base.errors import (
    ConfigError,
    IncrementalError,
    NetworkError,
    WWError,
    as_context,
    official_manifest_hint,
)
from ww_manager.base.i18n import t
from ww_manager.base.paths import (
    CACHE_DIR,
    INCREMENTAL_DIR,
    INDEX_FILE,
    LAUNCHER_CONFIG,
    PACK_HISTORY,
    PACK_PLAN,
    PACKS_SUBDIR,
    TIER_CONTENT_DIRS,
    VERSION_INFO,
    is_saved_video_tier_path,
    saved_versioned_tier_version,
)
from ww_manager.base.paths import game_path as _game_path
from ww_manager.base.verify import check_files
from ww_manager.base.versions import strict_version_tuple
from ww_manager.commands.incremental_reminder import (
    RELEASE_KIND_UNKNOWN,
    classify_release_kind,
    load_schedule_hint,
    schedule_maintenance_text,
    update_apply_policy,
)
from ww_manager.game.hashes import MD5Cache
from ww_manager.game.official import select_incremental_bundle, version_is_downgrade
from ww_manager.incremental import (
    ApplyStats,
    DownloadBatch,
    IncrementalManager,
    _is_diff_resource,
    _resource_rel_path,
    announce_migration_totals,
    apply_workers,
    krpatch_display_paths,
    log_krpatch_paths,
    verify_engines,
)
from ww_manager.ui.progress import GroupActivityTracker, create_apply_progress, create_download_progress
from ww_manager.ui.report import report_apply

logger = logging.getLogger("WW_Manager")
PLAN = PACK_PLAN
HISTORY = PACK_HISTORY


def _digest(data: Dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _check_cached_packs(
    engines: List["PackIncrementalManager"], progress: Optional[Any] = None, cache: Optional[Any] = None
) -> None:
    """一次校验多个分包的已下载缓存，不一致时报告缓存错误。"""
    entries = []
    plans = []
    for engine in engines:
        for item, candidates in engine._cache_check_plan():
            keys = []
            for slot, candidate in enumerate(candidates):
                key = f"{engine.pack_name}/{item['dest']}#{slot}"
                keys.append(key)
                entries.append((key, candidate, item["size"], item["md5"]))
            plans.append((engine, item, keys))

    status = check_files(entries, cache=cache, progress=progress, description=t("校验文件")) if entries else {}
    for engine, item, keys in plans:
        if not any(status.get(key) == "ok" for key in keys):
            raise ConfigError(
                t(
                    "{pack} 下载缓存缺失或损坏: {dest}；请重跑 ww incremental",
                    pack=engine.pack_name,
                    dest=item["dest"],
                )
            )


class UpdaterDeps(Protocol):
    """增量编排用的管理器能力，只列它真正碰的东西。

    显式契约：改 WGameManager 的属性名而没同步这里，mypy 会报错。
    有了它，resource_updates 不必在导入期反向依赖 core（也就没有循环导入）。
    """

    game_folder: Path
    server_type: str
    config: Dict[str, Any]
    md5_cache: MD5Cache

    # 惰性只读 property（见 SyncDeps 的同一说明）。
    @property
    def launcher_info(self) -> Any: ...
    @property
    def cdn_node(self) -> str: ...

    def resource_pack_version(self, pack: str) -> Optional[str]: ...
    def current_resource_tier(self) -> str: ...
    def _managed_path(self, relative: str) -> Path: ...
    def _write_local_json(self, relative: str, data: Dict[str, Any]) -> None: ...
    def _read_local_config(self) -> Dict[str, Any]: ...
    def _read_resource_state(self) -> Dict[str, Any]: ...
    def _record_resource_pack(self, pack: str, version: str, incomplete: bool = False) -> None: ...
    def _http_get_json(self, url: str) -> Optional[Any]: ...
    def get_bundle_config(self, config_url: Optional[str] = None) -> Dict[str, Any]: ...
    def _register_installed_tier(self, tier: str, version: str, bundle: Dict[str, Any]) -> None: ...
    def _unregister_installed_tier(self, tier: str, cfg: Dict[str, Any]) -> None: ...
    def _check_download_space(self, tasks: List[dict], force_space: bool = False) -> None: ...


class PackIncrementalManager(IncrementalManager):
    """给现有引擎绑定独立包的版本、配置和缓存，禁止写主版本。"""

    # 基类的 pack_name 可以是 None（整体更新），这里永远有值。
    pack_name: str

    def __init__(
        self,
        owner: UpdaterDeps,
        name: str,
        entry: Dict,
        plan: Dict,
        *,
        force_space: bool = False,
        validated_indexes: Optional[Set[Tuple[str, str]]] = None,
    ):
        self.owner = owner
        self.pack_name = name
        self.entry = entry
        self.plan = plan
        self._validated_indexes = validated_indexes if validated_indexes is not None else set()
        owner._managed_path(f"{CACHE_DIR}/{PACKS_SUBDIR}/{name}")
        owner._managed_path(f"{INCREMENTAL_DIR}/{PACKS_SUBDIR}/{name}")
        # 原引擎直接写入这两份元数据，先拒绝预置软链接，避免覆盖目录外文件。
        for metadata in (INDEX_FILE, VERSION_INFO):
            owner._managed_path(f"{INCREMENTAL_DIR}/{PACKS_SUBDIR}/{name}/{metadata}")
        owner._managed_path(f"{CACHE_DIR}/{PACKS_SUBDIR}/{name}/{INDEX_FILE}")
        super().__init__(
            owner.game_folder,
            owner.server_type,
            {"default": {"config": entry["config"]}},
            plan["cdn"],
            name,
            force_space=force_space,
            space_check=owner._check_download_space,
            digest_cache=owner.md5_cache,
        )
        self._index_file = entry.get("index")

    def get_current_version(self) -> Optional[str]:
        return self.entry["from_version"]

    def validate_index(self, index: Any) -> None:
        """先整单验证，安装目标必须归属本包；传输用 krpdiff 仅存隔离缓存。"""
        hint: Optional[str] = None

        def fail(message: str) -> ConfigError:
            nonlocal hint
            if hint is None:
                hint = official_manifest_hint()
            return ConfigError(message + hint)

        if not isinstance(index, dict) or not any(k in index for k in ("resource", "groupInfos", "deleteFiles")):
            raise fail(t("{pack} 的补丁索引格式还不支持，游戏文件未改动。", pack=self.pack_name))
        validation_key = self._index_validation_key(index)
        if validation_key in self._validated_indexes:
            return
        outputs = set()

        def out_of_bounds(dest: str) -> ConfigError:
            return fail(
                t(
                    "{pack} 清单越界: {dest}（该路径不在 {pack} 分包允许访问的目录内）。",
                    pack=self.pack_name,
                    dest=dest,
                )
            )

        def path(dest, *, installed=True, versions=()):
            def invalid_path() -> ConfigError:
                return fail(
                    t(
                        "非法补丁路径: {dest}（路径必须是游戏目录内的相对路径，不能包含 ..、盘符或空字节）。",
                        dest=repr(dest),
                    )
                )

            if not isinstance(dest, str) or dest.startswith(("/", "\\")):
                raise invalid_path()
            try:
                rel = _resource_rel_path(dest)
            except IncrementalError:
                raise invalid_path() from None
            if not rel.parts or any(":" in p or "\x00" in p for p in rel.parts):
                raise invalid_path()
            if installed:
                prefix = tuple(p.lower() for p in rel.parts[:3])
                if self.pack_name == "common":
                    if prefix[:2] == ("client", "content") and len(prefix) > 2 and prefix[2] in TIER_CONTENT_DIRS:
                        raise fail(t("common 清单越界到档位目录: {dest}。", dest=dest))
                    if rel.parts[0].startswith((".", "wwm_", "launcherDownloadConfig")):
                        raise fail(t("common 清单试图覆盖管理记录: {dest}。", dest=dest))
                elif prefix == ("client", "saved", "resources"):
                    # 3.7.0+ 官方把版本化可选包放 Client/Saved/Resources/<版本>/；档位包只可访问
                    # 不超过源/目标版本且带 _<TIER> 的条目，以及 4.0 起的
                    # Client/Saved/Resources/Video/<档位>/。
                    allowed_video = is_saved_video_tier_path(rel, self.pack_name)
                    limits = [strict_version_tuple(v) for v in versions if isinstance(v, str) and v]
                    version = saved_versioned_tier_version(rel, self.pack_name)
                    allowed_versioned = version is not None and any(
                        limit is not None and version <= limit for limit in limits
                    )
                    if not allowed_video and not allowed_versioned:
                        raise out_of_bounds(dest)
                elif len(rel.parts) < 4 or prefix != ("client", "content", self.pack_name):
                    raise out_of_bounds(dest)
                self.owner._managed_path(rel.as_posix())
                self.owner._managed_path(rel.as_posix() + ".bak")
            # 下载、迁移、修复三个阶段的临时路径也不得经过软链接。
            for base in (self.download_dir, self.cache_dir):
                for directory in ("", "resources", "krpdiff_temp", "full_download_temp", "repair_download_temp"):
                    candidate = base / directory / rel
                    relative = candidate.relative_to(self.game_folder).as_posix()
                    self.owner._managed_path(relative)
                    self.owner._managed_path(relative + ".temp")
            if installed:
                target = self.game_folder / rel
                if target.exists() and not target.is_file():
                    raise ConfigError(
                        t(
                            "补丁目标不是普通文件: {dest}；请检查游戏目录中该路径是否被同名目录占用，移走后重试",
                            dest=dest,
                        )
                    )
            return rel.as_posix().lower()

        def file(item, installed=True, output=False, versions=()):
            if not isinstance(item, dict):
                raise fail(t("补丁文件记录不是对象。"))
            dest = path(item.get("dest"), installed=installed, versions=versions)
            size, md5 = item.get("size"), item.get("md5")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise fail(t("补丁文件大小非法: {item}。", item=item))
            if not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
                raise fail(t("补丁文件 MD5 非法: {item}。", item=item))
            if output:
                if dest in outputs:
                    raise fail(t("补丁输出路径重复: {dest}。", dest=item["dest"]))
                outputs.add(dest)

        for key in ("resource", "groupInfos", "deleteFiles"):
            if not isinstance(index.get(key, []), list):
                raise fail(t("补丁索引 {key} 必须为数组。", key=key))
        source_versions = (self.entry["from_version"], self.entry["to_version"])
        for item in index.get("resource", []):
            diff = isinstance(item, dict) and isinstance(item.get("dest"), str) and _is_diff_resource(item["dest"])
            file(item, installed=not diff, output=not diff, versions=(self.entry["to_version"],))
        transfers = {item["dest"] for item in index.get("resource", []) if _is_diff_resource(item["dest"])}
        for group in index.get("groupInfos", []):
            if not isinstance(group, dict):
                raise fail(t("补丁组必须为对象。"))
            path(group.get("dest"), installed=False)
            for key in ("srcFiles", "dstFiles"):
                if not isinstance(group.get(key), list) or not group[key]:
                    raise fail(t("补丁组 {key} 为空或格式尚不支持。", key=key))
                versions = source_versions if key == "srcFiles" else (self.entry["to_version"],)
                for item in group[key]:
                    # 完整资源可覆盖同一 dst 的差分输出，原引擎已定义此优先级。
                    file(item, versions=versions)
            if group["dest"] not in transfers:
                raise fail(t("差分组缺少带大小和 MD5 的传输记录: {dest}。", dest=group["dest"]))
        group_outputs = {}
        for group in index.get("groupInfos", []):
            for item in group["dstFiles"]:
                dest = path(item["dest"], versions=(self.entry["to_version"],))
                if dest in group_outputs:
                    raise fail(t("差分组输出路径重复: {dest}。", dest=item["dest"]))
                group_outputs[dest] = item
        for dest in index.get("deleteFiles", []):
            rel = path(dest, versions=source_versions)
            if rel in outputs or rel in group_outputs:
                raise fail(t("补丁同时写入并删除同一路径: {dest}。", dest=dest))
        self._validated_indexes.add(validation_key)

    def _index_validation_key(self, index: Dict) -> Tuple[str, str]:
        sha = self.entry.get("index_sha256")
        if isinstance(sha, str) and index is self.entry.get("index"):
            return (self.pack_name, sha)
        return (self.pack_name, _digest(index))

    def get_group_infos(self):
        self.validate_index(self.index_file)
        return super().get_group_infos()

    def _cache_check_plan(self) -> List[tuple]:
        """每个缓存文件及其可接受的候选路径（传输缓存或已就绪的正式文件）。"""
        plan = []
        for item in self.entry["index"].get("resource", []):
            dest = item["dest"]
            if _is_diff_resource(dest):
                candidates = [self.download_dir / _resource_rel_path(dest)]
            else:
                candidates = [
                    _game_path(self.game_folder, dest),
                    self._get_staged_complete_path(self.download_dir, dest),
                ]
            plan.append((item, candidates))
        return plan

    def _update_local_version(self, version_or_data):
        version = self.entry["to_version"]
        if self.pack_name != "common":
            self.owner._register_installed_tier(self.pack_name, version, self.plan["bundle"])
        self.owner._record_resource_pack(self.pack_name, version)

    def _apply_delete_files(
        self, delete_files: List[str], *, quiet: bool = False, stats: Optional[ApplyStats] = None
    ) -> int:
        # 只数普通文件：父类会跳过目录与非法路径，用 exists() 计数会把目录算成
        # 「该删却没删」，整次 apply 因此被判定失败。
        existing = sum(_game_path(self.game_folder, dest).is_file() for dest in delete_files)
        removed = super()._apply_delete_files(delete_files, quiet=quiet, stats=stats)
        if removed != existing:
            raise IncrementalError(t("{pack} 废弃资源未能全部删除，未登记新版本", pack=self.pack_name))
        return removed


class ResourceUpdater:
    """固定 common + 所选档位的目标和索引；下载不动游戏，应用支持分包断点。"""

    def __init__(self, owner: UpdaterDeps):
        self.owner = owner
        self._validated_indexes: Set[Tuple[str, str]] = set()

    def _engine(self, name: str, entry: Dict, plan: Dict, *, force_space: bool = False) -> PackIncrementalManager:
        return PackIncrementalManager(
            self.owner,
            name,
            entry,
            plan,
            force_space=force_space,
            validated_indexes=self._validated_indexes,
        )

    def has_pending_plan(self) -> bool:
        return self.owner._managed_path(PLAN).is_file()

    def _read_plan(self, relative=PLAN) -> Dict:
        path = self.owner._managed_path(relative)
        try:
            plan = json.loads(path.read_text(encoding="utf-8"))
            tier = self.owner.current_resource_tier()
            if not isinstance(plan, dict) or plan.get("schema") != 1:
                raise ValueError(t("不支持的更新计划格式"))
            if plan.get("server") != self.owner.server_type or plan.get("tier") != tier:
                raise ValueError(t("渠道或当前档位已经改变，请恢复下载时的渠道/档位，或重新下载更新计划"))
            if not isinstance(plan.get("packs"), dict) or set(plan["packs"]) != {"common", tier}:
                raise ValueError(t("分包列表不匹配"))
            if not isinstance(plan.get("bundle"), dict) or not isinstance(plan.get("cdn"), str):
                raise ValueError(t("缺少资源配置"))
            for name, entry in plan["packs"].items():
                if not isinstance(entry, dict) or not isinstance(entry.get("config"), dict):
                    raise ValueError(t("{name} 配置损坏", name=name))
                if not all(isinstance(entry.get(k), str) and entry[k] for k in ("from_version", "to_version")):
                    raise ValueError(t("{name} 版本损坏", name=name))
                index_changed = not isinstance(entry.get("index"), dict) or _digest(entry["index"]) != entry.get(
                    "index_sha256"
                )
                if entry["from_version"] != entry["to_version"] and index_changed:
                    raise ValueError(t("{name} 索引与下载计划不一致", name=name))
            return plan
        except (OSError, ValueError, TypeError, KeyError) as e:
            raise ConfigError(t("无法读取分包更新计划: {err}", err=e)) from e

    def _create_plan(self, config_url: Optional[str]) -> Dict:
        bundle = self.owner.get_bundle_config(config_url)
        if not isinstance(bundle, dict) or not isinstance(bundle.get("resourcePacks"), dict):
            raise ConfigError(t("当前渠道没有分包更新配置"))
        tier = self.owner.current_resource_tier()
        versions = {name: self.owner.resource_pack_version(name) for name in ("common", tier)}
        selected = select_incremental_bundle(bundle, versions, tier)
        if selected is not None:
            bundle, is_predownload, _names = selected
        else:
            is_predownload = False
        bundles = bundle.get("bundles", {})
        if not isinstance(bundles, dict) or not isinstance(bundles.get(tier.upper(), {}), dict):
            raise ConfigError(t("分包安装记录配置错误"))
        nodes = [n for n in bundle.get("cdnList", []) if n.get("K1") == 1 and n.get("K2") == 1]
        if not nodes:
            raise ConfigError(t("分包配置中没有可用 CDN"))
        try:
            cdn = max(nodes, key=lambda n: int(n["P"]))["url"]
        except (KeyError, TypeError, ValueError) as e:
            # 节点缺字段时报 ConfigError。
            raise ConfigError(t("分包配置中的 CDN 节点缺少可用字段: {err}", err=e)) from e
        plan = {
            "schema": 1,
            "server": self.owner.server_type,
            "tier": tier,
            "cdn": cdn,
            "bundle": bundle,
            "packs": {},
            "ready": False,
            "predownload": is_predownload,
        }
        # 版本号只取自官方 resourcePacks 的条目。
        for name in ("common", tier):
            config = bundle["resourcePacks"].get(name)
            current = self.owner.resource_pack_version(name)
            if not current:
                raise ConfigError(
                    t(
                        "无法确定 {name} 的源版本；请先用 ww resource {tier} 安装/修复所选档位",
                        name=name,
                        tier=tier,
                    )
                )
            if not isinstance(config, dict) or not isinstance(config.get("version"), str) or not config["version"]:
                raise ConfigError(t("当前渠道的 {name} 更新配置尚未开放", name=name))
            target = config["version"]
            if version_is_downgrade(current, target):
                raise ConfigError(
                    t(
                        "{name} 线上目标 {target} 低于本地 {current}，拒绝降级",
                        name=name,
                        target=target,
                        current=current,
                    )
                )
            entry = {"from_version": current, "to_version": target, "config": config}
            plan["packs"][name] = entry
            if current == target:
                if name in self.owner._read_resource_state().get("incomplete", []):
                    raise ConfigError(t("{name} 上次更新未完成，不能按同版本直接跳过，请先修复", name=name))
                continue
            patches = config.get("patchConfig", [])
            if not isinstance(patches, list) or not any(
                isinstance(p, dict) and p.get("version") == current and p.get("indexFile") for p in patches
            ):
                raise ConfigError(
                    t(
                        "{name} 暂无 {current} → {target} 的匹配补丁（未开放或源版本不支持）；"
                        "请等待预下载渠道，或明确选择全量修复；不会自动下载 HD",
                        name=name,
                        current=current,
                        target=target,
                    )
                )
            engine = self._engine(name, entry, plan)
            url = engine.get_index_url()
            index = self.owner._http_get_json(url) if url else None
            if not isinstance(index, dict):
                raise NetworkError(t("拿不到 {name} 的补丁索引，没有开始下载", name=name))
            engine.validate_index(index)
            entry["index"] = index
            entry["index_sha256"] = _digest(index)
        if all(entry["from_version"] == entry["to_version"] for entry in plan["packs"].values()):
            raise ConfigError(t("没有可用的分包更新：预下载没开放，或者已经是最新版本"))
        common_entry = plan["packs"].get("common")
        if isinstance(common_entry, dict):
            plan["release_kind"] = classify_release_kind(
                common_entry.get("from_version"), common_entry.get("to_version")
            )
        else:
            plan["release_kind"] = RELEASE_KIND_UNKNOWN
        hint = load_schedule_hint(self.owner.game_folder, self.owner.server_type)
        plan["apply_policy"] = update_apply_policy(
            is_predownload,
            hint.maintenance_end if hint is not None else None,
            time.time(),
        )
        return plan

    def _save_md5_cache(self) -> None:
        self.owner.md5_cache.save()

    def download(self, config_url: Optional[str] = None, *, force_space: bool = False) -> bool:
        try:
            # 已有计划按原目标续传，避免预下载维护前后线上配置改变导致缓存串用。
            plan = self._create_plan(config_url) if not self.has_pending_plan() else self._read_plan()
            self._validate_sources(plan)
            engines = []
            pending = []
            for name in ("common", plan["tier"]):
                entry = plan["packs"][name]
                if self.owner.resource_pack_version(name) == entry["to_version"]:
                    continue
                engine = self._engine(name, entry, plan, force_space=force_space)
                pending.extend(engine.pending_download_tasks())
                engines.append(engine)
            self.owner._check_download_space(pending, force_space)
            self.owner._write_local_json(PLAN, plan)
            # common 与画质包一次性检查完，合成一条进度条下载，不再分两轮。
            if engines and pending:
                packs = ", ".join(
                    f"{engine.pack_name} {engine.entry['from_version']} → {engine.entry['to_version']}"
                    for engine in engines
                )
                logger.info(t("下载 {packs}", packs=packs))
            batch_plans = []
            for engine in engines:
                batch_plan = engine.plan_download()
                if batch_plan is None:
                    raise NetworkError(
                        t(
                            "{name} 增量包检查失败，游戏未更新；重跑 ww incremental 可续传",
                            name=engine.pack_name,
                        )
                    )
                batch_plans.append(batch_plan)
            if not DownloadBatch(engines, batch_plans).run():
                raise NetworkError(t("增量包下载失败，游戏未更新；重跑 ww incremental 可续传"))
            plan["ready"] = True
            self.owner._write_local_json(PLAN, plan)
            if plan.get("predownload"):
                hint = load_schedule_hint(self.owner.game_folder, self.owner.server_type)
                if hint is not None:
                    logger.info(
                        t(
                            "预下载完成；维护时间 {time}，维护结束前请勿 apply",
                            time=schedule_maintenance_text(hint),
                        )
                    )
                else:
                    logger.info(t("预下载完成；版本正式开放（维护结束）前请勿 apply"))
            return True
        except (OSError, WWError) as e:
            raise as_context(e, t("分包增量下载失败: {err}", err=e)) from e
        finally:
            self._save_md5_cache()

    def _validate_sources(self, plan: Dict) -> None:
        for name, entry in plan["packs"].items():
            current = self.owner.resource_pack_version(name)
            if current not in (entry["from_version"], entry["to_version"]):
                raise ConfigError(t("{name} 源版本已改变，拒绝应用旧计划: {current}", name=name, current=current))
            if entry["from_version"] != entry["to_version"]:
                self._engine(name, entry, plan).validate_index(entry["index"])

    def apply(self, *, force_space: bool = False) -> bool:
        try:
            plan = self._read_plan()
            if not plan.get("ready"):
                raise ConfigError(t("分包资源尚未全部下载成功，请先重跑 ww incremental"))
            self._validate_sources(plan)
            # 全部缓存预检通过，才能修改第一个包，避免 common 更新后才发现 UHD 缓存不符。
            check_engines = []
            for name, entry in plan["packs"].items():
                if self.owner.resource_pack_version(name) == entry["to_version"]:
                    continue
                engine = self._engine(name, entry, plan, force_space=force_space)
                directory = engine.download_dir
                try:
                    info = json.loads((directory / "version_info.json").read_text(encoding="utf-8"))
                    index = json.loads((directory / "indexFile.json").read_text(encoding="utf-8"))
                except (OSError, ValueError) as e:
                    # 带上包名与文件名：否则只会得到一句「分包增量应用失败: ...」
                    raise ConfigError(
                        t("{name} 缓存元数据无法读取（{directory}）: {err}", name=name, directory=directory, err=e)
                    ) from e
                if (
                    info
                    != {
                        "server": plan["server"],
                        "from_version": entry["from_version"],
                        "to_version": entry["to_version"],
                    }
                    or _digest(index) != entry["index_sha256"]
                ):
                    raise ConfigError(t("{name} 缓存版本或索引与更新计划不匹配，未开始应用", name=name))
                check_engines.append(engine)
            if check_engines:
                with create_download_progress() as check_progress:
                    _check_cached_packs(check_engines, check_progress, cache=self.owner.md5_cache)
            engines = []
            stats = ApplyStats()
            for name in ("common", plan["tier"]):
                entry = plan["packs"][name]
                if self.owner.resource_pack_version(name) == entry["to_version"]:
                    continue
                self.owner._record_resource_pack(name, entry["from_version"], incomplete=True)
                if name != "common":
                    self.owner._unregister_installed_tier(name, self.owner._read_local_config())
                engines.append((name, self._engine(name, entry, plan, force_space=force_space)))
            if engines:
                packs = ", ".join(
                    f"{name} {plan['packs'][name]['from_version']} → {plan['packs'][name]['to_version']}"
                    for name, _engine in engines
                )
                logger.info(t("应用 {packs}", packs=packs))
            # 先把所有分包的缓存检查做完，再一次性应用：common 与画质包共用一条总进度条，
            # 大组跨包统一优先，不用等 common 全部跑完才启动画质包的最大文件。
            failed_pack = None
            if engines:
                prepared = []
                for name, engine in engines:
                    groups = engine.prepare_apply(label=name, announce=False, select_applier=False)
                    if groups is None:
                        failed_pack = name
                        break
                    prepared.append((name, engine, groups))

                if not failed_pack:
                    pending_jobs: List[Tuple[PackIncrementalManager, Dict]] = []
                    for name, engine, groups in prepared:
                        stats.remember_pack(name)
                        pending = engine.staged_groups_pending(groups)
                        premerged = len(groups) - len(pending)
                        if premerged:
                            stats.record_premerged(name, premerged)
                        pending_jobs.extend((engine, group) for group in pending)
                    # 三个包都按输出总量降序，再合并成一个全局顺序。
                    pending_jobs.sort(key=lambda job: job[0]._get_group_size(job[1]), reverse=True)
                    pending_engines: List[PackIncrementalManager] = []
                    for engine, _group in pending_jobs:
                        if engine not in pending_engines:
                            pending_engines.append(engine)
                    for engine in pending_engines:
                        engine.configure_applier(announce=False)
                    log_krpatch_paths(krpatch_display_paths(pending_engines))
                    results: Dict[str, Dict[str, str]] = {}
                    progress = create_apply_progress()
                    with progress:
                        if pending_jobs:
                            logger.info(
                                t(
                                    "开始应用 {jobs} 个增量包（{packs} 个分包），并发 {workers} 个；"
                                    "部分大文件可能耗时数分钟，请勿中断进程。",
                                    jobs=len(pending_jobs),
                                    packs=len(pending_engines),
                                    workers=max(1, min(apply_workers(), len(pending_jobs))),
                                )
                            )
                            tracker = GroupActivityTracker(progress)
                            overall = progress.add_task(
                                t("[bold cyan]应用增量包"), total=len(pending_jobs), kind="overall"
                            )
                            results = prepared[0][1].run_apply_jobs(pending_jobs, progress, tracker, overall)
                            tracker.close()
                            progress.remove_task(overall)

                        for name, engine, _groups in prepared:
                            stats.add(name, results.get(engine.result_key, {}))
                        done, failed = [], []
                        for name, engine, _groups in prepared:
                            own = results.get(engine.result_key, {})
                            if any(r in ("failed", "partial_failed") for r in own.values()):
                                failed.append(name)
                            else:
                                done.append((name, engine))
                        patch_targets = 0
                        complete_targets = 0
                        for _name, engine in done:
                            patch_count, complete_count = engine.staged_migration_counts()
                            patch_targets += patch_count
                            complete_targets += complete_count
                        announce_migration_totals(patch_targets, complete_targets)
                        # 迁移按分包做：各自的下载目录与索引不同。单个分包全部成功就可以提交
                        # 版本，和逐包应用时一致；另一个包失败不应该让已完成的包退回重跑。
                        for name, engine in done:
                            if not engine.migrate_outputs(progress, stats, label=None, announce=False):
                                stats.record_migration_failure(name)
                                logger.warning(t("{name} 迁移失败，请运行 'ww sync' 修复。", name=name))
                                failed.append(name)
                        if failed:
                            failed_pack = failed[0]
            if failed_pack:
                report_apply(stats)
                raise WWError(
                    t(
                        "{pack} 应用未完成；主版本未升级，请勿启动游戏，重跑 ww incremental --apply 续作",
                        pack=failed_pack,
                    )
                )
            cfg = self.owner._read_local_config()
            cfg.update(
                {
                    "version": plan["packs"]["common"]["to_version"],
                    "appId": self.owner.config["appId"],
                    "group": "default",
                }
            )
            self.owner._write_local_json(LAUNCHER_CONFIG, cfg)
            self.owner._write_local_json(HISTORY, plan)
            # 计划文件可能已被外部删掉（用户手动清理、上一次跑完没写历史）；
            # 此时更新其实已经成功，不该因为最后一步而报失败。
            self.owner._managed_path(PLAN).unlink(missing_ok=True)
            report_apply(stats)
            return True
        except (OSError, ValueError, WWError) as e:
            raise as_context(e, t("分包增量应用失败: {err}；请勿启动游戏，可重跑命令继续", err=e)) from e
        finally:
            self._save_md5_cache()

    def verify(self, *, force_space: bool = False) -> bool:
        try:
            if self.has_pending_plan():
                raise ConfigError(t("分包更新尚未应用完成；请先运行 ww incremental --apply，再校验新版本"))
            plan = self._read_plan(HISTORY)
            self._validate_sources(plan)
            if any(
                self.owner.resource_pack_version(name) != entry["to_version"] for name, entry in plan["packs"].items()
            ):
                raise ConfigError(t("当前版本与上次更新记录不符，拒绝使用旧记录修复或回退版本"))
            engines = []
            for name, entry in plan["packs"].items():
                if entry["from_version"] == entry["to_version"]:
                    logger.info(t("{name}: 无可更新文件", name=name))
                    continue
                engine = self._engine(name, entry, plan, force_space=force_space)
                engine.validate_index(entry["index"])
                if not entry["index"].get("groupInfos") and not entry["index"].get("resource"):
                    logger.info(t("{name}: 无可校验新文件", name=name))
                    continue
                engines.append(engine)
            return verify_engines(engines) if engines else True
        finally:
            self._save_md5_cache()
