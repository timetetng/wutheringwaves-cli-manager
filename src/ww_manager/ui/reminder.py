"""命令结束时的提醒面板输出。"""

from typing import Optional, Sequence

from rich.box import ROUNDED
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from ww_manager.base.i18n import t


def render_reminder(title: str, body: str, *, console: Optional[Console] = None) -> None:
    """在交互终端用 Rich 圆角面板输出一条提醒。"""
    out = console if console is not None else Console(stderr=True)
    panel = Panel(
        Text(body, style="bold"),
        box=ROUNDED,
        border_style="yellow",
        title=Text(title, style="bold yellow"),
        title_align="left",
        padding=(0, 1),
        expand=False,
    )
    out.print(panel, highlight=False, soft_wrap=False)


def incremental_reminder_text(version: str = "", schedule_lines: Optional[Sequence[str]] = None) -> tuple[str, str]:
    """返回增量包提醒的标题与正文；可选附带日程文案行。"""
    title = t("[鸣潮] {version} 可下载增量包！", version=version) if version else t("鸣潮有可下载的增量包")
    body = t("使用 ww predownload 下载")
    if schedule_lines:
        body += "\n" + "\n".join(schedule_lines)
    return title, body


def update_reminder_text(version: str) -> tuple[str, str]:
    """返回工具更新提醒的标题与正文。"""
    return t("[ww-manager] {version} 可更新！", version=version), t("使用 ww update 更新")


def render_incremental_reminder(
    version: str = "", console: Optional[Console] = None, *, schedule_lines: Optional[Sequence[str]] = None
) -> None:
    """提醒可下载的游戏增量包。"""
    title, body = incremental_reminder_text(version, schedule_lines)
    render_reminder(title, body, console=console)


def render_update_reminder(version: str, console: Optional[Console] = None) -> None:
    """提醒可更新的 ww-manager 工具版本。"""
    title, body = update_reminder_text(version)
    render_reminder(title, body, console=console)
