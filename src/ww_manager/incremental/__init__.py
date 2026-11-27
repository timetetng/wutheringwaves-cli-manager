"""增量更新子系统：把「要下什么」和「怎么打上补丁」拆成几层。

* :mod:`~ww_manager.incremental.protocol` —— 索引协议：patchConfig 解析、URL 拼接、
  分组大小，全是纯函数，不碰网络也不读磁盘。
* :mod:`~ww_manager.incremental.appliers` —— 补丁器：原生 krpatch 与 wine+hpatchz 的
  获取与可用性检查。
* :mod:`~ww_manager.incremental.engine` —— 引擎：plan / prepare / apply / verify 流水线。
* :mod:`~ww_manager.incremental.scheduler` —— 调度：应用线程池与多包下载批。
* :mod:`~ww_manager.incremental.run` —— 一次 apply 的运行状态（`ApplyRun`）与统计
  （`ApplyStats`）。

对外只需要 ``from ww_manager.incremental import IncrementalManager``；这里的重导出
是外部唯一依赖的入口，内部模块之间不要互相从这里取名字。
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
)
from ww_manager.incremental.engine import (
    _is_diff_resource as _is_diff_resource,
)
from ww_manager.incremental.engine import (
    _resource_rel_path as _resource_rel_path,
)
from ww_manager.incremental.run import ApplyRun, ApplyStats
from ww_manager.incremental.scheduler import APPLY_MAX_WORKERS, DownloadBatch
from ww_manager.ui.progress import create_apply_progress
from ww_manager.ui.report import report_apply

__all__ = [
    "APPLY_MAX_WORKERS",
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
    "check_hpatchz_requirements",
    "check_patch_applier",
    "check_wine_available",
    "create_apply_progress",
    "find_cached_krpatch",
    "get_hpatchz_path",
    "get_krpatch_path",
    "report_apply",
]
