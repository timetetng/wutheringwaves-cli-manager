"""界面语言：中文原文即 msgid，英文查 en_* 文案表，缺条目回退原文。

语言由装配点在启动时按设置写入；未写入时按中文处理。t() 只做查表与
str.format 占位替换，不改动 rich 标记。
"""

from typing import Optional

from . import en_checkout, en_cli, en_commands, en_engine, en_ui

MESSAGES: dict[str, str] = {
    **en_cli.MESSAGES,
    **en_commands.MESSAGES,
    **en_checkout.MESSAGES,
    **en_ui.MESSAGES,
    **en_engine.MESSAGES,
}

DEFAULT_LANGUAGE = "zh"
LANGUAGES = ("zh", "en")

_language: Optional[str] = None


def set_language(language: str) -> None:
    """写入当前语言；非支持值回落到中文。"""
    global _language
    _language = language if language in LANGUAGES else DEFAULT_LANGUAGE


def get_language() -> str:
    """返回当前语言，未设置时为中文。"""
    return _language or DEFAULT_LANGUAGE


def t(message: str, /, **kwargs: object) -> str:
    """按当前语言取文案并填入占位符。

    message 是中文原文兼 msgid；英文表缺该条目时返回原文。占位符与
    message 不一致时回退到按原文格式化。
    """
    text = message
    if get_language() != "zh":
        text = MESSAGES.get(message, message)
    if not kwargs:
        return text
    try:
        return text.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        return message.format(**kwargs)
