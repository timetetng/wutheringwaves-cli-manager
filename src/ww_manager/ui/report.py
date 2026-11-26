"""一次 apply 结束后的统计文案。

`ApplyStats` 本身留在增量引擎里（它数的是业务结果），这里只负责把它翻译成人话：
成功多少、跳过多少、失败的是哪几个组，以及下一步该跑什么命令。
"""

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 只用于类型标注，避免 ui 反向依赖引擎
    from ww_manager.incremental import ApplyStats

logger = logging.getLogger("WW_Manager")


def report_apply(stats: "ApplyStats") -> None:
    """整次 apply 只打印一份统计；common 与画质包合并计数。"""
    logger.info(stats.describe())
    if stats.failed:
        logger.warning(f"失败组: {stats.failed_groups}")
        logger.warning(f"有 {stats.failed} 个增量包应用存在失败。请运行 'ww sync' 修复。")
        return
    logger.info("增量更新应用完成。建议运行 'ww sync --new' 做最终校验。")
