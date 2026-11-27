"""用户级设置文件（``~/.config/ww_manager/config.json``）。

存的是本工具自己的开关（例如「已提示过更新」的标记），与游戏目录无关，
所以归外设层；读写失败只记日志，不影响主流程。
"""

import json
import logging
import os
import platform
import tempfile
from pathlib import Path
from typing import Any, Dict


def get_config_dir() -> Path:
    """根据操作系统获取配置目录"""
    if platform.system() == "Windows":
        appdata = os.getenv("APPDATA")
        if appdata:
            return Path(appdata) / "ww_manager"
        return Path.home() / "AppData" / "Roaming" / "ww_manager"
    return Path.home() / ".config" / "ww_manager"


CONFIG_DIR = get_config_dir()
CONFIG_FILE = CONFIG_DIR / "config.json"


def load_app_config() -> Dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logging.getLogger("WW_Manager").warning(f"无法加载配置文件 {CONFIG_FILE}: {e}")
        return {}


def save_app_config(config: Dict[str, Any]) -> None:
    """原子替换配置文件：写临时文件再 rename，中途失败不会留下半截 JSON。

    以前的普通 ``open(..., "w")`` 一旦进程被杀（更新检查是后台线程，随时可能被
    主进程回收），用户下次启动就拿到一个读不出来的配置。
    """
    temporary = None
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=CONFIG_DIR, prefix="config.", suffix=".tmp", delete=False
        ) as f:
            temporary = Path(f.name)
            json.dump(config, f, indent=2)
        temporary.replace(CONFIG_FILE)
    except Exception as e:
        logging.getLogger("WW_Manager").error(f"无法保存配置 {CONFIG_FILE}: {e}")
        if temporary is not None:
            temporary.unlink(missing_ok=True)
