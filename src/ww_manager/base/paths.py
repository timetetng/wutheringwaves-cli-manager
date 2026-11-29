"""游戏目录内由本工具托管的文件名与路径规则。

集中在这里的原因：这些字符串原先散落在 core / incremental / resource_updates / cli
四个模块里（约 15 处），改一个目录名要 grep 全仓，而且很容易漏掉裸拼
``game_folder /`` 的那几处。

**布局约定**：除游戏原生的 ``launcherDownloadConfig.json`` 外，本工具产生的所有文件
都放在游戏根目录下的 :data:`TOOL_DIR` 一个目录里，不在用户游戏根目录摊开。
旧版本曾把状态、缓存和下载目录直接放在根目录，迁移逻辑见 :meth:`Workspace.migrate`。

路径合法性（绝对路径、``..``、Windows 盘符）的规范化也放在这里；软链接检查依赖具体
根目录，属于 :mod:`ww_manager.base.fs`。
"""

from pathlib import Path, PurePosixPath

from ww_manager.base.errors import IncrementalError

# 工具私有目录：游戏根目录下唯一属于本工具的条目。
TOOL_DIR = ".ww_manager"

# --- 游戏原生配置（工具读写但不拥有，必须留在根目录） ---
LAUNCHER_CONFIG = "launcherDownloadConfig.json"

# --- 状态与摘要缓存 ---
STATE = f"{TOOL_DIR}/state.json"
MD5_CACHE = f"{TOOL_DIR}/md5_cache.json"
# 玩家选择的国际服缓存策略；独立于 state，避免档位状态损坏影响切换。
CHECKOUT_CACHE_MODE = f"{TOOL_DIR}/checkout_cache_mode.json"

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
# 这是**路径布局**而不是游戏规则：base 只负责「归档到哪个目录」，档位的顺序、
# 中文名与语义都在 game/tiers.py（那边用 tuple(TIER_CONTENT_DIRS) 取键集，
# 所以加档位只有这一张表要改）。此前字符串散在 commands/{resource,interactive}
# 与 incremental/engine 的包名校验里，共 5 处各拼一次。
TIER_CONTENT_DIRS = {
    "hd": "Client/Content/HD",
    "sd": "Client/Content/SD",
    "uhd": "Client/Content/UHD",
}


def tier_content_dir(tier: str) -> str:
    """档位的内容目录（POSIX 相对路径，无结尾斜杠）。"""
    return TIER_CONTENT_DIRS[tier]


INDEX_FILE = "indexFile.json"
VERSION_INFO = "version_info.json"

# 服务器差异缓存：官服(cn)与 B 服(bilibili)切换时复用另一服的文件。
# 国际服文件 md5 全异但数据区多数相同，走 diff_cache/delta 的字节区间补丁。
SERVER_DIFF_CACHE_DIR = f"{TOOL_DIR}/diff_cache"
SERVER_DIFF_CACHE_MANIFEST = "manifest.json"
SERVER_DIFF_CACHE_VERSION = 1  # 缓存格式版本，结构变更时递增以触发重建


def md5_cache_for_tier(tier: str) -> str:
    """按档位分开的 MD5 缓存：换档位只让对应缓存失效，不必全量重算。"""
    return f"{TOOL_DIR}/md5_cache_resource_{tier}.json"


def tier_marker(pack: str) -> str:
    """档位安装标记：内容与游戏原生配置里的 ``bundles`` 记录交叉验证。

    旧版写在 ``launcherDownloadConfig/<pack>.json``（游戏根目录下的小目录），
    那个目录由本工具创建，不是游戏文件。
    """
    return f"{TIERS_DIR}/{pack}.json"


def is_diff_resource(dest: str) -> bool:
    """判断资源路径是否是增量补丁文件。"""
    return dest.lower().endswith((".krdiff", ".krpdiff"))


def resource_rel_path(dest: str) -> Path:
    """把清单里的 ``dest`` 转成安全的相对路径。

    官方 ``dest`` 始终是正斜杠分隔的相对路径；``..``、绝对路径和 Windows 盘符都视为
    清单被篡改或格式错误，直接抛错而不是猜一个能用的路径。
    """
    normalized = dest.replace("\\", "/")
    if normalized.startswith("/"):
        # 以前用 lstrip("/") 静默剥掉前导斜杠，与 docstring 承诺的「直接抛错」相反：
        # 调用方以为传进来的是相对路径，实际上被修正成了一个看似合法的路径。
        raise IncrementalError(f"非法资源路径（绝对路径）: {dest}")
    rel_path = PurePosixPath(normalized)
    if not normalized or ".." in rel_path.parts or (rel_path.parts and rel_path.parts[0].endswith(":")):
        raise IncrementalError(f"非法资源路径: {dest}")
    return Path(*rel_path.parts)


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
    ("launcherDownloadConfig/common.json", tier_marker("common")),
    ("launcherDownloadConfig/hd.json", tier_marker("hd")),
    ("launcherDownloadConfig/sd.json", tier_marker("sd")),
    ("launcherDownloadConfig/uhd.json", tier_marker("uhd")),
)

# 迁移后可能变空的旧目录，顺手删掉（只删空目录）。
LEGACY_DIRS = ("launcherDownloadConfig",)
