"""增量更新子系统。

- .protocol —— 索引协议（纯函数）
- .appliers —— 补丁器获取与可用性检查
- .engine —— plan / prepare / apply / verify 流水线
- .scheduler —— 应用线程池与多包下载批
- .run —— 一次 apply 的运行状态与统计

对外入口只导出 IncrementalManager。
"""

from ww_manager.incremental.appliers import (
    HPATCHZ_FILENAME,
    HPATCHZ_REPO,
    HPATCHZ_VERSION,
    KRPATCH_BIN_NAME,
    KRPATCH_FILENAME,
    KRPATCH_RECORD,
    KRPATCH_VERSION,
    check_hpatchz_requirements,
    check_patch_applier,
    check_wine_available,
    find_cached_krpatch,
    get_hpatchz_path,
    get_krpatch_path,
)
from ww_manager.incremental.engine import (
    IncrementalManager,
    announce_migration_totals,
    verify_engines,
)
from ww_manager.incremental.engine import (
    _is_diff_resource as _is_diff_resource,
)
from ww_manager.incremental.engine import (
    _resource_rel_path as _resource_rel_path,
)
from ww_manager.incremental.run import ApplyRun, ApplyStats
from ww_manager.incremental.scheduler import DownloadBatch, apply_workers, krpatch_display_paths, log_krpatch_paths
from ww_manager.ui.progress import create_apply_progress
from ww_manager.ui.report import report_apply

__all__ = [
    # 补丁器
    "HPATCHZ_FILENAME",
    "HPATCHZ_REPO",
    "HPATCHZ_VERSION",
    "KRPATCH_BIN_NAME",
    "KRPATCH_FILENAME",
    "KRPATCH_RECORD",
    "KRPATCH_VERSION",
    "ApplyRun",
    "ApplyStats",
    "DownloadBatch",
    # 引擎
    "IncrementalManager",
    "announce_migration_totals",
    "apply_workers",
    "check_hpatchz_requirements",
    "check_patch_applier",
    "check_wine_available",
    "create_apply_progress",
    "find_cached_krpatch",
    "get_hpatchz_path",
    "get_krpatch_path",
    "krpatch_display_paths",
    "log_krpatch_paths",
    "report_apply",
    "verify_engines",
]
