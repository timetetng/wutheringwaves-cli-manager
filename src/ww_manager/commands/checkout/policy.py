"""国际服缓存策略的常量与纯决策。

不依赖 typer、manager 或具体菜单；交互层只提供 ``ask`` 回调。
"""

from dataclasses import dataclass
from typing import Callable, Optional, Tuple

CACHE_MODES: Tuple[str, ...] = ("full", "patch", "auto")
DEFAULT_CACHE_MODE = "auto"


@dataclass(frozen=True)
class CacheModeDecision:
    mode: Optional[str]
    save: bool
    explicit_ignored: bool = False


def resolve_cache_mode(
    *,
    current: str,
    target: str,
    explicit: Optional[str],
    saved: Optional[str],
    interactive: bool,
    ask: Callable[[], Optional[str]],
) -> CacheModeDecision:
    """决定本次缓存策略；只做决策，不写配置。

    ``save=True`` 表示调用方应把选择写入默认。非国际服切换上的显式参数只对
    本次生效，不写默认。
    """
    involves_global = current != target and "global" in (current, target)
    if explicit is not None:
        return CacheModeDecision(explicit, save=involves_global, explicit_ignored=not involves_global)
    if saved is not None:
        return CacheModeDecision(saved, save=False)
    if not involves_global or not interactive:
        return CacheModeDecision(DEFAULT_CACHE_MODE, save=False)
    choice = ask()
    if choice is None:
        return CacheModeDecision(None, save=False)
    return CacheModeDecision(choice, save=True)
