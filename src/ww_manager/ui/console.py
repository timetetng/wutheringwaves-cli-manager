"""共享 Console：日志和进度条写同一个终端对象，打印才不会把进度条画面打散。"""

from rich.console import Console

console = Console(highlight=False, soft_wrap=False)


def get_console() -> Console:
    return console
