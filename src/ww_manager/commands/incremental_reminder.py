"""增量包提醒：本地缓存、后台刷新与可选的 Linux 桌面通知。"""

import contextlib
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from ww_manager.base import appconfig, settings
from ww_manager.base.errors import ConfigError, NetworkError, WWError
from ww_manager.base.fs import Workspace
from ww_manager.base.http import request_json
from ww_manager.base.i18n import set_language, t
from ww_manager.base.notify import send_desktop_notification
from ww_manager.base.paths import LAUNCHER_CONFIG, PACK_PLAN
from ww_manager.config import resource_config_urls
from ww_manager.game.launcher import detect_server
from ww_manager.game.official import select_incremental_bundle
from ww_manager.game.resource_state import current_resource_tier, resource_pack_version
from ww_manager.game.servers import is_valid_bundle_config
from ww_manager.ui.reminder import incremental_reminder_text, render_incremental_reminder

CACHE_FILE_NAME = "incremental_reminder.json"
CHECK_TTL = 30 * 60
RETRY_COOLDOWN = 5 * 60
NETWORK_TIMEOUT = 5.0
SKIP_COMMANDS = frozenset({"predownload", "incremental"})


@dataclass(frozen=True)
class ReminderContext:
    """一次提醒判断使用的本地状态。"""

    game_folder: Path
    server: str
    tier: str
    common_version: str
    tier_version: str

    @property
    def key(self) -> str:
        return "|".join((str(self.game_folder), self.server, self.tier, self.common_version, self.tier_version))


class LocalGameView:
    """只读游戏目录状态，不创建管理器也不触发迁移。"""

    def __init__(self, game_folder: Path, server_type: str):
        self.game_folder = Path(game_folder).resolve()
        self.server_type = server_type
        self.workspace = Workspace(self.game_folder)

    def _managed_path(self, relative: str) -> Path:
        return self.workspace.path(relative)

    def _read_local_config(self) -> Dict[str, Any]:
        try:
            data = self.workspace.read_json(LAUNCHER_CONFIG) or {}
        except ConfigError:
            return {}
        if not isinstance(data, dict) or not isinstance(data.get("bundles", {}), dict):
            return {}
        return data


def build_context(game_folder: Path, server: Optional[str] = None) -> Optional[ReminderContext]:
    """从本地状态构建提醒上下文；状态不完整时返回 None。"""
    root = Path(game_folder)
    if not root.is_dir():
        return None
    try:
        server_key = server if server is not None else detect_server(root)
        view = LocalGameView(root, server_key)
        tier = current_resource_tier(view)
        common_version = resource_pack_version(view, "common")
        tier_version = resource_pack_version(view, tier)
    except (WWError, OSError, ValueError, TypeError, KeyError):
        return None
    if not common_version or not tier_version:
        return None
    return ReminderContext(root.resolve(), server_key, tier, common_version, tier_version)


def _cache_file() -> Path:
    return appconfig.cache_path(CACHE_FILE_NAME)


def _load_cache(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    entries = data.get("entries") if isinstance(data, dict) else None
    return {"version": 1, "entries": entries if isinstance(entries, dict) else {}}


def _save_cache(path: Path, cache: Dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        appconfig.atomic_write_json(path, cache, indent=2, ensure_ascii=False)


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _is_fresh(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    checked = _number(entry.get("checked_at"))
    return checked is not None and now - checked < CHECK_TTL


def _recent_attempt(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    attempted = _number(entry.get("attempted_at"))
    return attempted is not None and now - attempted < RETRY_COOLDOWN


def _has_pending_plan(context: ReminderContext) -> bool:
    try:
        return LocalGameView(context.game_folder, context.server)._managed_path(PACK_PLAN).is_file()
    except ConfigError:
        return False


def _spawn_worker(context: ReminderContext) -> None:
    args = [
        sys.executable,
        "-m",
        "ww_manager.commands.incremental_reminder",
        "refresh",
        str(context.game_folder),
        context.server,
    ]
    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
            subprocess, "DETACHED_PROCESS", 0
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)


def remind_after_command(game_folder: Optional[Path], command: Optional[str]) -> None:
    """命令收尾时读取缓存并提醒；缓存过期则启动后台刷新，不等待网络。"""
    try:
        if not command or command in SKIP_COMMANDS:
            return
        if not game_folder or not settings.get("remind.incremental"):
            return
        if not sys.stderr.isatty():
            return
        context = build_context(game_folder)
        if context is None or _has_pending_plan(context):
            return
        path = _cache_file()
        cache = _load_cache(path)
        entries = cache["entries"]
        entry = entries.get(context.key)
        now = time.time()
        if _is_fresh(entry, now):
            if isinstance(entry, dict) and entry.get("available") is True:
                version = entry.get("target_version")
                render_incremental_reminder(version if isinstance(version, str) else "")
            return
        if _recent_attempt(entry, now):
            return
        updated = dict(entry) if isinstance(entry, dict) else {}
        updated["attempted_at"] = now
        entries[context.key] = updated
        _save_cache(path, cache)
        _spawn_worker(context)
    except (WWError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return


def _fetch_bundle_config(server: str) -> Dict[str, Any]:
    for url in resource_config_urls(server):
        data = request_json(url, timeout=NETWORK_TIMEOUT, retries=1, log_errors=False)
        if is_valid_bundle_config(data):
            return data
    raise NetworkError(t("无法获取有效的官方画质配置，请检查网络或更新工具后重试"))


def _selected_bundle(selected: Any) -> tuple[Dict[str, Any], bool]:
    bundle, is_predownload, _names = selected
    raw_packs = bundle.get("resourcePacks") if isinstance(bundle, dict) else {}
    return (raw_packs if isinstance(raw_packs, dict) else {}), bool(is_predownload)


def _availability_signature(context: ReminderContext, selected: Any) -> str:
    packs, is_predownload = _selected_bundle(selected)
    raw_common = packs.get("common")
    raw_tier = packs.get(context.tier)
    common: Dict[str, Any] = raw_common if isinstance(raw_common, dict) else {}
    tier: Dict[str, Any] = raw_tier if isinstance(raw_tier, dict) else {}
    return "|".join(
        (
            context.server,
            context.tier,
            f"{context.common_version}->{common.get('version', '')}",
            f"{context.tier_version}->{tier.get('version', '')}",
            "predownload" if is_predownload else "formal",
        )
    )


def _target_version(selected: Any) -> str:
    packs, _is_predownload = _selected_bundle(selected)
    for name in ("common", *[key for key in packs if key != "common"]):
        config = packs.get(name)
        if isinstance(config, dict):
            version = config.get("version")
            if isinstance(version, str) and version:
                return version
    return ""


def refresh_and_notify(game_folder: Path, server: Optional[str] = None) -> None:
    """后台刷新可下载状态，并在首次发现时发送可选的桌面通知。"""
    set_language(settings.get("lang"))
    context = build_context(game_folder, server)
    if context is None:
        return
    path = _cache_file()
    cache = _load_cache(path)
    entries = cache["entries"]
    entry = entries.get(context.key)
    updated = dict(entry) if isinstance(entry, dict) else {}
    now = time.time()
    try:
        bundle = _fetch_bundle_config(context.server)
        versions: Dict[str, Optional[str]] = {
            "common": context.common_version,
            context.tier: context.tier_version,
        }
        selected = select_incremental_bundle(bundle, versions, context.tier)
        available = selected is not None
        signature = _availability_signature(context, selected) if selected is not None else ""
    except (WWError, OSError, ValueError, TypeError, KeyError):
        updated["attempted_at"] = now
        entries[context.key] = updated
        _save_cache(path, cache)
        return

    target_version = _target_version(selected) if selected is not None else ""
    updated["checked_at"] = now
    updated["attempted_at"] = now
    updated["available"] = available
    updated["signature"] = signature
    updated["target_version"] = target_version
    if not available:
        updated.pop("notified_signature", None)
    else:
        should_notify = settings.get("remind.desktop") and updated.get("notified_signature") != signature
        if should_notify:
            title, body = incremental_reminder_text(target_version)
            if send_desktop_notification(title, body):
                updated["notified_signature"] = signature
    entries[context.key] = updated
    _save_cache(path, cache)


def _main(argv: list[str]) -> None:
    if len(argv) >= 4 and argv[1] == "refresh":
        refresh_and_notify(Path(argv[2]), argv[3])


if __name__ == "__main__":
    with contextlib.suppress(WWError, OSError, ValueError, TypeError, KeyError):
        _main(sys.argv)
