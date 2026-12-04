"""日志渲染：级别用彩色字母对齐，WARNING 与 ERROR 用圆角面板；日志与进度条共用同一个 Console。"""

import logging
import threading
import time
import traceback
from typing import Dict, List, NamedTuple, Optional, Tuple

from rich.box import ROUNDED
from rich.console import Console, Group
from rich.panel import Panel
from rich.text import Text

from ww_manager.base.i18n import t
from ww_manager.ui.console import console as default_console

# 级别只用文字颜色区分，不铺底色、不加符号：等宽字体里方块和半圆字符不可靠。
LEVEL_STYLES: Dict[str, str] = {
    "DEBUG": "grey58",
    "INFO": "cyan",
}

MESSAGE_STYLES: Dict[str, str] = {
    "DEBUG": "grey58",
}

LEVEL_WIDTH = 8


class PanelStyle(NamedTuple):
    """一块面板的配色：边框、标题、正文。"""

    border: str
    title: str
    message: str


# 面板级别与配色；同一配色的连续记录合并进同一块面板。
PANEL_STYLES: Dict[str, PanelStyle] = {
    "WARNING": PanelStyle("yellow", "yellow", ""),
    "ERROR": PanelStyle("indian_red", "indian_red", "light_salmon3"),
    "CRITICAL": PanelStyle("indian_red", "indian_red", "light_salmon3"),
}


def panel_style(level: str) -> Optional[PanelStyle]:
    """返回该级别的面板配色；不是面板级别时返回 None。"""
    return PANEL_STYLES.get(level.upper())


# 连续同级别记录合并成一块面板的上限；超过后另起一块，避免一屏被单个问题淹没。
DEFAULT_BURST_LINES = 8
DEFAULT_BURST_DELAY = 0.4


def render_log(console: Console, level: str, message: str) -> None:
    """按级别打印一行；面板级别的消息单独成块。消息按纯文本处理，文件名里的方括号不会被当成标记。"""
    name = level.upper()
    if panel_style(name) is not None:
        render_panel(console, [(name, message, 1)])
        return

    line = Text()
    line.append(time.strftime("%H:%M:%S"), style="grey50")
    line.append(" ")
    line.append(f"{name:<{LEVEL_WIDTH}}", style=LEVEL_STYLES.get(name, "white"))
    line.append(message, style=MESSAGE_STYLES.get(name, ""))
    console.print(line, highlight=False, soft_wrap=False)


def render_panel(console: Console, entries: List[Tuple[str, str, int]], hidden: int = 0) -> None:
    """把一批同配色的消息放进一个圆角面板，标题取首条的时间与级别。"""
    if not entries:
        return
    style = panel_style(entries[0][0]) or PANEL_STYLES["ERROR"]
    mixed = len({level for level, _, _ in entries}) > 1
    rows = []
    for level, message, count in entries:
        row = Text()
        if mixed:
            row.append(f"{level} ", style=f"bold {style.title}")
        if count > 1:
            row.append(f"×{count} ", style="grey58")
        row.append(message, style=style.message)
        rows.append(row)
    if hidden:
        rows.append(Text(t("…还有 {count} 条", count=hidden), style="grey58"))

    first_level = entries[0][0]
    title = f"[{style.title}]{time.strftime('%H:%M:%S')} {first_level}[/]"
    console.print(
        Panel(
            Group(*rows),
            box=ROUNDED,
            border_style=style.border,
            title=title,
            title_align="left",
            padding=(0, 1),
            expand=False,
        ),
        soft_wrap=False,
    )


class ConsoleLogHandler(logging.Handler):
    """把日志交给 render_log；面板级别的记录先攒着，攒完一次性画一块面板。"""

    def __init__(
        self,
        console: Optional[Console] = None,
        burst_lines: int = DEFAULT_BURST_LINES,
        burst_delay: float = DEFAULT_BURST_DELAY,
    ) -> None:
        super().__init__()
        self.console = console if console is not None else default_console
        self.burst_lines = max(1, burst_lines)
        self.burst_delay = max(0.0, burst_delay)
        self.setFormatter(logging.Formatter("%(message)s"))
        self._pending: List[Tuple[str, str, int]] = []
        self._pending_style: Optional[PanelStyle] = None
        self._dropped = 0
        self._timer: Optional[threading.Timer] = None

    # --- 面板攒批 ---

    def flush_pending(self) -> None:
        """把攒下的面板记录画成一块；没有待处理内容时什么都不做。"""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self._pending and not self._dropped:
            return
        pending, self._pending = self._pending, []
        dropped, self._dropped = self._dropped, 0
        self._pending_style = None
        try:
            render_panel(self.console, pending, dropped)
        except Exception:
            for level, message, _ in pending:
                self.console.print(f"{time.strftime('%H:%M:%S')} [{level}] {message}")

    def _queue_panel(self, level: str, message: str, style: PanelStyle) -> None:
        if self._pending_style is not None and self._pending_style != style:
            # 配色不同（WARNING 与 ERROR）的记录不混进同一块面板。
            self.flush_pending()
        self._pending_style = style
        if self._pending and self._pending[-1][1] == message:
            # 同一句刷屏时只记次数，面板里显示「×N」。
            level_name, text, count = self._pending[-1]
            self._pending[-1] = (level_name, text, count + 1)
            return
        if len(self._pending) >= self.burst_lines:
            self._dropped += 1
            return
        self._pending.append((level, message, 1))
        if self._timer is None and self.burst_delay > 0:
            self._timer = threading.Timer(self.burst_delay, self.flush_pending)
            self._timer.daemon = True
            self._timer.start()

    # --- logging 接口 ---

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level = record.levelname.upper()
            message = self.format(record)
            if record.exc_info:
                message = f"{message}\n{traceback.format_exc().rstrip()}"
            style = panel_style(level)
            if style is not None:
                self._queue_panel(level, message, style)
                return
            self.flush_pending()
            render_log(self.console, level, message)
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        self.flush_pending()
        super().close()


def setup_logging(verbose: bool = False, console: Optional[Console] = None) -> None:
    """替换根日志处理器：INFO 起，-v 时打开 DEBUG。"""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, ConsoleLogHandler):
            handler.close()
        root.removeHandler(handler)
    root.addHandler(ConsoleLogHandler(console))
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
