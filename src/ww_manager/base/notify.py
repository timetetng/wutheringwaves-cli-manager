"""Linux 桌面通知发送。"""

import platform
import shutil
import subprocess

NOTIFY_TIMEOUT = 5.0
APP_NAME = "ww-manager"
EXPIRE_MS = 5000


def send_desktop_notification(title: str, body: str) -> bool:
    """用 notify-send 发送桌面通知；非 Linux、缺少工具或发送失败时返回 False。"""
    if platform.system() != "Linux":
        return False
    executable = shutil.which("notify-send")
    if not executable:
        return False
    try:
        result = subprocess.run(
            [
                executable,
                f"--app-name={APP_NAME}",
                f"--expire-time={EXPIRE_MS}",
                title,
                body,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=NOTIFY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0
