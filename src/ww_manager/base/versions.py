"""版本号比较：只要数字段，够用于「有没有新版本」。"""

import re
from typing import Any, Optional

_VERSION_RE = re.compile(r"\d+(?:\.\d+)*")


def parse_version(version_str: str) -> tuple:
    """把 "2.4.2" 变成 (2, 4, 2)；非数字字符忽略。

    只服务于「比大小」这一个用途，不做 PEP 440 语义（预发布、local 版本都不区分）。
    需要严格校验格式的地方用 strict_version_tuple。
    """
    return tuple(map(int, re.findall(r"\d+", str(version_str))))


def strict_version_tuple(version: Any) -> Optional[tuple[int, ...]]:
    """点分数字版本号返回各段整数元组，否则返回 None。"""
    if not isinstance(version, str) or _VERSION_RE.fullmatch(version) is None:
        return None
    return tuple(map(int, version.split(".")))


def newer_version(current: str, latest: Any) -> Optional[str]:
    """latest 是非空字符串且高于 current 时返回它，否则返回 None。"""
    if not isinstance(latest, str) or not latest:
        return None
    return latest if parse_version(latest) > parse_version(current) else None
