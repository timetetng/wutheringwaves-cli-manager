"""进度条：一个总任务 + 每个分包一行子任务，靠 task.fields["kind"] 区分渲染。"""

import logging
import time
from pathlib import Path
from queue import Empty, Queue
from threading import Lock
from typing import Any, Callable, Dict, Iterable, NamedTuple, Optional

from rich.errors import MarkupError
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
from rich.table import Column, Table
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


ProgressSink = Callable[[Dict[str, Any]], None]

_progress_sink: Optional[ProgressSink] = None
_progress_sink_lock = Lock()


def set_progress_sink(sink: Optional[ProgressSink]) -> None:
    """注册进度事件的接收者；None 关闭事件推送。"""
    global _progress_sink
    with _progress_sink_lock:
        _progress_sink = sink


def _progress_event(task: Task, state: str) -> Dict[str, Any]:
    description = str(task.description)
    try:
        label = Text.from_markup(description).plain
    except MarkupError:
        label = description
    return {
        "event": "progress",
        "task_id": int(task.id),
        "kind": task.fields.get("kind"),
        "label": label,
        "completed": float(task.completed or 0),
        "total": None if task.total is None else float(task.total),
        "speed": None if task.speed is None else float(task.speed),
        "state": state,
    }


class EventProgress(Progress):
    """把 add_task/update/remove_task 的生命周期转给进度事件接收者。"""

    def _emit_progress(self, task: Task, state: str) -> None:
        with _progress_sink_lock:
            sink = _progress_sink
        if sink is not None:
            sink(_progress_event(task, state))

    def _find_task(self, task_id: TaskID) -> Optional[Task]:
        return next((task for task in self.tasks if task.id == task_id), None)

    @staticmethod
    def _sink_enabled() -> bool:
        with _progress_sink_lock:
            return _progress_sink is not None

    def add_task(self, description: Any, *args: Any, **kwargs: Any) -> TaskID:
        task_id = super().add_task(description, *args, **kwargs)
        if self._sink_enabled():
            task = self._find_task(task_id)
            if task is not None:
                self._emit_progress(task, "added")
        return task_id

    def update(self, task_id: TaskID, *args: Any, **kwargs: Any) -> None:
        super().update(task_id, *args, **kwargs)
        if self._sink_enabled():
            task = self._find_task(task_id)
            if task is not None:
                self._emit_progress(task, "updated")

    def remove_task(self, task_id: TaskID) -> None:
        if self._sink_enabled():
            task = self._find_task(task_id)
            if task is not None:
                self._emit_progress(task, "removed")
        super().remove_task(task_id)


class RainbowTaskProgress(EventProgress):
    """按任务号给描述上彩虹色，与 RainbowBarColumn 的配色对齐。

    下载引擎只把文件名交给 add_task；上色放在这里，引擎就不必认识终端配色。
    """

    def add_task(self, description: Any, *args: Any, **kwargs: Any) -> TaskID:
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


KIND_DOWNLOAD_OVERALL = "download_overall"
KIND_STAGE_OVERALL = "stage_overall"
KIND_STAGE_GROUP = "stage_group"


class _TaskRenderStyle(NamedTuple):
    order: int
    bar: str
    percent: bool
    download_bytes: bool
    show_count: bool
    speed: bool
    remaining: bool
    spinner: bool


_DOWNLOAD_STYLE = _TaskRenderStyle(2, "download", True, True, False, True, True, False)
_TASK_STYLES = {
    KIND_DOWNLOAD_OVERALL: _TaskRenderStyle(0, "download", True, True, False, True, True, False),
    KIND_STAGE_OVERALL: _TaskRenderStyle(1, "stage", False, False, True, False, False, False),
    KIND_STAGE_GROUP: _TaskRenderStyle(3, "hidden", False, False, False, False, False, True),
}


def _task_style(task: Task) -> _TaskRenderStyle:
    kind = task.fields.get("kind")
    if isinstance(kind, str):
        return _TASK_STYLES.get(kind, _DOWNLOAD_STYLE)
    return _DOWNLOAD_STYLE


class DownloadTaskProgress(RainbowTaskProgress):
    """下载任务的稳定排序：总下载与预合并汇总固定在上方，动态明细在下方。"""

    def make_tasks_table(self, tasks: Iterable[Task]) -> Table:
        ordered = sorted(tasks, key=lambda task: _task_style(task).order)
        return super().make_tasks_table(ordered)


class DownloadDescriptionColumn(ProgressColumn):
    """右侧对齐描述；预合并组行在描述前紧贴 spinner。"""

    def __init__(self) -> None:
        super().__init__()
        self.spinner = SpinnerColumn("dots")

    def render(self, task: Task) -> Text:
        text = Text.from_markup(str(task.description))
        if _task_style(task).spinner:
            spinner = self.spinner.render(task)
            if isinstance(spinner, Text):
                return Text.assemble(spinner, " ", text)
        return text

    def get_table_column(self) -> Column:
        return Column(no_wrap=True, justify="right")


class StageAwareBarColumn(ProgressColumn):
    """下载任务用彩虹条，预合并汇总条用绿色，组状态行不占条。"""

    def __init__(self, bar_width: int = 40) -> None:
        super().__init__()
        self.download = RainbowBarColumn(bar_width=bar_width)
        self.stage = BarColumn(bar_width=bar_width, complete_style="green", finished_style="green")

    def render(self, task: Task) -> ProgressBar | Text:
        style = _task_style(task)
        if style.bar == "hidden":
            return Text("")
        if style.bar == "stage":
            return self.stage.render(task)
        return self.download.render(task)


class StageAwarePercentageColumn(ProgressColumn):
    """下载任务显示百分比，预合并任务不显示。"""

    def render(self, task: Task) -> Text:
        if not _task_style(task).percent or task.total is None:
            return Text("")
        return Text(f"{task.percentage or 0:>3.1f}%", style="progress.percentage")


class StageAwareDownloadColumn(DownloadColumn):
    """下载任务显示字节，预合并汇总显示已完成组数。"""

    def render(self, task: Task) -> Text:
        style = _task_style(task)
        if style.show_count:
            return Text(f"{int(task.completed)}/{int(task.total or 0)}", style="progress.percentage")
        if not style.download_bytes:
            return Text("")
        return super().render(task)


class StageAwareSpeedColumn(WaitingSpeedColumn):
    """预合并任务不显示下载速度。"""

    def render(self, task: Task) -> Text:
        if not _task_style(task).speed:
            return Text("")
        return super().render(task)


class StageAwareRemainingColumn(TimeRemainingColumn):
    """预合并任务不显示下载剩余时间。"""

    def render(self, task: Task) -> Text:
        if not _task_style(task).remaining:
            return Text("")
        return super().render(task)


def create_download_progress(transient: bool = True) -> Progress:
    """创建下载进度条"""
    return DownloadTaskProgress(
        DownloadDescriptionColumn(),
        StageAwareBarColumn(bar_width=40),
        StageAwarePercentageColumn(),
        StageAwareDownloadColumn(),
        StageAwareSpeedColumn(),
        StageAwareRemainingColumn(),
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


def _resource_label(dest: Optional[str]) -> str:
    return Path(dest).stem if dest else t("未知")


def group_description(dest: Optional[str], stage: Optional[str] = None, color: str = "cyan") -> str:
    label = _resource_label(dest)
    if stage:
        return f"[{color}]{label}[/{color}] [dim]{stage}[/dim]"
    return f"[{color}]{label}[/{color}]"


class _ActivityTracker:
    """活跃子任务的颜色分配与任务表生命周期。"""

    def __init__(self, progress: Progress) -> None:
        self.progress = progress
        self.active: Dict[Any, TaskID] = {}
        self.color_map: Dict[Any, int] = {}
        self.counter = 0

    def _color(self, key: Any) -> str:
        return RAINBOW_COLORS[self.color_map.get(key, 0) % len(RAINBOW_COLORS)]

    def _finish(self, key: Any) -> None:
        task_id = self.active.pop(key, None)
        self.color_map.pop(key, None)
        if task_id is not None:
            self.progress.remove_task(task_id)

    def close(self) -> None:
        for task_id in list(self.active.values()):
            self.progress.remove_task(task_id)
        self.active.clear()
        self.color_map.clear()


class GroupActivityTracker(_ActivityTracker):
    """把工作线程上报的进度事件翻译成 Rich 子任务；多个分包共用一份，避免颜色与任务号冲突。"""

    def __init__(self, progress: Progress) -> None:
        super().__init__(progress)
        self.events: Queue = Queue()

    def push(self, kind: str, target: Optional[str], msg: Optional[str] = None) -> None:
        self.events.put((kind, target, msg))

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
                self._finish(target)

    def close(self) -> None:
        """兜底清理仍显示的子任务，避免异常路径残留。"""
        self.drain()
        super().close()


def stage_group_description(pack: str, dest: str, status: str, color: str = "cyan") -> str:
    label = _resource_label(dest)
    name = f"[dim]{pack}/[/dim][{color}]{label}[/{color}]" if pack else f"[{color}]{label}[/{color}]"
    return f"{name} [dim]{status}[/dim]" if status else name


class StageActivityTracker(_ActivityTracker):
    """把预合并总进度与每个活跃组的实时状态画到下载进度条下方。"""

    def __init__(self, progress: Progress, total: int) -> None:
        super().__init__(progress)
        self.summary_task = progress.add_task(t("预合并补丁"), total=total, completed=0, kind=KIND_STAGE_OVERALL)

    def update_summary(self, done: int, failed: int, running: int, queued: int) -> None:
        parts = []
        if running:
            parts.append(t("合并中 {count}", count=running))
        if queued:
            parts.append(t("排队 {count}", count=queued))
        if failed:
            parts.append(t("失败 {count}", count=failed))
        description = t("预合并补丁")
        if parts:
            description += t("（{parts}）", parts=t("，").join(parts))
        self.progress.update(self.summary_task, completed=done, description=description)

    def update_group(self, key: Any, pack: str, dest: str, status: str) -> None:
        task_id = self.active.get(key)
        if task_id is None:
            self.color_map[key] = self.counter
            self.counter += 1
            task_id = self.progress.add_task(
                stage_group_description(pack, dest, status, self._color(key)),
                total=None,
                kind=KIND_STAGE_GROUP,
            )
            self.active[key] = task_id
        else:
            self.progress.update(
                task_id,
                description=stage_group_description(pack, dest, status, self._color(key)),
            )

    def finish_group(self, key: Any) -> None:
        self._finish(key)


def create_apply_progress() -> Progress:
    """apply 阶段的统一进度条；多个包共用同一个实例。"""
    return EventProgress(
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


def create_sync_progress() -> Progress:
    """同步校验阶段的总进度条。"""
    return EventProgress(
        TextColumn("[progress.description]{task.description}", justify="left"),
        BarColumn(bar_width=40),
        "[progress.percentage]{task.percentage:>3.1f}%",
        TimeRemainingColumn(),
        expand=True,
        transient=True,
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
