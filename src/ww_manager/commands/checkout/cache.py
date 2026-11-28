"""服务器差异缓存的路径规则：<diff_cache>/<server>/<resource relative path>。"""

from pathlib import Path

from ww_manager.base.paths import resource_rel_path


def server_cache_path(diff_cache_dir: Path, server: str, dest: str) -> Path:
    return diff_cache_dir / server / resource_rel_path(dest)
