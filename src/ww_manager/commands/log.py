"""`ww log`：从客户端日志里抠出抽卡记录链接。

日志可能是明文也可能是加密的（加密格式见 :mod:`ww_manager.game.logs`），
两种都在这里处理；拿不到链接不算错误——用户只是还没在游戏中打开抽卡记录。
"""

import logging
import re
from pathlib import Path
from typing import Optional

from ww_manager.game.logs import decrypt_client_log, is_log_encrypted

logger = logging.getLogger("WW_Manager")

GACHA_MARKER = "aki-gm-resources.aki-game.com/aki/gacha/index.html"
URL_PATTERN = re.compile(r'https?://[^"]+')


def client_log_path(game_path: Path) -> Path:
    """客户端日志的位置；固定路径，不随服务器变化。"""
    return game_path / "Client/Saved/Logs/Client.log"


def gacha_url(log_file: Path) -> Optional[str]:
    """在客户端日志里找最后一条抽卡记录链接；找不到返回 None。

    不抛异常：解密失败、解码垃圾都只当作「没找到」，由调用方决定提示什么。
    「日志文件不存在」是另一回事，交给调用方先判断，好给不同的提示。
    """
    try:
        data = log_file.read_bytes()
        if is_log_encrypted(data):
            data = decrypt_client_log(data)
        content = data.decode("utf-8", errors="ignore")
    except Exception as e:  # 解密/IO 失败都不值得中断命令
        logger.error(e)
        return None

    for line in content.split("\n"):
        if GACHA_MARKER in line:
            match = URL_PATTERN.search(line)
            if match:
                return match.group(0)
    return None
