"""国际服缓存策略的常量与纯决策；交互层只提供 ask 回调。"""

from dataclasses import dataclass
from typing import Callable, Optional, Tuple

CACHE_MODES: Tuple[str, ...] = ("full", "patch", "auto")
DEFAULT_CACHE_MODE = "full"


@dataclass(frozen=True)
class CacheModeDecision:
    mode: Optional[str]
    save: bool = False


def resolve_cache_mode(
    *,
    current: str,
    target: str,
    explicit: Optional[str],
    configured: Optional[str],
    interactive: bool,
    ask: Callable[[], Optional[str]],
) -> CacheModeDecision:
    """决定本次缓存策略；只做决策，不写配置。

    explicit 是本次命令的参数，只对本次生效。configured 是配置里显式写过的
    取值，没有显式取值时国际服切换才询问。save=True 表示调用方应把询问得到的
    选择写入配置。
    """
    involves_global = current != target and "global" in (current, target)
    if explicit is not None:
        return CacheModeDecision(explicit)
    if configured is not None:
        return CacheModeDecision(configured)
    if not involves_global or not interactive:
        return CacheModeDecision(DEFAULT_CACHE_MODE)
    choice = ask()
    if choice is None:
        return CacheModeDecision(None)
    return CacheModeDecision(choice, save=True)
