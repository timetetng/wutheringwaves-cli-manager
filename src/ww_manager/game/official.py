"""官方索引的归一化与清单生成、校验。

3.8 起顶层为 resourcePacks/cdnList，旧版为 default，两者都归一化成同一结构。
清单校验拒绝路径穿越、覆盖管理记录与文件/目录冲突；本模块不写任何文件。
"""

import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ww_manager.base.errors import ConfigError, IncrementalError, official_manifest_hint
from ww_manager.base.i18n import t
from ww_manager.base.paths import (
    SAVED_RESOURCES_VIDEO_DIR,
    is_saved_video_tier_path,
    saved_versioned_tier_version,
)
from ww_manager.base.paths import resource_rel_path as _resource_rel_path
from ww_manager.base.versions import strict_version_tuple
from ww_manager.game.tiers import RESOURCE_TIERS


def normalize_channel_index(data: Dict[str, Any]) -> Dict[str, Any]:
    """3.8 起启动器 index 改版：顶层 resourcePacks/cdnList，不再有 default。

    合成 default 段，让基础版本、基础文件清单和 CDN 选择的旧路径继续可用。
    """
    if not isinstance(data, dict) or "default" in data:
        return data
    packs = data.get("resourcePacks")
    common = packs.get("common") if isinstance(packs, dict) else None
    if not isinstance(common, dict):
        return data
    cdn_list = data.get("cdnList") if isinstance(data.get("cdnList"), list) else []
    data["default"] = {
        "version": common.get("version"),
        "cdnList": cdn_list,
        "baseUrl": (common.get("baseUrl") or "").rstrip("/"),
        "resourcesBasePath": (common.get("baseUrl") or "").rstrip("/"),
        "resources": common.get("indexFile"),
        "config": {
            "version": common.get("version"),
            "indexFile": common.get("indexFile"),
            "baseUrl": (common.get("baseUrl") or "").rstrip("/"),
            "patchConfig": common.get("patchConfig", []),
        },
    }
    return data


def version_is_downgrade(current: str, target: str) -> bool:
    """两个版本号都是数字点时判断是否降级；其它版本号一律不按降级处理。"""
    current_parts = strict_version_tuple(current)
    target_parts = strict_version_tuple(target)
    if current_parts is None or target_parts is None:
        return False
    return target_parts < current_parts


def pack_version_update_available(current: Optional[str], config: Any) -> bool:
    """按单个分包配置判断当前版本是否有可下载更新。"""
    if not current or not isinstance(config, dict):
        return False
    target = config.get("version")
    if not isinstance(target, str) or not target or current == target:
        return False
    if version_is_downgrade(current, target):
        return False
    patches = config.get("patchConfig", [])
    return isinstance(patches, list) and any(
        isinstance(patch, dict) and patch.get("version") == current and patch.get("indexFile") for patch in patches
    )


def select_incremental_bundle(
    bundle: Any, current_versions: Mapping[str, Optional[str]], tier: str
) -> Optional[tuple[Dict[str, Any], bool, Tuple[str, ...]]]:
    """选择正式或预下载配置；返回 (bundle, 是否预下载, 需要比较的包名)。

    正式版仍有增量可下时先走正式版；仅正式无更新时才消费预下载配置。
    不存在的配置返回 None；结构不支持的预下载配置抛 ConfigError。
    """
    if not isinstance(bundle, dict) or not isinstance(bundle.get("resourcePacks"), dict):
        return None
    names = ("common", tier)
    is_predownload = False
    pre = bundle.get("predownload")
    if pre is not None:
        formal = bundle["resourcePacks"]
        formal_done = all(
            isinstance(formal.get(name), dict) and current_versions.get(name) == formal[name].get("version")
            for name in names
        )
        if formal_done:
            if not (
                isinstance(pre, dict)
                and isinstance(pre.get("resourcePacks"), dict)
                and isinstance(pre.get("bundles"), dict)
                and isinstance(pre["bundles"].get(tier.upper()), dict)
                and all(
                    isinstance(pre["resourcePacks"].get(name), dict)
                    and isinstance(pre["resourcePacks"][name].get("version"), str)
                    and pre["resourcePacks"][name]["version"]
                    and isinstance(pre["resourcePacks"][name].get("patchConfig"), list)
                    for name in names
                )
            ):
                raise ConfigError(
                    t(
                        "此预下载配置的格式可能未适配，请到 GitHub 提交 issue: https://github.com/timetetng/wutheringwaves-cli-manager/issues"
                    )
                )
            # 预下载结构与顶层 resourcePacks 同构：复用外层 cdnList，目标换成预下载通道。
            bundle = {"cdnList": bundle.get("cdnList", []), **pre}
            is_predownload = True
    selected = bundle.get("resourcePacks", {}) if isinstance(bundle, dict) else {}
    if not any(pack_version_update_available(current_versions.get(name), selected.get(name)) for name in names):
        return None
    return bundle, is_predownload, names


def _collect_manifest_items(
    resources: list,
    hint: str,
    prefix: str,
    process: Callable[[Any], Optional[dict]],
) -> List[dict]:
    """逐条处理清单项，统一抛出带前缀、原因与解决办法的错误。"""
    result = []
    for item in resources:
        try:
            entry = process(item)
        except KeyError as e:
            key = e.args[0] if e.args else str(e)
            message = t("缺少字段 {key}", key=key) + hint
            raise ConfigError(prefix.format(item=item, e=message)) from e
        except (TypeError, ValueError, IncrementalError) as e:
            raise ConfigError(prefix.format(item=item, e=str(e) + hint)) from e
        if entry is not None:
            result.append(entry)
    return result


def base_manifest(resources: Any, tier: str, managed_path: Callable[[str], Path]) -> List[dict]:
    """保留当前渠道的公共文件；非 HD 安装不带入全量清单中的 HD。"""
    hint = official_manifest_hint()
    if not isinstance(resources, list) or not resources:
        raise ConfigError(t("基础资源清单为空或格式错误。{hint}", hint=hint))
    seen = set()

    def process(item: Any) -> Optional[dict]:
        dest = item["dest"]
        if not isinstance(dest, str) or dest.startswith(("/", "\\")):
            raise ValueError(t("dest 必须为相对路径。"))
        rel = _resource_rel_path(dest)
        parts = tuple(p.lower() for p in rel.parts)
        if parts in (("client",), ("client", "content")):
            raise ValueError(t("不能将资源目录作为文件写入。"))
        if parts[0].startswith((".", "wwm_", "launcherdownloadconfig")):
            raise ValueError(t("基础资源不能覆盖管理记录。"))
        is_tier_file = len(parts) >= 3 and parts[:2] == ("client", "content") and parts[2] in RESOURCE_TIERS
        if is_tier_file and (tier != "hd" or parts[2] != "hd"):
            return None
        size = int(item["size"])
        md5 = item["md5"]
        key = rel.as_posix().lower()
        if size < 0 or not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
            raise ValueError(t("文件大小或 MD5 非法。"))
        if key in seen or any(":" in p or "\x00" in p for p in rel.parts):
            raise ValueError(t("重复或非法路径。"))
        path = managed_path(rel.as_posix())
        managed_path(rel.as_posix() + ".temp")
        if path.exists() and not path.is_file():
            raise ConfigError(
                t(
                    "目标不是普通文件: {dest}；请检查游戏目录中该路径是否被同名目录占用，移走后重试",
                    dest=rel.as_posix(),
                )
            )
        seen.add(key)
        return {**item, "dest": rel.as_posix(), "size": size, "md5": md5.lower()}

    result = _collect_manifest_items(
        resources,
        hint,
        t("非法基础资源清单项 {item}: {e}"),
        process,
    )
    if not result:
        raise ConfigError(t("基础资源清单未包含公共文件。{hint}", hint=hint))
    if any(parent.as_posix().lower() in seen for i in result for parent in Path(i["dest"]).parents):
        raise ConfigError(t("基础资源清单包含文件/目录路径冲突。{hint}", hint=hint))
    return result


def tier_manifest(tier: str, resources: Any, version: Optional[str], managed_path: Callable[[str], Path]) -> List[dict]:
    """先验证整份清单，再允许创建文件、清理旧包或登记安装。"""
    hint = official_manifest_hint()
    if not isinstance(resources, list) or not resources:
        raise ConfigError(t("档位清单为空或格式错误。{hint}", hint=hint))
    seen = set()

    def process(item: Any) -> dict:
        dest = item["dest"]
        if not isinstance(dest, str) or dest.startswith(("/", "\\")):
            raise ValueError(t("dest 必须为相对路径。"))
        rel = _resource_rel_path(dest)
        prefix = tuple(p.lower() for p in rel.parts[:3])
        if is_saved_video_tier_path(rel, tier):
            canonical = Path(*SAVED_RESOURCES_VIDEO_DIR.split("/"), tier, *rel.parts[5:]).as_posix()
        elif len(rel.parts) > 4 and prefix == ("client", "saved", "resources"):
            # 3.8.0+ 官方把版本化可选包放 Client/Saved/Resources/<版本>/；热修可沿用旧版本目录，
            # 只允许本档位且目录版本不高于目标包版本的条目。
            dir_version = saved_versioned_tier_version(rel, tier)
            target_version = strict_version_tuple(version) if version else None
            if not version or dir_version is None or (target_version is not None and dir_version > target_version):
                raise ValueError(t("文件不在合法的 Saved/Resources 版本目录中（或不属于当前档位）。"))
            canonical = rel.as_posix()
        elif len(rel.parts) < 4 or prefix != ("client", "content", tier):
            raise ValueError(t("文件不在当前档位目录中。"))
        else:
            # Windows 清单可包含反斜杠，磁盘目录统一为 Client/Content/<TIER>。
            canonical = Path("Client", "Content", tier.upper(), *rel.parts[3:]).as_posix()
        if canonical.lower() in seen:
            raise ValueError(t("存在重复文件路径。"))
        if any(":" in p or "\x00" in p for p in rel.parts):
            raise ValueError(t("非法路径字符（路径中不能包含冒号或空字节）。"))
        size = int(item["size"])
        md5 = item["md5"]
        if size < 0 or not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
            raise ValueError(t("文件大小或 MD5 非法。"))
        path = managed_path(canonical)
        managed_path(canonical + ".temp")
        if path.exists() and not path.is_file():
            raise ConfigError(
                t(
                    "目标不是普通文件: {dest}；请检查游戏目录中该路径是否被同名目录占用，移走后重试",
                    dest=canonical,
                )
            )
        seen.add(canonical.lower())
        return {**item, "dest": canonical, "source": rel.as_posix(), "size": size, "md5": md5.lower()}

    result = _collect_manifest_items(
        resources,
        hint,
        t("非法档位清单项 {item}: {e}"),
        process,
    )
    # 不允许同时将一个路径当作文件和目录。
    paths = {i["dest"].lower() for i in result}
    if any(parent.as_posix().lower() in paths for i in result for parent in Path(i["dest"]).parents):
        raise ConfigError(t("档位清单包含文件/目录路径冲突。{hint}", hint=hint))
    return result
