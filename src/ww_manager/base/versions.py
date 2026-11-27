"""版本号比较：只要数字段，够用于「有没有新版本」。"""

import re


def parse_version(version_str: str) -> tuple:
    """把 ``"2.4.2"`` 变成 ``(2, 4, 2)``；非数字字符忽略。

    只服务于「比大小」这一个用途，不做 PEP 440 语义（预发布、local 版本都不区分）。
    需要严格校验格式的地方应该用更明确的解析函数，而不是这里。
    """
    return tuple(map(int, re.findall(r"\d+", str(version_str))))
