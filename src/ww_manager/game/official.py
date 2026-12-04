"""官方索引的归一化与清单生成、校验。

3.8 起顶层为 resourcePacks/cdnList，旧版为 default，两者都归一化成同一结构。
清单校验拒绝路径穿越、覆盖管理记录与文件/目录冲突；本模块不写任何文件。
"""

import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.base.i18n import t
from ww_manager.base.paths import resource_rel_path as _resource_rel_path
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


def base_manifest(resources: Any, tier: str, managed_path: Callable[[str], Path]) -> List[dict]:
    """保留当前渠道的公共文件；非 HD 安装不带入全量清单中的 HD。"""
    if not isinstance(resources, list) or not resources:
        raise ConfigError(t("基础资源清单为空或格式错误"))
    result = []
    seen = set()
    for item in resources:
        try:
            dest = item["dest"]
            if not isinstance(dest, str) or dest.startswith(("/", "\\")):
                raise ValueError(t("dest 必须为相对路径"))
            rel = _resource_rel_path(dest)
            parts = tuple(p.lower() for p in rel.parts)
            if parts in (("client",), ("client", "content")):
                raise ValueError(t("不能将资源目录作为文件写入"))
            if parts[0].startswith((".", "wwm_", "launcherdownloadconfig")):
                raise ValueError(t("基础资源不能覆盖管理记录"))
            is_tier_file = len(parts) >= 3 and parts[:2] == ("client", "content") and parts[2] in RESOURCE_TIERS
            if is_tier_file and (tier != "hd" or parts[2] != "hd"):
                continue
            size = int(item["size"])
            md5 = item["md5"]
            key = rel.as_posix().lower()
            if size < 0 or not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
                raise ValueError(t("文件大小或 MD5 非法"))
            if key in seen or any(":" in p or "\x00" in p for p in rel.parts):
                raise ValueError(t("重复或非法路径"))
            path = managed_path(rel.as_posix())
            managed_path(rel.as_posix() + ".temp")
            if path.exists() and not path.is_file():
                raise ValueError(t("目标不是普通文件"))
            seen.add(key)
            result.append({**item, "dest": rel.as_posix(), "size": size, "md5": md5.lower()})
        except (KeyError, TypeError, ValueError, IncrementalError) as e:
            raise ConfigError(t("非法基础资源清单项 {item}: {e}", item=item, e=e)) from e
    if not result:
        raise ConfigError(t("基础资源清单未包含公共文件"))
    if any(parent.as_posix().lower() in seen for i in result for parent in Path(i["dest"]).parents):
        raise ConfigError(t("基础资源清单包含文件/目录路径冲突"))
    return result


def tier_manifest(tier: str, resources: Any, version: Optional[str], managed_path: Callable[[str], Path]) -> List[dict]:
    """先验证整份清单，再允许创建文件、清理旧包或登记安装。"""
    if not isinstance(resources, list) or not resources:
        raise ConfigError(t("档位清单为空或格式错误"))
    result = []
    seen = set()
    for item in resources:
        try:
            dest = item["dest"]
            if not isinstance(dest, str) or dest.startswith(("/", "\\")):
                raise ValueError(t("dest 必须为相对路径"))
            rel = _resource_rel_path(dest)
            prefix = tuple(p.lower() for p in rel.parts[:3])
            if len(rel.parts) > 4 and prefix == ("client", "saved", "resources"):
                # 3.8.0+ 官方把版本化可选包放 Client/Saved/Resources/<版本>/；只允许本档位目标版本目录。
                if not version or rel.parts[3] != version:
                    raise ValueError(t("文件不在本版本 Saved/Resources 目录中"))
                canonical = rel.as_posix()
            elif len(rel.parts) < 4 or prefix != ("client", "content", tier):
                raise ValueError(t("文件不在当前档位目录中"))
            else:
                # Windows 清单可包含反斜杠，磁盘目录统一为 Client/Content/<TIER>。
                canonical = Path("Client", "Content", tier.upper(), *rel.parts[3:]).as_posix()
            if canonical.lower() in seen:
                raise ValueError(t("存在重复文件路径"))
            if any(":" in p or "\x00" in p for p in rel.parts):
                raise ValueError(t("非法路径字符"))
            size = int(item["size"])
            md5 = item["md5"]
            if size < 0 or not isinstance(md5, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", md5):
                raise ValueError(t("文件大小或 MD5 非法"))
            path = managed_path(canonical)
            managed_path(canonical + ".temp")
            if path.exists() and not path.is_file():
                raise ValueError(t("目标不是普通文件"))
            result.append({**item, "dest": canonical, "source": rel.as_posix(), "size": size, "md5": md5.lower()})
            seen.add(canonical.lower())
        except (KeyError, TypeError, ValueError, IncrementalError) as e:
            raise ConfigError(t("非法档位清单项 {item}: {e}", item=item, e=e)) from e
    # 不允许同时将一个路径当作文件和目录。
    paths = {i["dest"].lower() for i in result}
    if any(parent.as_posix().lower() in paths for i in result for parent in Path(i["dest"]).parents):
        raise ConfigError(t("档位清单包含文件/目录路径冲突"))
    return result
