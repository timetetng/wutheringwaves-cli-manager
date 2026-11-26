"""启动器配置：渠道（官服 / B 服 / 国际服）从哪读、怎么判。

游戏原生 ``launcherDownloadConfig.json`` 的 appId 是唯一可靠的渠道标记，
所以这里只读这个文件；网络入口在 :mod:`ww_manager.config`。
"""

import json
from pathlib import Path
from typing import Optional, overload

from ww_manager.base.paths import LAUNCHER_CONFIG
from ww_manager.config import APPID_TO_SERVER


# --- 渠道判定 ---
@overload
def detect_server(game_folder: Path, default: str = "cn") -> str: ...


@overload
def detect_server(game_folder: Path, default: None = None) -> Optional[str]: ...


def detect_server(game_folder: Path, default: Optional[str] = "cn") -> Optional[str]:
    """读游戏原生配置里的 appId 判断渠道。

    读不到或不是 JSON 对象时返回 ``default``：CLI 各命令都按「未知即按官服处理」的旧行为
    继续（菜单则传 ``default=None`` 以区分「未知」和「官服」）。
    """
    try:
        data = json.loads((game_folder / LAUNCHER_CONFIG).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    return APPID_TO_SERVER.get(str(data.get("appId", "")), default)
