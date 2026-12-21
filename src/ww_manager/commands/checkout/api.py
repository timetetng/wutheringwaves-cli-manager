"""checkout 对装配层暴露的公开接口：core 通过这些名字调用 use_case 的实现。"""

from pathlib import Path
from typing import Any, Dict, Optional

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
    _reset_stale_diff_cache,
    _safe_md5,
    _save_cache_manifest,
    checkout,
)
from ww_manager.commands.checkout.use_case import (
    _server_cache_path as _use_case_server_cache_path,
)
from ww_manager.game.manifests import compute_diff_sets


def detect_current_server(deps: CheckoutDeps) -> str:
    return _detect_current_server(deps)


def fetch_server_context(deps: CheckoutDeps, server: str, tier: Optional[str] = None) -> Dict[str, Any]:
    return _fetch_server_context(deps, server, tier)


def checkout_via_cache(
    deps: CheckoutDeps,
    src: str,
    dst: str,
    src_ctx: Dict[str, Any],
    dst_ctx: Dict[str, Any],
    *,
    force_space: bool = False,
) -> None:
    _checkout_via_cache(deps, src, dst, src_ctx, dst_ctx, force_space=force_space)


def load_cache_manifest(deps: CheckoutDeps) -> Dict[str, Any]:
    return _load_cache_manifest(deps)


def save_cache_manifest(deps: CheckoutDeps, manifest: Dict[str, Any]) -> None:
    _save_cache_manifest(deps, manifest)


def reset_diff_cache(deps: CheckoutDeps) -> None:
    _reset_diff_cache(deps)


def reset_stale_diff_cache(deps: CheckoutDeps, version: Optional[str]) -> bool:
    return _reset_stale_diff_cache(deps, version)


def server_cache_path(deps: CheckoutDeps, server: str, dest: str) -> Path:
    return _use_case_server_cache_path(deps, server, dest)


def safe_md5(deps: CheckoutDeps, path: Path) -> Optional[str]:
    return _safe_md5(deps, path)


def backup_src_to_cache(deps: CheckoutDeps, src: str, dest: str, item: Optional[Dict[str, Any]] = None) -> None:
    _backup_src_to_cache(deps, src, dest, item)


def isolate_src_only(deps: CheckoutDeps, src: str, dest: str) -> None:
    _isolate_src_only(deps, src, dest)


def download_diff_dst(
    deps: CheckoutDeps,
    dst: str,
    to_download: Any,
    dst_ctx: Dict[str, Any],
    *,
    force_space: bool = False,
) -> int:
    return _download_diff_dst(deps, dst, to_download, dst_ctx, force_space=force_space)


__all__ = [
    "CheckoutDeps",
    "backup_src_to_cache",
    "checkout",
    "checkout_via_cache",
    "compute_diff_sets",
    "detect_current_server",
    "download_diff_dst",
    "fetch_server_context",
    "isolate_src_only",
    "load_cache_manifest",
    "reset_diff_cache",
    "reset_stale_diff_cache",
    "safe_md5",
    "save_cache_manifest",
    "server_cache_path",
]
