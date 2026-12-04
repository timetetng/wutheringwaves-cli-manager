"""交互外壳：服务器/档位菜单与确认，允许 import typer 与 ui.menu。"""

import logging
import sys
from pathlib import Path
from typing import TYPE_CHECKING, List, Optional

import typer
from prompt_toolkit.application import Application

from ww_manager.base.disk_usage import human_size
from ww_manager.base.errors import WWError
from ww_manager.base.i18n import t
from ww_manager.commands import clean
from ww_manager.commands.checkout.policy import CACHE_MODES, DEFAULT_CACHE_MODE
from ww_manager.config import SERVER_NAMES
from ww_manager.game.launcher import detect_server
from ww_manager.game.tiers import (
    DEFAULT_TIER,
    TIER_INSTALLED,
    TIER_MENU_ORDER,
    tier_name,
    tier_state_label,
)
from ww_manager.ui.menu import MenuOption, MenuShortcut, build_selection_menu

if TYPE_CHECKING:  # 仅供类型标注：真实对象由 cli.py 注入，避免这一层 import core。
    from ww_manager.core import WGameManager

logger = logging.getLogger("WW_Manager")


def interactive_terminal() -> bool:
    """能起菜单吗：stdin 与 stdout 都是终端才算（管道、重定向都不行）。"""
    return sys.stdin.isatty() and sys.stdout.isatty()


def run_menu(application: Application[Optional[MenuOption]]) -> Optional[MenuOption]:
    """跑一次菜单；Ctrl-C / EOF 当作「放弃」，不把异常抛给命令层。"""
    try:
        return application.run()
    except (EOFError, KeyboardInterrupt):
        return None


def local_server(path) -> Optional[str]:
    """当前安装属于哪个渠道；未知时返回 None，让菜单不预选任何一项。"""
    return detect_server(path, None)


def select_server(path, *, title: str) -> Optional[str]:
    """服务器菜单；返回渠道名（"cn"/"global"/"bilibili"）或 None 表示放弃。"""
    selected = run_menu(
        build_selection_menu(
            [MenuOption(key, f"{key} · {t(name)}") for key, name in SERVER_NAMES.items()],
            local_server(path),
            title=title,
            current_label=t("当前服务器"),
        )
    )
    return selected.key if selected is not None else None


_CACHE_MODE_COPY = {
    "full": ("完整缓存（切换最快）", "两服完整文件都留在本地，之后切换不用再下载"),
    "patch": ("补丁缓存（省磁盘）", "只保留补丁和必要的整文件，磁盘占用较小"),
    "auto": ("自动选择", "按文件系统自动选择"),
}


def select_cache_mode(*, current: str = DEFAULT_CACHE_MODE) -> Optional[str]:
    """首次国际服切换的缓存策略；只返回选择，不写配置。"""
    options = []
    for mode in CACHE_MODES:
        label, description = (t(text) for text in _CACHE_MODE_COPY[mode])
        if mode == "full":
            details = t("支持 reflink 的文件系统会与游戏文件共享数据块；其他文件系统会占用接近完整文件大小")
        elif mode == "patch":
            details = t("不建立源服完整缓存；切换时应用补丁，通常比完整缓存慢")
        else:
            details = t("支持 reflink 时用完整缓存，否则用补丁缓存")
        style = "green bold" if mode == "full" else ""
        options.append(MenuOption(mode, label, description=description, details=details, description_style=style))
    choice = run_menu(
        build_selection_menu(
            options,
            current,
            title=t("国际服缓存策略（首次选择）"),
            subtitle=t("选择会写入 ww config checkout.cache_mode；--cache-mode 只对本次生效"),
            current_label=t("当前默认"),
        )
    )
    return choice.key if choice is not None else None


def select_tier(title: str, *, current: str = DEFAULT_TIER) -> Optional[str]:
    """档位菜单；用于首次下载时挑一个档位。"""
    choice = run_menu(
        build_selection_menu(
            [MenuOption(tier, f"{tier.upper()} · {tier_name(tier)}") for tier in TIER_MENU_ORDER],
            current,
            title=title,
            current_label=t("默认下载"),
        )
    )
    return choice.key if choice is not None else None


def confirm_resource_removal(manager: "WGameManager", tier: str) -> bool:
    """删档位前的确认：与 ww clean 的画质档位共用同一份文案与路径清单。"""
    target = clean.tier_target(manager.game_folder, tier)
    return confirm_clean(target, clean.target_usage(target))


def run_resource_menu(manager: "WGameManager", *, force_space: bool = False) -> None:
    """展示档位；删除动作经额外确认后执行并刷新菜单。

    已安装且版本匹配的档位不再重复校验，选中即切换；空间不足的档位直接标成
    不可选，避免用户点进去才在下载阶段被拒。
    """
    focused_key = None
    rows: List[dict] = []
    stale = True
    while True:
        # 预检会对每个未安装档位算 MD5，只在磁盘状态变了（删档位）之后重算。
        if stale:
            rows = manager.resource_menu_data()
            stale = False
        free = manager.available_disk_space()
        options = []
        for row in rows:
            tier = row["tier"]
            if row["error"]:
                description = t("× 暂不可用")
                details = t("大小未知（无法获取有效清单）")
                blocked = row["error"]
            else:
                version = row["prepared"]["version"]
                description = (
                    t("✓ 已安装 · v{version}", version=version)
                    if row["installed"]
                    else t("× {state} · 目标 v{version}", state=tier_state_label(row["state"]), version=version)
                )
                if row["state"] == TIER_INSTALLED and not row["installed"]:
                    description = t("× 需更新 · v{current} → v{target}", current=row["version"], target=version)
                details = t(
                    "完整包 {total} GiB · 本次下载 {download} GiB",
                    total=f"{row['total_size'] / 1024**3:.2f}",
                    download=f"{row['download_size'] / 1024**3:.2f}",
                )
                blocked = None if force_space else manager.space_shortage(row["download_size"], free)
            options.append(
                MenuOption(
                    key=tier,
                    label=f"{tier.upper()} · {tier_name(tier)}",
                    description=description,
                    details=details,
                    blocked_reason=blocked,
                    description_style="green bold" if row["installed"] else "red bold",
                )
            )
        space = f"{free / 1024**3:.2f} GiB" if free is not None else t("未知（无法检查）")
        subtitle = t("可用空间 {space} · 不计解压与预留空间", space=space)
        if force_space:
            subtitle += t(" · --force 已绕过空间拦截")
        current = manager._read_resource_state()["active_tier"]
        selected = run_menu(
            build_selection_menu(
                options,
                current,
                title=t("画质档位"),
                subtitle=subtitle,
                initial_key=focused_key,
                shortcuts=[MenuShortcut("d", t("删除高亮档位"), "remove")],
            )
        )
        if selected is None:
            return
        if selected.action == "remove":
            focused_key = selected.key
            if confirm_resource_removal(manager, selected.key):
                manager.remove_resource_tier(selected.key)
                stale = True
            continue
        row = next(row for row in rows if row["tier"] == selected.key)
        manager.select_resource_tier(selected.key, row["prepared"], force_space=force_space)
        return


def installed_tiers(manager: "WGameManager") -> List[str]:
    """有目录或版本记录的档位；清理菜单只列这些，不展示空项。"""
    return [row["tier"] for row in manager.resource_tier_status() if row["present"] or row["version"]]


def relative_to_game(game_folder: Path, path: Path) -> str:
    """菜单里的路径按游戏目录相对显示，确认提示里再给绝对路径。"""
    try:
        return path.resolve().relative_to(Path(game_folder).resolve()).as_posix()
    except ValueError:
        return str(path)


def confirm_clean(target: "clean.CleanTarget", usage: "clean.Usage") -> bool:
    """把要删的路径与规模逐条列出，默认不删；卸载游戏本体要求键入服务器名。"""
    lines = [t("确定删除「{label}」吗？", label=target.label)]
    if target.cleanup == clean.CLEANUP_TIER:
        lines.append(
            t(
                "将删除 {files} 个文件，共 {size}（含各服缓存中的同档位副本）",
                files=usage.files,
                size=human_size(usage.logical),
            )
        )
        lines.append(t("副本之间共享数据块，实际释放量在删除完成后报告"))
        lines.append(t("档位目录内自行放置的文件也会一并删除；若为当前默认档位，将清除默认选择"))
    else:
        lines.append(
            t(
                "可释放: {size}（{files} 个文件，逻辑 {logical}）",
                size=human_size(usage.exclusive),
                files=usage.files,
                logical=human_size(usage.logical),
            )
        )
        if usage.shared:
            lines.append(
                t(
                    "另有 {size} 与其它资源共用同一份数据块，只删这一项不会腾出这部分空间",
                    size=human_size(usage.shared),
                )
            )
    lines.append(t("将删除:"))
    existing = [path for path in target.paths if path.exists()]
    lines.extend(f"  {path}" for path in existing)
    if not existing:
        lines.append(t("  （无）"))
    if target.cleanup == clean.CLEANUP_UNINSTALL:
        lines.append(t("删除游戏本体后需要重新下载。输入服务器名 {server} 确认:", server=target.server))
        try:
            answer = typer.prompt("\n".join(lines), default="", show_default=False)
        except (typer.Abort, EOFError, KeyboardInterrupt):
            return False
        return answer.strip() == target.server
    try:
        return typer.confirm("\n".join(lines), default=False)
    except (typer.Abort, EOFError, KeyboardInterrupt):
        return False


def back_shortcuts() -> List[MenuShortcut]:
    """二级菜单返回上级；Esc 仍是退出整个菜单。"""
    return [MenuShortcut("left backspace", t("返回上级"), "back", "←/Backspace")]


def _clean_block_reason(target: "clean.CleanTarget", usage: "clean.Usage") -> Optional[str]:
    """当前服与空目标都不可确认；当前服的提示要把下一步命令写清楚。"""
    if target.active:
        return t("当前正在使用该服务器，请先 ww checkout 到其它服务器")
    return t("没有可删除的内容") if usage.empty else None


def run_clean_menu(manager: "WGameManager", *, assume_yes: bool = False) -> None:
    """两级菜单：先选类别，选中后才统计该类各项的占用。"""
    while True:
        category = run_menu(
            build_selection_menu(
                [
                    MenuOption(key, clean.category_label(key), description=clean.category_description(key))
                    for key in clean.CATEGORY_LABELS
                ],
                None,
                title=t("清理什么资源"),
            )
        )
        if category is None:
            return
        if not run_clean_category(manager, category.key, assume_yes=assume_yes):
            return


def run_clean_category(manager: "WGameManager", category: str, *, assume_yes: bool = False) -> bool:
    """二级菜单：返回 True 表示回到一级，False 表示退出整个菜单。

    删除完成后重算占用并留在二级菜单，方便连续清理同类资源。
    """
    label = clean.category_label(category)
    active = local_server(manager.game_folder)
    while True:
        targets = clean.category_targets(manager.game_folder, category, installed_tiers(manager), active)
        if not targets:
            logger.info(t("没有可清理的内容"))
            return True
        usages = {target.key: clean.target_usage(target) for target in targets}
        options = [
            MenuOption(
                target.key,
                target.label,
                description=clean.describe_target(target, usages[target.key]),
                blocked_reason=_clean_block_reason(target, usages[target.key]),
                description_style=clean.target_style(target, usages[target.key]),
            )
            for target in targets
        ]
        selected = run_menu(build_selection_menu(options, None, title=label, shortcuts=back_shortcuts()))
        if selected is None:
            return False
        if selected.action == "back":
            return True
        target = next(item for item in targets if item.key == selected.key)
        # 卸载游戏本体要键入服务器名，--yes 也不能跳过这道确认。
        needs_confirm = not assume_yes or target.cleanup == clean.CLEANUP_UNINSTALL
        if needs_confirm and not confirm_clean(target, usages[target.key]):
            continue
        if target.cleanup == clean.CLEANUP_TIER and target.tier:
            manager.remove_resource_tier(target.tier)
            continue
        freed = clean.remove_target(manager.game_folder, target)
        if freed.exclusive:
            logger.info(t("已删除 {label}，释放 {size}", label=target.label, size=human_size(freed.exclusive)))
        else:
            logger.info(t("已删除 {label}；数据块仍被其它资源引用，暂时没有腾出空间", label=target.label))


def require_interactive(hint: str) -> None:
    """非交互环境里需要菜单时，给一句能照着敲的示例而不是抛 EOF。"""
    if not interactive_terminal():
        raise WWError(hint)
