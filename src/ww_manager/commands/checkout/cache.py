"""服务器差异缓存的路径规则。

官服/B 服的完整文件缓存和国际服的完整缓存共用同一命名空间：
``<diff_cache>/<server>/<resource relative path>``。
两边都从这里取路径，避免各自拼一套后布局漂移。
"""

from pathlib import Path

from ww_manager.base.paths import resource_rel_path


def server_cache_path(diff_cache_dir: Path, server: str, dest: str) -> Path:
    return diff_cache_dir / server / resource_rel_path(dest)
