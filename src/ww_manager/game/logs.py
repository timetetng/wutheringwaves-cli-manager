"""客户端日志的加密格式：跳过前 3 字节，按字节奇偶异或解出正文。"""

import re

# 日志解密
# 文件头前 3 字节每次运行都变，无法按固定 magic 判断，只按解码后的内容判断。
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
