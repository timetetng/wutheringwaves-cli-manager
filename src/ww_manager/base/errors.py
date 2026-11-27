"""异常层级：全项目唯一的异常根。

分层的目的是让 CLI 用一次 ``except WWError`` 接住所有可预期失败，同时让调用方和测试
能区分失败性质（网络 / 空间 / 配置 / 增量）。每次加子类都要有真实的 raise 点：
曾经有 ``IntegrityError`` / ``PatchError`` 两个只声明、从不抛出的类，调用方 ``except``
它们等于永远不触发，已于第二轮评审后删除。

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


class IncrementalError(WWError):
    """增量更新内部错误，包括索引缺失、版本不匹配等。"""


def as_context(error: BaseException, message: str) -> WWError:
    """把异常换成带上下文的一句，但**保留原来的类别**。

    调用方靠类别区分失败性质（网络可重试、空间不足要腾地方、补丁器失败可续作）。
    写成 ``raise WWError(f"...: {e}") from e`` 会把子类降级成根类型，
    ``except NetworkError`` 与测试都再也抓不到它。

    重建走 ``__new__`` + ``args``，不碰子类的 ``__init__``：将来某个异常需要额外字段
    （例如 ``DiskSpaceError(required, available)``），``type(error)(message)`` 会在运行期
    抛 ``TypeError``，而 mypy 看不出这个错。这样写对任何继承 ``Exception`` 的类都成立。

    字段也要一起搬过去：类别保住了、``e.required`` 却没了，等于把「构造期炸」换成
    「使用期 AttributeError」——更难查。
    """
    if isinstance(error, WWError):
        clone = type(error).__new__(type(error))
        clone.__dict__.update(error.__dict__)
        clone.args = (message,)
        return clone
    return WWError(message)
