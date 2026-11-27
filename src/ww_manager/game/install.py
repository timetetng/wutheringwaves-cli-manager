"""安装目录本身的规则：渠道判定、启动器配置、客户端日志解密。

这里只读本地文件，不发请求；要联网的东西在 ``game/servers.py``。
"""

import json
import re
from pathlib import Path
from typing import Optional

from ww_manager.base.paths import LAUNCHER_CONFIG
from ww_manager.config import APPID_TO_SERVER

# 日志解密
# 文件头前 3 字节每次运行都会变（实测有 00 54 50 / ef bb bf / a5 f1 f5 / 4a 1e 1a 等），
# 所以不能靠固定 magic 判断，只能按解码后的内容判断。
# 明文开头只有两种形态："Log file open, [YYYY..." 或 "[YYYY.MM.DD-..."
_LOG_HEAD = re.compile(rb"^(\xef\xbb\xbf)?(\[20\d\d\.|Log file open)")


def decrypt_client_log(data: bytes) -> bytes:
    if len(data) < 3:
        return data
    out = bytearray()
    for b in data[3:]:
        out.append(b ^ (0xA5 if b % 2 == 1 else 0xEF))
    return bytes(out)


def is_log_encrypted(data: bytes) -> bool:
    if len(data) < 3:
        return False
    if _LOG_HEAD.match(data):  # 头部已是明文
        return False
    # 否则按“跳过前 3 字节 + 奇偶异或”试解，看开头是否像日志
    return bool(_LOG_HEAD.match(decrypt_client_log(data[:64])))


# --- 渠道判定 ---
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
