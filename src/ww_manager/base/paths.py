"""游戏目录内托管文件的路径与命名规则。

除游戏原生的 launcherDownloadConfig.json 外，本工具的文件都在 TOOL_DIR 下；
旧布局的迁移表也在本模块，执行见 ww_manager.base.fs.Workspace.migrate。

清单路径的规范化（拒绝绝对路径、..、Windows 盘符）与落到游戏目录的入口在
这里；工具托管文件的软链接检查属于 ww_manager.base.fs。
"""

from pathlib import Path, PurePosixPath
from typing import Optional

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.base.i18n import t
from ww_manager.base.versions import strict_version_tuple

# 工具私有目录：游戏根目录下唯一属于本工具的条目。
TOOL_DIR = ".ww_manager"

# --- 游戏原生配置（工具读写但不拥有，必须留在根目录） ---
LAUNCHER_CONFIG = "launcherDownloadConfig.json"
PACK_VERSION_DIR = "launcherDownloadConfig"

# --- 状态与摘要缓存 ---
STATE = f"{TOOL_DIR}/state.json"
MD5_CACHE = f"{TOOL_DIR}/md5_cache.json"
# 玩家选择的国际服缓存策略；独立于 state，避免档位状态损坏影响切换。

# --- 子目录 ---
CACHE_DIR = f"{TOOL_DIR}/cache"
INCREMENTAL_DIR = f"{TOOL_DIR}/download"
TIERS_DIR = f"{TOOL_DIR}/tiers"
PACKS_SUBDIR = "packs"

# 待应用的更新计划 / 已应用的历史记录
PACK_PLAN = f"{INCREMENTAL_DIR}/{PACKS_SUBDIR}/plan.json"
PACK_HISTORY = f"{CACHE_DIR}/{PACKS_SUBDIR}/plan.json"

# 增量下载目录内固定文件名
# 档位内容目录：清单里的 dest 与磁盘上的相对路径都以它为前缀。
#
# 这是路径布局而不是游戏规则：base 只负责「归档到哪个目录」，档位的顺序、
# 中文名与语义都在 game/tiers.py（那边用 tuple(TIER_CONTENT_DIRS) 取键集，
# 所以加档位只有这一张表要改）。此前字符串散在 commands/{resource,interactive}
# 与 incremental/engine 的包名校验里，共 5 处各拼一次。
TIER_CONTENT_DIRS = {
    "hd": "Client/Content/HD",
    "sd": "Client/Content/SD",
    "uhd": "Client/Content/UHD",
}

# 3.8.0+ 官方把版本化可选包放在 Client/Saved/Resources/<版本>/，档位专属条目
# 以 _<TIER> 结尾（Option_Pack_*_HD、Resource_HD）；4.0 起档位视频包放在
# Client/Saved/Resources/Video/<tier>/。
SAVED_RESOURCES_DIR = "Client/Saved/Resources"
SAVED_RESOURCES_VIDEO_DIR = f"{SAVED_RESOURCES_DIR}/Video"

# 官方启动器写入的渠道 SDK 配置；只读，用于识别版本与服务器。
SDK_ROOT = "Client/Binaries/Win64/ThirdParty"
SDK_MAINLAND_DIR = f"{SDK_ROOT}/KrPcSdk_Mainland"
SDK_GLOBAL_DIR = f"{SDK_ROOT}/KrPcSdk_Global"
SDK_CONFIG_PATHS = (
    ("cn", f"{SDK_MAINLAND_DIR}/KRSDKRes/KRSDKConfig.json"),
    ("global", f"{SDK_GLOBAL_DIR}/KRSDKRes/KRSDKConfig.json"),
)


def is_saved_video_tier_path(rel: Path, tier: str) -> bool:
    """判断相对路径是否位于 Client/Saved/Resources/Video/<tier>/ 下。"""
    parts = tuple(p.lower() for p in rel.parts)
    return len(parts) > 5 and parts[:3] == ("client", "saved", "resources") and parts[3:5] == ("video", tier.lower())


def saved_versioned_tier_version(rel: Path, tier: str) -> Optional[tuple[int, ...]]:
    """匹配 Client/Saved/Resources/<数字版本>/<..._TIER>/，返回版本元组，不匹配返回 None。"""
    parts = rel.parts
    if (
        len(parts) >= 5
        and tuple(p.lower() for p in parts[:3]) == ("client", "saved", "resources")
        and parts[3].lower() != "video"
        and parts[4].upper().endswith(f"_{tier.upper()}")
    ):
        return strict_version_tuple(parts[3])
    return None


def tier_content_dir(tier: str) -> str:
    """档位的内容目录（POSIX 相对路径，无结尾斜杠）。"""
    return TIER_CONTENT_DIRS[tier]


INDEX_FILE = "indexFile.json"
VERSION_INFO = "version_info.json"

# 服务器差异缓存：官服(cn)与 B 服(bilibili)切换时复用另一服的文件。
# 国际服文件 md5 全异但数据区多数相同，走 diff_cache/delta 的字节区间补丁。
SERVER_DIFF_CACHE_DIR = f"{TOOL_DIR}/diff_cache"
SERVER_DIFF_CACHE_MANIFEST = "manifest.json"
# diff_cache 下不放服务器缓存的目录：补丁与切换暂存。
SERVER_DIFF_CACHE_DELTA = "delta"
SERVER_DIFF_CACHE_STAGING = "staging"
SERVER_DIFF_CACHE_RESERVED = (SERVER_DIFF_CACHE_DELTA, SERVER_DIFF_CACHE_STAGING)
SERVER_DIFF_CACHE_VERSION = 1  # 缓存格式版本，结构变更时递增以触发重建


def md5_cache_for_tier(tier: str) -> str:
    """按档位分开的 MD5 缓存：换档位只让对应缓存失效，不必全量重算。"""
    return f"{TOOL_DIR}/md5_cache_resource_{tier}.json"


def tier_marker(pack: str) -> str:
    """档位安装标记：内容与游戏原生配置里的 bundles 记录交叉验证。"""
    return f"{TIERS_DIR}/{pack}.json"


def tier_marker_candidates(pack: str) -> tuple[str, ...]:
    """档位安装标记的只读候选路径：新布局优先，官方启动器旧标记兜底。"""
    return (tier_marker(pack), f"{PACK_VERSION_DIR}/{pack}.json")


def is_diff_resource(dest: str) -> bool:
    """判断资源路径是否是增量补丁文件。"""
    return dest.lower().endswith((".krdiff", ".krpdiff"))


def resource_rel_path(dest: str) -> Path:
    """把清单里的 dest 转成安全的相对路径。

    官方 dest 始终是正斜杠分隔的相对路径；..、绝对路径和 Windows 盘符都视为
    清单被篡改或格式错误，直接抛错而不是猜一个能用的路径。
    """
    normalized = dest.replace("\\", "/")
    message = t("非法资源路径: {dest}（路径必须是游戏目录内的相对路径，不能包含 ..、盘符或空字节）", dest=dest)
    if normalized.startswith("/"):
        raise IncrementalError(message)
    rel_path = PurePosixPath(normalized)
    if not normalized or ".." in rel_path.parts or (rel_path.parts and rel_path.parts[0].endswith(":")):
        raise IncrementalError(message)
    return Path(*rel_path.parts)


def game_path(root: Path, dest: str) -> Path:
    """把清单里的 dest 落到游戏目录，解析后跑出游戏目录的路径一律拒绝。

    游戏目录内部的软链接照常可用（把整包目录链到其它磁盘是常见做法），
    这里只挡住解析结果落在游戏目录之外的路径。
    """
    base = Path(root).resolve()
    path = base / resource_rel_path(dest)
    resolved = path.resolve()
    if resolved != base and base not in resolved.parents:
        raise ConfigError(t("拒绝操作游戏目录之外的路径: {path} -> {resolved}", path=path, resolved=resolved))
    return path


# 旧版散落在游戏根目录的托管文件 → 新位置。迁移只做一次，见 Workspace.migrate()。
# 只登记本工具自己写过的文件；游戏原生 launcherDownloadConfig.json 不在此列。
LEGACY_PATHS = (
    ("wwm_resource_state.json", STATE),
    ("wwm_md5_cache.json", MD5_CACHE),
    ("wwm_md5_cache_resource_sd.json", md5_cache_for_tier("sd")),
    ("wwm_md5_cache_resource_hd.json", md5_cache_for_tier("hd")),
    ("wwm_md5_cache_resource_uhd.json", md5_cache_for_tier("uhd")),
    ("wwm_server_diff_cache", SERVER_DIFF_CACHE_DIR),
    (".ww_manager_cache", CACHE_DIR),
    (".incremental_download", INCREMENTAL_DIR),
)

# 迁移后可能变空的旧目录，顺手删掉（只删空目录）。
LEGACY_DIRS: tuple[str, ...] = ()
