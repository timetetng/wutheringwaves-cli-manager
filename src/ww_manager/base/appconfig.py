"""用户级设置文件 ~/.config/ww_manager/config.json。

存本工具自身的开关，与游戏目录无关；读写失败只记日志。
"""

import json
import logging
import os
import platform
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Dict

from ww_manager.base.i18n import t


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


def cache_path(name: str) -> Path:
    """用户级缓存文件路径，跟随当前配置目录。"""
    return CONFIG_DIR / name


def atomic_write_json(path: Path, data: Any, *, indent: int = 2, ensure_ascii: bool = True) -> None:
    """原子写 JSON：同目录临时文件写完后替换目标文件。"""
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as f:
            temporary = Path(f.name)
            json.dump(data, f, indent=indent, ensure_ascii=ensure_ascii)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_app_config() -> Dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logging.getLogger("WW_Manager").warning(t("无法加载配置文件 {path}: {e}", path=CONFIG_FILE, e=e))
        return {}


# 主线程与后台版本检查都会写配置文件，读改写统一在这把锁内完成。
CONFIG_LOCK = threading.Lock()


def mutate_config(mutate: Callable[[Dict[str, Any]], None]) -> None:
    """锁内读-改-写配置文件；mutate 就地修改传入的字典。"""
    with CONFIG_LOCK:
        config = load_app_config()
        mutate(config)
        save_app_config(config)


def update_app_config(*, remove: tuple = (), **changes: Any) -> None:
    """锁内更新顶层键；remove 中的键与值为 None 的键被删除。"""

    def mutate(config: Dict[str, Any]) -> None:
        for key in remove:
            config.pop(key, None)
        for key, value in changes.items():
            if value is None:
                config.pop(key, None)
            else:
                config[key] = value

    mutate_config(mutate)


def save_app_config(config: Dict[str, Any]) -> None:
    """原子替换配置文件：写临时文件再 rename，中途失败不会留下半截 JSON。

    写入方可能被随时回收（后台版本检查线程），所以不做就地覆盖。
    """
    try:
        atomic_write_json(CONFIG_FILE, config, indent=2)
    except Exception as e:
        logging.getLogger("WW_Manager").error(t("无法保存配置 {path}: {e}", path=CONFIG_FILE, e=e))
