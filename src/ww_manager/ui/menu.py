"""通用 CLI 单选菜单；业务逻辑、数据获取和操作由调用方负责。

外观交给 rich 的 Panel/Table，键盘与重绘仍由 prompt_toolkit 负责：rich 没有
可交互菜单组件，所以把 rich 渲染出的 ANSI 结果交给 prompt_toolkit 当静态文本，
每次按键重新渲染一帧。
"""

from dataclasses import dataclass, replace
from io import StringIO
from typing import Optional, Sequence

from prompt_toolkit.application import Application, get_app
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.input import Input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import Output
from prompt_toolkit.styles import Style
from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from ww_manager.base.i18n import t

POINTER = "▸"
DEFAULT_WIDTH = 80


@dataclass(frozen=True)
class MenuOption:
    """key 用于业务识别；blocked_reason 非空时允许浏览但拒绝确认。

    description_style 是 rich 风格串，例如 green bold。
    """

    key: str
    label: str
    description: str = ""
    details: str = ""
    blocked_reason: Optional[str] = None
    description_style: str = ""
    action: str = "select"


@dataclass(frozen=True)
class MenuShortcut:
    """附加动作只返回标识和高亮项，不在菜单内部执行副作用。

    key 里的多个键名用空格分隔（"left backspace"）；display 是给底部提示看的
    写法，留空时直接显示 key。
    """

    key: str
    label: str
    action: str
    display: str = ""

    def bind_keys(self) -> tuple:
        return tuple(self.key.split())


def screen_width() -> int:
    """当前终端列数；rich 需要固定宽度才能算好折行与列宽。"""
    try:
        return max(get_app().output.get_size().columns, 20)
    except (RuntimeError, AttributeError):
        return DEFAULT_WIDTH


def render_to_fragments(renderable, width: int) -> StyleAndTextTuples:
    """把 rich 可渲染对象转成 prompt_toolkit 片段，样式靠 ANSI 码传递。"""
    buffer = StringIO()
    console = Console(
        file=buffer,
        width=width,
        force_terminal=True,
        color_system="standard",
        highlight=False,
        legacy_windows=False,
    )
    console.print(renderable)
    return to_formatted_text(ANSI(buffer.getvalue()))


def footer_text(shortcuts: Sequence[MenuShortcut]) -> str:
    """底部按键提示：导航键在前，调用方提供的快捷键居中，Esc 最后。"""
    parts = [t("↑/↓ 选择"), t("回车 确认高亮项")]
    parts.extend(f"{shortcut.display or shortcut.key} {shortcut.label}" for shortcut in shortcuts)
    parts.append(t("Esc 取消"))
    return "  ".join(parts)


def build_menu_panel(
    options: Sequence[MenuOption],
    focused: int,
    *,
    title: str,
    subtitle: str,
    current_key: Optional[str],
    current_label: str,
    shortcuts: Sequence[MenuShortcut],
    message: str,
) -> Panel:
    """一帧菜单：三列网格（指针 / 标签与明细 / 描述），外面套圆角面板。"""
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    table.add_column(overflow="fold")
    for index, item in enumerate(options):
        active = index == focused
        pointer = Text(POINTER if active else " ", style="bold cyan")
        label = Text()
        label.append(item.label, style="bold cyan" if active else "")
        if item.key == current_key:
            label.append(f"  [{current_label}]", style="dim")
        if item.details:
            # 明细另起一行且不继承标签色，长路径折行时保持可读。
            label.append(f"\n{item.details}", style="dim")
        table.add_row(pointer, label, Text(item.description, style=item.description_style))
    rows: list = [table]
    if subtitle:
        rows.append(Text(""))
        rows.append(Text(subtitle, style="dim"))
    if message:
        rows.append(Text(""))
        rows.append(Text(message, style="yellow"))
    return Panel(
        Group(*rows),
        title=Text(title, style="bold cyan"),
        subtitle=Text(footer_text(shortcuts), style="dim"),
        title_align="left",
        subtitle_align="left",
        border_style="cyan",
        box=box.ROUNDED,
        padding=(0, 1),
        expand=True,
    )


def build_selection_menu(
    options: Sequence[MenuOption],
    current_key: Optional[str] = None,
    *,
    title: Optional[str] = None,
    subtitle: str = "",
    current_label: Optional[str] = None,
    initial_key: Optional[str] = None,
    shortcuts: Sequence[MenuShortcut] = (),
    input: Optional[Input] = None,
    output: Optional[Output] = None,
) -> Application[Optional[MenuOption]]:
    """返回可运行的菜单应用；.run() 返回选项，取消则返回 None。

    ↑/↓ 移动高亮、回车确认高亮项；Esc/Ctrl-C 取消。
    本组件不联网、不读写配置、不执行所选操作。
    调用方可传入 Input/Output 测试键盘交互，无需真实终端。
    """
    if not options:
        raise ValueError(t("选项列表不能为空"))
    title = t("请选择") if title is None else title
    current_label = t("当前默认") if current_label is None else current_label
    items = tuple(options)
    if len({item.key for item in items}) != len(items):
        raise ValueError(t("选项 key 不能重复"))
    reserved = {"up", "down", "enter", "escape", "c-c"}
    shortcut_keys = [key for shortcut in shortcuts for key in shortcut.bind_keys()]
    if len(set(shortcut_keys)) != len(shortcut_keys) or any(key in reserved for key in shortcut_keys):
        raise ValueError(t("快捷键不能重复，也不能覆盖导航键"))
    focus_key = initial_key if initial_key is not None else current_key
    focused = next((i for i, item in enumerate(items) if item.key == focus_key), 0)
    message = ""
    keys = KeyBindings()

    def render() -> StyleAndTextTuples:
        panel = build_menu_panel(
            items,
            focused,
            title=title,
            subtitle=subtitle,
            current_key=current_key,
            current_label=current_label,
            shortcuts=shortcuts,
            message=message,
        )
        return render_to_fragments(panel, screen_width())

    @keys.add("up")
    def move_up(event: KeyPressEvent) -> None:
        nonlocal focused, message
        focused = (focused - 1) % len(items)
        message = ""

    @keys.add("down")
    def move_down(event: KeyPressEvent) -> None:
        nonlocal focused, message
        focused = (focused + 1) % len(items)
        message = ""

    @keys.add("enter")
    def confirm(event: KeyPressEvent) -> None:
        nonlocal message
        item = items[focused]
        if item.blocked_reason:
            message = t("无法确认：{reason}。请选择其它项或按 Esc 取消。", reason=item.blocked_reason)
            return
        event.app.exit(result=item)

    def bind_shortcut(shortcut: MenuShortcut) -> None:
        def invoke(event: KeyPressEvent) -> None:
            # 空间不足等限制只针对回车操作，不妨碍移除已占空间的资源。
            event.app.exit(result=replace(items[focused], action=shortcut.action))

        for key in shortcut.bind_keys():
            keys.add(key)(invoke)

    for shortcut in shortcuts:
        bind_shortcut(shortcut)

    @keys.add("escape")
    @keys.add("c-c")
    def cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    return Application(
        layout=Layout(Window(FormattedTextControl(render), always_hide_cursor=True)),
        key_bindings=keys,
        style=Style.from_dict({"panel": "", "hint": "ansibrightblack"}),
        full_screen=False,
        erase_when_done=True,
        input=input,
        output=output,
    )
