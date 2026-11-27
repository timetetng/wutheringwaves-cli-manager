"""异常层级：全项目唯一的异常根。

分层的目的是让 CLI 用一次 ``except WWError`` 接住所有可预期失败，同时让调用方和测试
能区分失败性质（网络 / 空间 / 配置 / 完整性 / 补丁执行）。

历史问题：``core.NetworkError`` 与 ``download.NetworkError`` 曾是同名不同基类
（前者继承 ``WWError``，后者继承 ``Exception``），导致 download 层抛出的网络错误绕过
CLI 的错误处理直接变成 traceback。现在只保留这里的定义，其它模块一律导入。
"""


class WWError(Exception):
    """可预期的失败基类：CLI 统一转成一行红字并退出。"""


class NetworkError(WWError):
    """HTTP、CDN、连接被拒等网络侧失败；换节点或重试通常有意义。"""


class DiskSpaceError(WWError):
    """目标文件系统剩余空间不足以完成本次写入；重试无意义，需要用户腾空间。"""


class DownloadSpaceError(DiskSpaceError):
    """下载器在写入前检查空间时抛出的同一类失败。

    历史上它是与 ``DiskSpaceError`` 无关的独立类，core 还要再包一层才能让调用方识别；
    现在直接继承 ``DiskSpaceError``，``except DiskSpaceError`` 能同时接住两边。
    """


class ConfigError(WWError):
    """配置、路径或状态文件错误；通常意味着用户需要先跑某个修复命令。"""


class IntegrityError(WWError):
    """文件已落盘但大小或 MD5 与官方清单不符。"""


class PatchError(WWError):
    """补丁器（krpatch / hpatchz）执行失败；多数情况下重跑可续作。"""


class IncrementalError(WWError):
    """增量更新内部错误，包括索引缺失、版本不匹配等。"""
