"""``ww checkout``：服务器切换、差异缓存与增量补丁。

对外只暴露用例入口和 core 需要的接缝；实现按职责拆在：

- :mod:`.use_case`：服务器切换编排、官服/B 服差异缓存；
- :mod:`.delta`：国际服的尾部字节区间差分与完整缓存；
- :mod:`.cache`：缓存路径规则；
- :mod:`.policy`：缓存策略常量与纯决策。
"""

from ww_manager.commands.checkout.cache import server_cache_path
from ww_manager.commands.checkout.delta import checkout_delta
from ww_manager.commands.checkout.policy import CACHE_MODES, DEFAULT_CACHE_MODE, CacheModeDecision, resolve_cache_mode
from ww_manager.commands.checkout.use_case import (
    CheckoutDeps,
    _backup_src_to_cache,
    _checkout_via_cache,
    _detect_current_server,
    _download_diff_dst,
    _fetch_server_context,
    _isolate_src_only,
    _load_cache_manifest,
    _reset_diff_cache,
    _safe_md5,
    _save_cache_manifest,
    _server_cache_path,
    checkout,
    resolve_checkout_cache_mode,
)
from ww_manager.game.manifests import compute_diff_sets

__all__ = [
    "CACHE_MODES",
    "DEFAULT_CACHE_MODE",
    "CacheModeDecision",
    "CheckoutDeps",
    "_backup_src_to_cache",
    "_checkout_via_cache",
    "_detect_current_server",
    "_download_diff_dst",
    "_fetch_server_context",
    "_isolate_src_only",
    "_load_cache_manifest",
    "_reset_diff_cache",
    "_safe_md5",
    "_save_cache_manifest",
    "_server_cache_path",
    "checkout",
    "checkout_delta",
    "compute_diff_sets",
    "resolve_cache_mode",
    "resolve_checkout_cache_mode",
    "server_cache_path",
]
