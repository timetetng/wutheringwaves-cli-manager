"""启动器配置：渠道（官服 / B 服 / 国际服）从哪读、怎么判。

游戏原生 ``launcherDownloadConfig.json`` 的 appId 是唯一可靠的渠道标记，
所以这里只读这个文件；网络入口在 :mod:`ww_manager.config`。
"""

import json
from pathlib import Path
from typing import Any, Dict, Optional, overload

from ww_manager.base.errors import ConfigError
from ww_manager.base.paths import LAUNCHER_CONFIG
from ww_manager.config import APPID_TO_SERVER


def parse_launcher_config(game_folder: Path) -> Dict[str, Any]:
    """严格读：文件不存在返回 ``{}``，读不出来或不是 JSON 对象抛 :class:`ConfigError`。

    给「要把结论展示给人」的地方用（``ww status``）：配置坏了是安装出问题的信号，
    显示成「未知」会掩盖它。
    """
    path = game_folder / LAUNCHER_CONFIG
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"无法读取本地配置 {LAUNCHER_CONFIG}: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"本地配置不是 JSON 对象: {LAUNCHER_CONFIG}")
    return data


def read_launcher_config(game_folder: Path) -> Dict[str, Any]:
    """宽容读：任何读不出来都返回 ``{}``。

    给「只想知道渠道/版本」的调用方用（``detect_server`` 等）：读不到就退化成默认行为，
    不该让每条命令都失败。
    """
    try:
        return parse_launcher_config(game_folder)
    except ConfigError:
        return {}


def launcher_version(game_folder: Path) -> Optional[str]:
    """游戏当前版本号；读不到返回 ``None``。"""
    version = read_launcher_config(game_folder).get("version")
    return version if isinstance(version, str) and version else None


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
    return APPID_TO_SERVER.get(str(read_launcher_config(game_folder).get("appId", "")), default)
