"""服务器差异缓存的路径规则与清单版本判定。"""

from pathlib import Path
from typing import Any, Optional, Tuple

from ww_manager.base.paths import resource_rel_path
from ww_manager.config import parse_major_minor


def server_cache_path(diff_cache_dir: Path, server: str, dest: str) -> Path:
    return diff_cache_dir / server / resource_rel_path(dest)


def parse_cache_major(version: Any) -> Optional[Tuple[int, int]]:
    """把版本字符串解析成 (major, minor)，不可解析时返回 None。"""
    if not isinstance(version, str):
        return None
    major = parse_major_minor(version)
    if major is None:
        return None
    return (int(major[0]), int(major[1]))


def cache_major_minor(manifest: Any) -> Optional[Tuple[int, int]]:
    """读取缓存清单记录的 (major, minor)，缺字段或类型不对返回 None。"""
    cached = manifest.get("major_minor") if isinstance(manifest, dict) else None
    if not isinstance(cached, (list, tuple)) or len(cached) != 2:
        return None
    if not all(isinstance(part, int) and not isinstance(part, bool) for part in cached):
        return None
    return (int(cached[0]), int(cached[1]))


def cache_major_change(manifest: Any, version: Any) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """版本 major.minor 与缓存清单记录不一致时返回 (旧, 新)，无法判断时返回 None。"""
    new = parse_cache_major(version)
    old = cache_major_minor(manifest)
    if new is None or old is None:
        return None
    return None if old == new else (old, new)
