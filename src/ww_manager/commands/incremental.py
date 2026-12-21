"""ww predownload / ww predownload --apply：分包增量更新的下载与应用。

编排本体在 ww_manager.commands.resource_updates（分包计划）与
ww_manager.incremental.IncrementalManager（整包差分）。这里只做分流：

- 有计划时按计划走，分包各自独立断点；
- 没有计划时仅 HD 走整包差分；
- 版本记录在成功后才写。
"""

import logging
from typing import Optional

from ww_manager.base.errors import ConfigError, IncrementalError
from ww_manager.base.i18n import t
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
        raise ConfigError(t("未找到当前档位的分包更新计划，请先运行 ww incremental"))
    manager = IncrementalManager(
        deps.game_folder,
        deps.server_type,
        deps.launcher_info,
        deps.cdn_node,
        force_space=force_space,
        space_check=deps._check_download_space,
        digest_cache=deps.md5_cache,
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
        logger.error(t("增量更新应用失败: {err}", err=e))
        return False
    finally:
        deps.md5_cache.save()


def verify_new_version(deps: UpdaterDeps, force_space: bool = False) -> bool:
    """校验并修复已应用更新的文件，不混用其它档位索引。"""
    updater = ResourceUpdater(deps)
    if updater.has_pending_plan() or deps._managed_path(HISTORY).is_file():
        return updater.verify(force_space=force_space)
    if deps.current_resource_tier() != "hd":
        raise ConfigError(t("没有所选档位的分包更新记录，请使用 ww resource <tier> 全量校验"))
    manager = IncrementalManager(
        deps.game_folder,
        deps.server_type,
        deps.launcher_info,
        deps.cdn_node,
        force_space=force_space,
        space_check=deps._check_download_space,
        digest_cache=deps.md5_cache,
    )
    try:
        return manager.verify_new_version()
    except IncrementalError as e:
        logger.error(t("校验失败: {err}", err=e))
        return False
    finally:
        deps.md5_cache.save()
