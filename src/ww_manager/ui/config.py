"""ww config 的输出：按表格、纯文本或 JSON 打印配置项、取值与来源。"""

from __future__ import annotations

import json
from typing import Any, List, Tuple

from rich import box
from rich.table import Table
from rich.text import Text

from ww_manager.base import appconfig
from ww_manager.base.i18n import t
from ww_manager.base.settings import SIZE, Option
from ww_manager.ui.console import console

_SOURCES = {"env": "环境变量", "config": "配置文件", "default": "默认值"}
_SOURCE_STYLES = {"env": "yellow", "config": "green", "default": "dim"}
_UNITS = ((1024**3, "G"), (1024**2, "M"), (1024, "K"))
EMPTY = "—"


def format_value(option: Option, value: Any) -> str:
    """把取值转成可读文本：布尔用 true/false，字节数用 K/M/G，空值用占位符。"""
    if isinstance(value, bool):
        return "true" if value else "false"
    if option.kind == SIZE and isinstance(value, int):
        return _format_size(value)
    if value is None or value == "":
        return EMPTY
    return str(value)


def _format_size(value: int) -> str:
    for unit, suffix in _UNITS:
        if value and value % unit == 0:
            return f"{value // unit}{suffix}"
    return str(value)


def render_rows(rows: List[Tuple[Option, Any, str]], *, output: str = "table") -> None:
    """打印配置项；output 取 table 画表格、plain 逐行制表符分隔、json 输出结构化数据。"""
    if output == "json":
        payload = {
            "config_file": str(appconfig.CONFIG_FILE),
            "items": [
                {"key": option.key, "value": value, "source": source, "description": t(option.description)}
                for option, value, source in rows
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if output == "plain":
        for option, value, source in rows:
            print(f"{option.key}\t{format_value(option, value)}\t{source}")
        return
    table = Table(
        title=t("ww 配置"),
        caption=t("配置文件: {path}", path=appconfig.CONFIG_FILE),
        box=box.ROUNDED,
        border_style="dim",
        title_style="bold",
        header_style="bold cyan",
        padding=(0, 1),
        title_justify="left",
        caption_justify="left",
        caption_style="dim",
    )
    table.add_column(t("配置项"), style="cyan", no_wrap=True)
    table.add_column(t("取值"), style="bold", no_wrap=True)
    table.add_column(t("来源"), no_wrap=True)
    table.add_column(t("说明"), overflow="fold")
    for option, value, source in rows:
        value_text = Text(format_value(option, value), style="dim" if value in (None, "") else "bold")
        source_text = Text(t(_SOURCES.get(source, source)), style=_SOURCE_STYLES.get(source, ""))
        table.add_row(option.key, value_text, source_text, t(option.description))
    console.print(table, markup=False)
