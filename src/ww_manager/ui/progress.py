"""进度条：一个总任务 + 每个分包一行子任务，靠 task.fields["kind"] 区分渲染。"""

import logging
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Dict, Optional

from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    ProgressColumn,
    SpinnerColumn,
    Task,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.progress_bar import ProgressBar
from rich.text import Text

from ww_manager.base.i18n import t

# 日志与进度条共用一个 Console，日志才能排在进度条上方打印而不是把画面打散。
from ww_manager.ui.console import console as shared_console
from ww_manager.ui.logging import render_log

logger = logging.getLogger("WW_Manager")

# 下载与 apply 共用一套配色：同一个分包/文件在两条进度条上的颜色一致。
RAINBOW_COLORS = [
    "bright_red",
    "orange1",
    "gold1",
    "yellow",
    "chartreuse1",
    "green",
    "spring_green1",
    "cyan1",
    "deep_sky_blue1",
    "dodger_blue1",
    "blue",
    "purple",
    "magenta",
    "hot_pink",
    "deep_pink2",
]


class RainbowBarColumn(BarColumn):
    """进度条与文件名使用相同的任务颜色。"""

    def render(self, task: Task) -> ProgressBar:
        color = RAINBOW_COLORS[task.id % len(RAINBOW_COLORS)]
        self.complete_style = color
        self.finished_style = color
        return super().render(task)


class RainbowTaskProgress(Progress):
    """按任务号给描述上彩虹色，与 RainbowBarColumn 的配色对齐。

    下载引擎只把文件名交给 add_task；上色放在这里，引擎就不必认识终端配色。
    """

    def add_task(self, description, *args, **kwargs):
        if isinstance(description, str):
            color = RAINBOW_COLORS[len(self.tasks) % len(RAINBOW_COLORS)]
            description = f"[{color}]{description}[/{color}]"
        return super().add_task(description, *args, **kwargs)


class WaitingSpeedColumn(TransferSpeedColumn):
    """速度尚未算出时显示等待文案。"""

    def render(self, task: Task) -> Text:
        speed = task.finished_speed or task.speed
        if speed is None:
            return Text(t("等待中"), style="progress.data.speed")
        return super().render(task)


def create_download_progress(transient: bool = True) -> Progress:
    """创建下载进度条"""
    return RainbowTaskProgress(
        TextColumn("{task.description}", justify="right"),
        RainbowBarColumn(bar_width=40),
        "[progress.percentage]{task.percentage:>3.1f}%",
        DownloadColumn(),
        WaitingSpeedColumn(),
        TimeRemainingColumn(),
        expand=True,
        transient=transient,
        console=shared_console,
    )


class ApplySpinnerColumn(SpinnerColumn):
    """只为正在运行的增量包子任务显示 spinner。"""

    def render(self, task):
        if task.fields.get("kind") == "group":
            return super().render(task)
        return Text("")


class ApplyRainbowBarColumn(ProgressColumn):
    """总任务复用下载进度条，子任务只显示状态。"""

    def __init__(self, bar_width=40):
        super().__init__()
        self.bar = RainbowBarColumn(bar_width=bar_width)

    def render(self, task):
        if task.fields.get("kind") == "overall":
            return self.bar.render(task)
        return Text("")


class ApplyPercentageColumn(ProgressColumn):
    """只为总任务显示百分比。"""

    def render(self, task):
        if task.total is None:
            return Text("")
        percentage = task.percentage or 0
        return Text(f"{percentage:>3.1f}%", style="progress.percentage")


class ApplyCountColumn(ProgressColumn):
    """只为总任务显示 (完成数/总数)。"""

    def render(self, task):
        if task.total is None:
            return Text("")
        return Text(f"({int(task.completed)}/{int(task.total)})")


def group_description(dest: Optional[str], stage: Optional[str] = None, color: str = "cyan") -> str:
    label = Path(dest).stem if dest else "unknown"
    if stage:
        return f"[{color}]{label}[/{color}] [dim]{stage}[/dim]"
    return f"[{color}]{label}[/{color}]"


class GroupActivityTracker:
    """把工作线程上报的进度事件翻译成 Rich 子任务；多个分包共用一份，避免颜色与任务号冲突。"""

    def __init__(self, progress: Progress):
        self.progress = progress
        self.events: Queue = Queue()
        self.active: Dict[str, TaskID] = {}
        self.color_map: Dict[str, int] = {}
        self.counter = 0

    def push(self, kind: str, target: Optional[str], msg: Optional[str] = None) -> None:
        self.events.put((kind, target, msg))

    def _color(self, target: str) -> str:
        return RAINBOW_COLORS[self.color_map.get(target, 0) % len(RAINBOW_COLORS)]

    def drain(self) -> None:
        while True:
            try:
                kind, target, msg = self.events.get_nowait()
            except Empty:
                return
            if kind in ("start", "status"):
                task_id = self.active.get(target)
                if task_id is None:
                    self.color_map[target] = self.counter
                    self.counter += 1
                    color = self._color(target)
                    self.active[target] = self.progress.add_task(
                        group_description(target, msg, color), total=None, kind="group"
                    )
                else:
                    self.progress.update(task_id, description=group_description(target, msg, self._color(target)))
            elif kind == "log":
                emit_progress_log(self.progress, target, msg)
            elif kind == "finish":
                task_id = self.active.pop(target, None)
                self.color_map.pop(target, None)
                if task_id is not None:
                    self.progress.remove_task(task_id)

    def close(self) -> None:
        """兜底清理仍显示的子任务，避免异常路径残留。"""
        self.drain()
        for task_id in list(self.active.values()):
            self.progress.remove_task(task_id)
        self.active.clear()
        self.color_map.clear()


def create_apply_progress() -> Progress:
    """apply 阶段的统一进度条；多个包共用同一个实例。"""
    return Progress(
        ApplySpinnerColumn("dots"),
        TextColumn("{task.description}"),
        ApplyRainbowBarColumn(bar_width=40),
        ApplyPercentageColumn(),
        ApplyCountColumn(),
        TimeElapsedColumn(),
        transient=False,
        expand=True,
        console=shared_console,
    )


def format_progress_log(level: str, msg: str) -> str:
    """纯文本形态的「时间 + 级别 + 消息」，供不支持颜色的场景使用。"""
    return f"{time.strftime('%H:%M:%S')} [{level}] {msg}"


def emit_progress_log(progress: Optional[Progress], level: str, msg: str) -> None:
    """在进度条上方输出一行带颜色的日志；无 Progress 时回退到 logging。"""
    if progress:
        render_log(progress.console, level, msg)
        return

    if level == "ERROR":
        logger.error(msg)
    elif level == "WARNING":
        logger.warning(msg)
    else:
        logger.info(msg)
