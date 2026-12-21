"""一次 apply 结束后的统计文案：成功/跳过数量、失败的分组与下一步命令。"""

import logging
from typing import TYPE_CHECKING

from ww_manager.base.i18n import t

if TYPE_CHECKING:  # 只用于类型标注，避免 ui 反向依赖引擎
    from ww_manager.incremental import ApplyStats

logger = logging.getLogger("WW_Manager")


def report_apply(stats: "ApplyStats") -> None:
    """整次 apply 只打印一份统计；common 与画质包合并计数。"""
    logger.info(stats.describe())
    if stats.deleted:
        logger.warning(t("已清理 {count} 个废弃补丁", count=stats.deleted))
    if stats.failed:
        logger.warning(t("失败组: {groups}", groups=stats.failed_groups))
        logger.warning(t("有 {count} 个增量包应用存在失败。请运行 'ww sync' 修复。", count=stats.failed))
        return
    logger.info(t("增量更新应用完成。建议运行 'ww sync --new' 做最终校验。"))
