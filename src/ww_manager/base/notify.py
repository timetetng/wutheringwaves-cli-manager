"""Linux 桌面通知发送与全局发送间隔限制。"""

import contextlib
import json
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Optional

from ww_manager.base import appconfig

NOTIFY_TIMEOUT = 5.0
APP_NAME = "ww-manager"
EXPIRE_MS = 5000
COOLDOWN_SECONDS = 300
COOLDOWN_FILE_NAME = "desktop_notify.json"


def _state_path() -> Path:
    return appconfig.cache_path(COOLDOWN_FILE_NAME)


def _last_sent_at() -> Optional[float]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("last_sent_at")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _record_sent(now: float) -> None:
    with contextlib.suppress(OSError):
        appconfig.atomic_write_json(_state_path(), {"last_sent_at": now})


def send_desktop_notification(title: str, body: str) -> bool:
    """用 notify-send 发送桌面通知；非 Linux、缺少工具、发送失败或距上次成功通知不足 5 分钟时返回 False。"""
    if platform.system() != "Linux":
        return False
    executable = shutil.which("notify-send")
    if not executable:
        return False
    now = time.time()
    last = _last_sent_at()
    if last is not None and 0 <= now - last < COOLDOWN_SECONDS:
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
    if result.returncode != 0:
        return False
    _record_sent(now)
    return True
