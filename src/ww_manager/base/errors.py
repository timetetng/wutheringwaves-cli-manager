"""异常层级：WWError 是可预期失败的基类，CLI 统一捕获它。

子类用于区分失败性质（网络 / 空间 / 配置 / 增量），每个子类都应有实际的 raise 点。
官方清单异常的通用提示也在本模块。
"""

from ww_manager.base.i18n import t

ISSUE_URL = "https://github.com/timetetng/wutheringwaves-cli-manager/issues"


class WWError(Exception):
    """可预期的失败基类：CLI 统一转成一行红字并退出。"""


class CodedError(WWError):
    """带稳定错误码的可预期失败；协议层原样透传 code 与 message。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class NetworkError(WWError):
    """HTTP、CDN、连接被拒等网络侧失败；换节点或重试通常有意义。"""


class DownloadStalled(NetworkError):
    """连接未断开但长时间没有有效数据；重开连接通常能恢复，重试无效应考虑对端限速。"""


class DiskSpaceError(WWError):
    """目标文件系统剩余空间不足以完成本次写入；重试无意义，需要用户腾空间。"""


class DownloadSpaceError(DiskSpaceError):
    """下载器写入前检查空间不足；except DiskSpaceError 可同时接住两者。"""


class ConfigError(WWError):
    """配置、路径或状态文件错误；通常意味着用户需要先跑某个修复命令。"""


class IncrementalError(WWError):
    """增量更新内部错误，包括索引缺失、版本不匹配等。"""


def official_manifest_hint() -> str:
    """官方资源清单出现未适配路径或格式时的原因与处理建议。"""
    return t(
        "\n原因：官方资源清单包含当前工具未适配的路径或格式，常见于官方更新了资源目录结构。"
        "\n解决办法：请先升级 ww-manager 后重试；若已是最新版，请携带完整错误信息到 GitHub 提交 issue: {url}",
        url=ISSUE_URL,
    )


def as_context(error: BaseException, message: str) -> WWError:
    """把异常换成带上下文的一句，保留原类别与 __dict__ 字段。

    重建走 type(error).__new__ + args，不调用子类的 __init__：带额外字段的
    异常（如 DiskSpaceError）用 type(error)(message) 会在运行期抛 TypeError。
    """
    if isinstance(error, WWError):
        clone = type(error).__new__(type(error))
        clone.__dict__.update(error.__dict__)
        clone.args = (message,)
        return clone
    return WWError(message)
