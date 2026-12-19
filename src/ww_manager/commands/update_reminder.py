"""工具自身更新提醒：命令收尾时的 Rich 面板与首次发现时的桌面通知。"""

import sys
from typing import Any, Optional

from ww_manager.base import settings
from ww_manager.base.appconfig import load_app_config
from ww_manager.base.notify import send_desktop_notification
from ww_manager.base.versions import newer_version
from ww_manager.ui.reminder import render_update_reminder, update_reminder_text

SKIP_COMMANDS = frozenset({"update", "status"})


def remind_after_command(current_version: str, command: Optional[str]) -> None:
    """交互终端下，命令结束时按缓存的最新版本渲染工具更新提醒。"""
    try:
        if not command or command in SKIP_COMMANDS:
            return
        if not settings.get("remind.incremental"):
            return
        if not sys.stderr.isatty():
            return
        latest = newer_version(current_version, load_app_config().get("latest_available_version"))
        if latest is not None:
            render_update_reminder(latest)
    except (OSError, TypeError, ValueError, KeyError):
        return


def notify_desktop_update(latest_version: str, previous_latest: Any) -> bool:
    """发现新版本时按配置发送一次桌面通知，同一版本不重复发送。"""
    try:
        if previous_latest == latest_version:
            return False
        if not settings.get("remind.incremental") or not settings.get("remind.desktop"):
            return False
        title, body = update_reminder_text(latest_version)
        return send_desktop_notification(title, body)
    except (OSError, TypeError, ValueError):
        return False
