"""用例的交互外壳：服务器/档位菜单与确认。

和 `commands/` 里其它模块的区别：那些是「纯用例」，只做事不说话；这里负责
把用例摆成一个菜单——选服务器、选档位、选中后调用，删档位前先确认。

所以本模块允许 import typer 与 `ui.menu`（其它 use case 模块不允许），
由它把「问」和「做」分开：问在这里，做在 `commands/<name>.py` 与管理器里。
"""

import logging
import sys
from typing import TYPE_CHECKING, List, Optional

import typer
from prompt_toolkit.application import Application

from ww_manager.base.errors import WWError
from ww_manager.base.paths import tier_content_dir
from ww_manager.commands.checkout.policy import CACHE_MODES, DEFAULT_CACHE_MODE
from ww_manager.game.launcher import detect_server
from ww_manager.game.tiers import DEFAULT_TIER, TIER_INSTALLED, TIER_MENU_ORDER, TIER_NAMES, tier_state_label
from ww_manager.ui.menu import MenuOption, MenuShortcut, build_selection_menu

if TYPE_CHECKING:  # 仅供类型标注：真实对象由 cli.py 注入，避免这一层 import core。
    from ww_manager.core import WGameManager

logger = logging.getLogger("WW_Manager")

SERVER_NAMES = {"cn": "官服", "bilibili": "哔哩哔哩服", "global": "国际服"}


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
            [MenuOption(key, f"{key} · {name}") for key, name in SERVER_NAMES.items()],
            local_server(path),
            title=title,
            current_label="当前服务器",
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
        label, description = _CACHE_MODE_COPY[mode]
        if mode == "full":
            details = "支持 reflink 的文件系统会与游戏文件共享数据块；其他文件系统会占用接近完整文件大小"
        elif mode == "patch":
            details = "不建立源服完整缓存；切换时应用补丁，通常比完整缓存慢"
        else:
            details = "支持 reflink 时用完整缓存，否则用补丁缓存"
        style = "fg:ansigreen bold" if mode == "full" else ""
        options.append(MenuOption(mode, label, description=description, details=details, description_style=style))
    choice = run_menu(
        build_selection_menu(
            options,
            current,
            title="国际服缓存策略（首次选择）",
            subtitle="之后直接 checkout 沿用这个选择；--cache-mode 可修改默认",
            current_label="当前默认",
        )
    )
    return choice.key if choice is not None else None


def select_tier(title: str, *, current: str = DEFAULT_TIER) -> Optional[str]:
    """档位菜单；用于首次下载时挑一个档位。"""
    choice = run_menu(
        build_selection_menu(
            [MenuOption(tier, f"{tier.upper()} · {TIER_NAMES[tier]}") for tier in TIER_MENU_ORDER],
            current,
            title=title,
            current_label="默认下载",
        )
    )
    return choice.key if choice is not None else None


def confirm_resource_removal(manager: "WGameManager", tier: str) -> bool:
    """删档位前的确认；把「删哪些东西」写清楚，默认是「不删」。"""
    directory = manager.game_folder / tier_content_dir(tier)
    try:
        return typer.confirm(
            f"确定删除 {tier.upper()} · {TIER_NAMES[tier]} 档位吗？\n目录：{directory}\n"
            "将删除该目录内所有文件（包括自行放置的文件）、该档位缓存及安装登记。\n"
            "若为当前默认档位，也将清除默认选择；其它档位与公共资源保留。",
            default=False,
        )
    except (typer.Abort, EOFError, KeyboardInterrupt):
        return False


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
                description = "× 暂不可用"
                details = "大小未知（无法获取有效清单）"
                blocked = row["error"]
            else:
                version = row["prepared"]["version"]
                description = (
                    f"✓ 已安装 · v{version}"
                    if row["installed"]
                    else f"× {tier_state_label(row['state'])} · 目标 v{version}"
                )
                if row["state"] == TIER_INSTALLED and not row["installed"]:
                    description = f"× 需更新 · v{row['version']} → v{version}"
                details = (
                    f"完整包 {row['total_size'] / 1024**3:.2f} GiB · 本次下载 {row['download_size'] / 1024**3:.2f} GiB"
                )
                blocked = None if force_space else manager.space_shortage(row["download_size"], free)
            options.append(
                MenuOption(
                    key=tier,
                    label=f"{tier.upper()} · {TIER_NAMES[tier]}",
                    description=description,
                    details=details,
                    blocked_reason=blocked,
                    description_style="fg:ansigreen bold" if row["installed"] else "fg:ansired bold",
                )
            )
        space = f"{free / 1024**3:.2f} GiB" if free is not None else "未知（无法检查）"
        subtitle = f"可用空间 {space} · 不计解压与预留空间"
        if force_space:
            subtitle += " · --force 已绕过空间拦截"
        current = manager._read_resource_state()["active_tier"]
        selected = run_menu(
            build_selection_menu(
                options,
                current,
                title="画质档位",
                subtitle=subtitle,
                initial_key=focused_key,
                shortcuts=[MenuShortcut("d", "删除高亮档位", "remove")],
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


def require_interactive(hint: str) -> None:
    """非交互环境里需要菜单时，给一句能照着敲的示例而不是抛 EOF。"""
    if not interactive_terminal():
        raise WWError(hint)
