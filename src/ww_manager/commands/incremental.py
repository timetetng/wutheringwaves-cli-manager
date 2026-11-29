"""ww predownload / ww predownload --apply：分包增量更新的下载与应用。

增量更新的编排本体在 :mod:`ww_manager.commands.resource_updates`（新式分包计划）与
:class:`ww_manager.incremental.IncrementalManager`（老的整包差分）。这里只做
「选哪条路、失败怎么兜」：

* 有计划就按计划走，计划里的分包各自独立断点；
* 没有计划时只允许 HD 走老引擎——其它档位的差分格式还没确认，不能猜；
* 版本记录只在真的成功后写，避免把失败说成已完成。

首参是 :class:`UpdaterDeps`（定义在 `commands/resource_updates`，只列真正用到的方法），
``core.WGameManager`` 保留同名的一行委托。
"""

import logging
from typing import Optional

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.commands.resource_updates import HISTORY, ResourceUpdater, UpdaterDeps
from ww_manager.incremental import IncrementalManager

logger = logging.getLogger("WW_Manager")


def download_incremental(deps: UpdaterDeps, config_url: Optional[str] = None, force_space: bool = False) -> bool:
    """统一下载 common + 当前档位；渠道未开放的分包不会降级到 HD。"""
    return ResourceUpdater(deps).download(config_url, force_space=force_space)


def apply_incremental(deps: UpdaterDeps, force_space: bool = False) -> bool:
    """应用已固定的分包更新计划；回退下载也检查空间。"""
    updater = ResourceUpdater(deps)
    if updater.has_pending_plan():
        return updater.apply(force_space=force_space)
    if deps.current_resource_tier() != "hd":
        raise ConfigError("未找到当前档位的分包更新计划，请先运行 ww incremental")
    manager = IncrementalManager(
        deps.game_folder,
        deps.server_type,
        deps.launcher_info,
        deps.cdn_node,
        force_space=force_space,
        space_check=deps._check_download_space,
    )
    try:
        success = manager.apply_incremental()
        if success:
            version = manager.get_current_version()
            if version:
                deps._record_resource_pack("common", version)
                deps._record_resource_pack("hd", version)
        return success
    except IncrementalError as e:
        logger.error(f"增量更新应用失败: {e}")
        return False


def verify_new_version(deps: UpdaterDeps, force_space: bool = False) -> bool:
    """校验并修复已应用更新的文件，不混用其它档位索引。"""
    updater = ResourceUpdater(deps)
    if updater.has_pending_plan() or deps._managed_path(HISTORY).is_file():
        return updater.verify(force_space=force_space)
    if deps.current_resource_tier() != "hd":
        raise ConfigError("没有所选档位的分包更新记录，请使用 ww resource <tier> 全量校验")
    manager = IncrementalManager(
        deps.game_folder,
        deps.server_type,
        deps.launcher_info,
        deps.cdn_node,
        force_space=force_space,
        space_check=deps._check_download_space,
    )
    try:
        return manager.verify_new_version()
    except IncrementalError as e:
        logger.error(f"校验失败: {e}")
        return False
