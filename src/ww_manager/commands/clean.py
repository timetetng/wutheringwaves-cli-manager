"""磁盘资源清理：按组统计占用并按用户选择删除。

占用分两个口径：独占是只被这组路径引用的数据块，删掉即刻释放；共用是同时被
别处引用的块（reflink 复制、硬链接），单独删除不腾空间。两个数都来自
btrfs filesystem du，其他文件系统退化成分配块、共用恒为 0。

删除范围只有工具托管目录与档位内容目录。所有路径在动磁盘之前先校验一次，
越界、软链接逃逸或未登记的路径直接报错，不会删到游戏本体。
"""

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from ww_manager.base.disk_usage import human_size, subtree_sizes, subtree_usage
from ww_manager.base.errors import ConfigError, as_context
from ww_manager.base.fs import Workspace
from ww_manager.base.i18n import t
from ww_manager.base.paths import (
    CACHE_DIR,
    INCREMENTAL_DIR,
    PACKS_SUBDIR,
    SERVER_DIFF_CACHE_DELTA,
    SERVER_DIFF_CACHE_DIR,
    SERVER_DIFF_CACHE_MANIFEST,
    SERVER_DIFF_CACHE_STAGING,
    STATE,
    TIER_CONTENT_DIRS,
    TOOL_DIR,
    md5_cache_for_tier,
    tier_marker,
)
from ww_manager.commands import resource as resource_cmd
from ww_manager.commands.checkout.cache import cache_major_change, cache_major_minor
from ww_manager.config import SERVER_NAMES
from ww_manager.game.launcher import launcher_version
from ww_manager.game.tiers import TIER_MENU_ORDER, tier_name

# 清理类别：菜单一级项，也是 category_targets 的分支键。
CATEGORY_SERVERS = "servers"
CATEGORY_DOWNLOADS = "downloads"
CATEGORY_TIERS = "tiers"
CATEGORY_DIGEST = "digest"
CATEGORY_TEMPS = "temps"

CATEGORY_ORDER = (CATEGORY_SERVERS, CATEGORY_DOWNLOADS, CATEGORY_TIERS, CATEGORY_DIGEST, CATEGORY_TEMPS)

# 类别标题与一句说明，菜单文案唯一来源。
CATEGORY_LABELS: Dict[str, Tuple[str, str]] = {
    CATEGORY_SERVERS: ("服务器差异缓存", "各服在本地的完整文件，以及涉及它的切换补丁"),
    CATEGORY_DOWNLOADS: ("预下载和补丁缓存", "待应用的预下载与分包传输缓存、已应用的更新历史与共享补丁器缓存"),
    CATEGORY_TIERS: ("画质资源", "已安装画质资源的内容目录、md5 校验记录与安装登记"),
    CATEGORY_DIGEST: ("校验md5缓存", "文件 md5 记录，删除后下次校验重新计算"),
    CATEGORY_TEMPS: ("临时文件", "中断遗留的暂存文件"),
}


def category_label(category: str) -> str:
    """类别的展示名，取 CATEGORY_LABELS 的第一项。"""
    return t(CATEGORY_LABELS[category][0])


def category_description(category: str) -> str:
    """类别的一句说明，取 CATEGORY_LABELS 的第二项。"""
    return t(CATEGORY_LABELS[category][1])


# 删除后要跟着收尾的动作。
CLEANUP_NONE = "none"
CLEANUP_DELTA = "delta"  # 同步删掉补丁 manifest 里对应条目
CLEANUP_DIGEST = "digest"  # 同步让 state 里的校验指纹失效
CLEANUP_TIER = "tier"  # 档位由 remove_resource_tier 删除，这里只负责统计
CLEANUP_UNINSTALL = "uninstall"  # 只有一个服时，删它等于卸载游戏本体

_DELTA_MANIFEST_VERSION = "version"
_DIGEST_PREFIX = "md5_cache"
_DIGEST_SUFFIX = ".json"
_SHARED_TOOL_FILES = (
    "krpatch",
    "krpatch.exe",
    "krpatch.download",
    "krpatch.exe.download",
    "krpatch.version",
    "hpatchz.exe",
)

# 允许整目录删除的托管路径前缀。
_REMOVABLE_PREFIXES = (SERVER_DIFF_CACHE_DIR, INCREMENTAL_DIR, CACHE_DIR)


@dataclass(frozen=True)
class Usage:
    """一组路径的规模：文件数、逻辑字节数、独占字节数、共用字节数。

    独占是删掉就能腾出的空间；共用是还有别的引用占着的块，要一起删才释放。
    """

    files: int = 0
    logical: int = 0
    exclusive: int = 0
    shared: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            self.files + other.files,
            self.logical + other.logical,
            self.exclusive + other.exclusive,
            self.shared + other.shared,
        )

    @property
    def empty(self) -> bool:
        return self.files == 0 and self.logical == 0


@dataclass(frozen=True)
class CleanTarget:
    """一组待删除资源；paths 已包含该组要删的全部路径。

    active 为真表示当前服缓存与当前游戏版本一致，删除前需先切到别的服；
    版本已经过期的缓存不算当前服资源，不标记为 active。
    """

    key: str
    label: str
    paths: Tuple[Path, ...]
    cleanup: str = CLEANUP_NONE
    tier: Optional[str] = None
    server: Optional[str] = None
    active: bool = False


def _unique_paths(paths: Iterable[Path]) -> Iterable[Path]:
    """去重并跳过软链接：同一个补丁目录会同时出现在源服与目标服两个分组里。"""
    seen = set()
    for path in paths:
        if path.is_symlink():
            continue
        key = path.resolve()
        if key in seen:
            continue
        seen.add(key)
        yield path


def measure(paths: Iterable[Path]) -> Usage:
    """累计一组路径的规模，文件与目录用同一个口径。

    独占是这组路径自己能腾出的部分；同时被组外引用的块算共用。
    """
    total = Usage()
    for path in _unique_paths(paths):
        total += Usage(*subtree_usage(path))
    return total


def measure_sizes(paths: Iterable[Path]) -> Usage:
    """只统计文件数与逻辑字节数，不查物理块占比。

    档位包含各服缓存里的同档位副本，多份副本互为 reflink，逐项统计逻辑大小会
    把同一批块算好几遍，逐项统计独占又会把能释放的块算成 0。所以只报规模，
    释放量等删除后用可用空间差给出。
    """
    total = Usage()
    for path in _unique_paths(paths):
        files, logical = subtree_sizes(path)
        total += Usage(files, logical)
    return total


def target_usage(target: "CleanTarget") -> Usage:
    """目标的规模口径：档位只算规模，其它类别按独占/共用分开。"""
    if target.cleanup == CLEANUP_TIER:
        return measure_sizes(target.paths)
    return measure(target.paths)


def describe_target(target: "CleanTarget", usage: Usage) -> str:
    """菜单里的一行说明：档位报规模，其它类别报独占/共用。"""
    if target.cleanup != CLEANUP_TIER:
        return describe_usage(usage)
    if usage.empty:
        return t("无可删除内容")
    return t("{files} 个文件 · 共 {size}（含各服缓存副本）", files=usage.files, size=human_size(usage.logical))


def target_style(target: "CleanTarget", usage: Usage) -> str:
    """菜单里的高亮：有内容可删就用绿色，只有共用块的服务器缓存用黄色提醒。"""
    if target.cleanup == CLEANUP_TIER:
        return "" if usage.empty else "green"
    return usage_style(usage)


def describe_usage(usage: Usage) -> str:
    """菜单里的一行占用说明：只说删掉能腾出多少，共用部分用共用两个字带过。"""
    if usage.empty:
        return t("无可删除内容")
    if usage.exclusive and usage.shared:
        return t(
            "释放 {exclusive} · 共用 {shared}",
            exclusive=human_size(usage.exclusive),
            shared=human_size(usage.shared),
        )
    if usage.exclusive:
        return t("释放 {size}", size=human_size(usage.exclusive))
    if usage.shared:
        return t("不释放 · 共用 {size}", size=human_size(usage.shared))
    return t("无占用")


def usage_style(usage: Usage) -> str:
    """有独占空间可释放时用绿色，只有共用块时用黄色提醒。"""
    if usage.exclusive:
        return "green"
    return "yellow" if usage.shared else ""


def cached_servers(diff_cache_dir: Path) -> List[str]:
    """diff_cache 下有缓存目录的服务器，按名称排序。"""
    if not diff_cache_dir.is_dir():
        return []
    return sorted(
        child.name
        for child in diff_cache_dir.iterdir()
        if child.is_dir() and child.name not in (SERVER_DIFF_CACHE_DELTA, SERVER_DIFF_CACHE_STAGING)
    )


def delta_pairs(diff_cache_dir: Path) -> List[str]:
    """已有的补丁目录名，形如 bilibili-global。"""
    delta_dir = diff_cache_dir / SERVER_DIFF_CACHE_DELTA
    if not delta_dir.is_dir():
        return []
    return sorted(child.name for child in delta_dir.iterdir() if child.is_dir())


def _pair_sides(pair: str) -> Tuple[str, ...]:
    return tuple(pair.split("-"))


def game_body_paths(game_dir: Path) -> Tuple[Path, ...]:
    """游戏目录下除 .ww_manager 以外的顶层条目。

    不按清单枚举：游戏内下的热补丁、引擎文件等不一定在官方清单里。
    """
    root = Path(game_dir)
    if not root.is_dir():
        return ()
    return tuple(sorted(entry for entry in root.iterdir() if entry.name != TOOL_DIR))


def _cache_version(game_dir: Path) -> Tuple[bool, Optional[str]]:
    """返回 (是否过期, 清单记录的 major.minor 文本)。

    清单缺失或损坏时第二项为 None；当前版本不可解析时过期标记为 False。
    """
    try:
        manifest = Workspace(game_dir).read_json(f"{SERVER_DIFF_CACHE_DIR}/{SERVER_DIFF_CACHE_MANIFEST}")
    except ConfigError:
        return False, None
    stale = cache_major_change(manifest, launcher_version(game_dir)) is not None
    major = cache_major_minor(manifest)
    version = f"{major[0]}.{major[1]}" if major is not None else None
    return stale, version


def server_targets(game_dir: Path, active_server: Optional[str] = None) -> List[CleanTarget]:
    """每个服一组：该服的文件缓存与补丁；本机只有这一个服时改为卸载游戏本体。

    active_server 是当前运行的渠道。版本一致的当前服缓存要等切走之后才不再被引用，
    有别的服在场时禁止删除；版本过期的缓存不受保护。只有当前服且游戏目录确有本体
    文件时，额外提供卸载游戏本体，删它等于卸载整个游戏。
    """
    diff_cache = game_dir / SERVER_DIFF_CACHE_DIR
    servers = cached_servers(diff_cache)
    stale, cache_version = _cache_version(game_dir)
    protected_active = active_server if active_server and not stale else None
    others = [server for server in servers if server != active_server]
    pairs = delta_pairs(diff_cache)
    body = game_body_paths(game_dir)
    targets: List[CleanTarget] = []
    # 游戏目录没有本体文件时不提供卸载项：那只是清缓存，不该按卸载确认。
    if active_server and not others and body:
        targets.append(
            CleanTarget(
                key=f"uninstall:{active_server}",
                label=t(
                    "{server} · 卸载游戏本体",
                    server=t(SERVER_NAMES.get(active_server, active_server)),
                ),
                paths=(*body, diff_cache / active_server),
                cleanup=CLEANUP_UNINSTALL,
                server=active_server,
            )
        )
    for server in servers:
        related = tuple(diff_cache / SERVER_DIFF_CACHE_DELTA / pair for pair in pairs if server in _pair_sides(pair))
        if server == protected_active and not others:
            continue
        server_label = t(SERVER_NAMES.get(server, server))
        if cache_version is not None:
            server_label = t("{server} · {version}", server=server_label, version=cache_version)
        targets.append(
            CleanTarget(
                key=f"server:{server}",
                label=server_label,
                paths=(diff_cache / server, *related),
                cleanup=CLEANUP_DELTA,
                server=server,
                active=server == protected_active,
            )
        )
    orphans = tuple(
        diff_cache / SERVER_DIFF_CACHE_DELTA / pair
        for pair in pairs
        if not any(side in servers for side in _pair_sides(pair))
    )
    if orphans:
        targets.append(
            CleanTarget(key="server:delta", label=t("无对应缓存的切换补丁"), paths=orphans, cleanup=CLEANUP_DELTA)
        )
    return targets


def download_targets(game_dir: Path) -> List[CleanTarget]:
    """待应用的预下载与分包、已应用的历史记录与共享补丁器缓存分组。"""
    targets = [
        CleanTarget("download:pending", t("待应用的预下载与分包"), (game_dir / INCREMENTAL_DIR,)),
        CleanTarget("download:history", t("已应用的更新历史"), (game_dir / CACHE_DIR / PACKS_SUBDIR,)),
    ]
    cache_dir = game_dir / CACHE_DIR
    tool_paths = []
    for name in _SHARED_TOOL_FILES:
        path = cache_dir / name
        if path.exists():
            tool_paths.append(path)
    if tool_paths:
        targets.append(CleanTarget("cache:tools", t("共享补丁器缓存"), tuple(tool_paths)))
    return targets


def tier_target(game_dir: Path, tier: str) -> CleanTarget:
    """一个档位的删除目标：本体、版本化可选包、各服缓存副本与安装登记。

    路径清单由 resource.tier_owned_paths 提供，ww resource 删除时用同一份。
    """
    owned = tuple(game_dir / relative for relative in resource_cmd.tier_owned_paths(game_dir, tier))
    return CleanTarget(
        key=f"tier:{tier}",
        label=t("{tier} · {name}", tier=tier.upper(), name=tier_name(tier)),
        paths=(*owned, game_dir / tier_marker(tier), game_dir / md5_cache_for_tier(tier)),
        cleanup=CLEANUP_TIER,
        tier=tier,
    )


def tier_targets(game_dir: Path, present: Sequence[str]) -> List[CleanTarget]:
    """已安装档位各一组；删除动作交给 remove_resource_tier。"""
    return [tier_target(game_dir, tier) for tier in TIER_MENU_ORDER if tier in set(present)]


def digest_targets(game_dir: Path) -> List[CleanTarget]:
    """md5 校验缓存文件，按档位分开的与公共的一起清理。"""
    paths = tuple(sorted((game_dir / TOOL_DIR).glob(f"{_DIGEST_PREFIX}*{_DIGEST_SUFFIX}")))
    if not paths:
        return []
    return [CleanTarget("digest:md5", t("md5 校验缓存文件"), paths, cleanup=CLEANUP_DIGEST)]


def temp_targets(game_dir: Path) -> List[CleanTarget]:
    """中断遗留的暂存目录；残留的下载中间文件由下载器启动时清理。"""
    staging = game_dir / SERVER_DIFF_CACHE_DIR / SERVER_DIFF_CACHE_STAGING
    if not staging.exists():
        return []
    return [CleanTarget("temp:staging", t("切换暂存目录"), (staging,))]


def category_targets(
    game_dir: Path,
    category: str,
    tiers: Sequence[str] = (),
    active_server: Optional[str] = None,
) -> List[CleanTarget]:
    """按类别列出一级目标；tiers 是当前已安装的档位，active_server 是当前渠道。"""
    if category == CATEGORY_SERVERS:
        return server_targets(game_dir, active_server)
    if category == CATEGORY_DOWNLOADS:
        return download_targets(game_dir)
    if category == CATEGORY_TIERS:
        return tier_targets(game_dir, tiers)
    if category == CATEGORY_DIGEST:
        return digest_targets(game_dir)
    if category == CATEGORY_TEMPS:
        return temp_targets(game_dir)
    raise ConfigError(t("未知的清理类别: {category}", category=category))


def guarded_path(game_dir: Path, path: Path, *, allow_game_body: bool = False) -> Path:
    """校验路径可删并返回解析后的绝对路径；越界或未登记抛 ConfigError。

    allow_game_body 只给卸载用：允许游戏目录下的顶层条目，.ww_manager 永远不动。
    """
    root = Path(game_dir).resolve()
    target = Path(path).resolve()
    if target == root or root not in target.parents:
        raise ConfigError(t("{path} 在游戏目录之外，跳过", path=path))
    relative = target.relative_to(root).as_posix()
    if allow_game_body and target.parent == root and target.name != TOOL_DIR:
        return target
    if relative in TIER_CONTENT_DIRS.values():
        return target
    for prefix in _REMOVABLE_PREFIXES:
        if relative == prefix or relative.startswith(f"{prefix}/"):
            return target
    parent, _, name = relative.rpartition("/")
    if parent == TOOL_DIR and name.startswith(_DIGEST_PREFIX) and name.endswith(_DIGEST_SUFFIX):
        return target
    raise ConfigError(t("{path} 不归工具管，跳过", path=path))


def remove_target(game_dir: Path, target: CleanTarget) -> Usage:
    """删除目标内的全部路径，返回删除前量到的规模。

    先校验所有路径再删第一个文件：任何一处越界都在动磁盘之前失败，不会删一半。
    """
    if target.cleanup == CLEANUP_TIER:
        raise ConfigError(t("档位请用 ww resource <tier> --remove 删除"))
    if target.active:
        raise ConfigError(
            t(
                "{server} 是当前正在使用的服务器，请先 ww checkout 到其它服务器再删除",
                server=target.label,
            )
        )
    uninstall = target.cleanup == CLEANUP_UNINSTALL
    paths = [guarded_path(game_dir, path, allow_game_body=uninstall) for path in target.paths]
    freed = measure(paths)
    for path in paths:
        if not path.exists() or path.is_symlink():
            continue
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as e:
            raise as_context(e, t("删除 {path} 失败: {err}", path=path, err=e)) from e
    if target.cleanup == CLEANUP_DELTA:
        drop_delta_entries(game_dir)
    elif target.cleanup == CLEANUP_DIGEST:
        forget_verification(game_dir)
    elif uninstall:
        reset_install_state(game_dir)
    return freed


def reset_install_state(game_dir: Path) -> None:
    """游戏本体删除后清掉 state 的安装记录：版本、档位、未完成标记与校验指纹。"""
    workspace = Workspace(game_dir)
    try:
        state = workspace.read_json(STATE)
    except ConfigError:
        return
    if not isinstance(state, dict):
        return
    # 必须保留 _read_resource_state() 能解析的合法空结构：删掉 versions 会让后续
    # 读取直接报「分包版本记录非法」。
    state["active_tier"] = None
    state["versions"] = {}
    state["incomplete"] = []
    for key in ("verified", "common_server"):
        state.pop(key, None)
    try:
        workspace.write_json(STATE, state)
    except ConfigError:
        return


def drop_delta_entries(game_dir: Path) -> None:
    """删掉补丁 manifest 里目录已不存在的条目，其余字段原样保留。"""
    workspace = Workspace(game_dir)
    relative = f"{SERVER_DIFF_CACHE_DIR}/{SERVER_DIFF_CACHE_DELTA}/{SERVER_DIFF_CACHE_MANIFEST}"
    try:
        data = workspace.read_json(relative)
    except ConfigError:
        return
    if not isinstance(data, dict):
        return
    remaining = set(delta_pairs(game_dir / SERVER_DIFF_CACHE_DIR))
    kept = {
        key: value
        for key, value in data.items()
        if key == _DELTA_MANIFEST_VERSION or key.replace("->", "-") in remaining
    }
    if len(kept) == len(data):
        return
    workspace.write_json(relative, kept)


def forget_verification(game_dir: Path) -> None:
    """md5 校验缓存被删后，state 里的校验指纹也要失效，否则下次校验会跳过重建。"""
    workspace = Workspace(game_dir)
    try:
        state = workspace.read_json(STATE)
    except ConfigError:
        return
    if not isinstance(state, dict) or "verified" not in state:
        return
    state.pop("verified", None)
    try:
        workspace.write_json(STATE, state)
    except ConfigError:
        return


def render_summary(
    game_dir: Path,
    tiers: Sequence[str] = (),
    active_server: Optional[str] = None,
) -> List[str]:
    """非交互模式的汇总：每项一行，不把各项的共用字节相加。

    共用字节是「与别处共享」的口径，两项之间也会互相共享，相加会重复计数。
    """
    lines = []
    for category in CATEGORY_ORDER:
        label = category_label(category)
        targets = category_targets(game_dir, category, tiers, active_server)
        if not targets:
            lines.append(t("{label}: 无可删除内容", label=label))
            continue
        for target in targets:
            detail = describe_target(target, target_usage(target))
            if target.active:
                detail += t("（当前服务器，需先 ww checkout 才能删除）")
            lines.append(t("{label} · {target}: {detail}", label=label, target=target.label, detail=detail))
    return lines


def read_state(game_dir: Path) -> Optional[dict]:
    """读 state.json；缺失或损坏返回 None。"""
    try:
        data = Workspace(game_dir).read_json(STATE)
    except ConfigError:
        return None
    return data if isinstance(data, dict) else None
