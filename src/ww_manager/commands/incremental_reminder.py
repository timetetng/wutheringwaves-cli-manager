"""增量包提醒：本地缓存、后台刷新与可选的 Linux 桌面通知。"""

import contextlib
import json
import os
import re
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
from ww_manager.game import schedule
from ww_manager.game.launcher import detect_server
from ww_manager.game.official import select_incremental_bundle
from ww_manager.game.resource_state import current_resource_tier, resource_pack_version
from ww_manager.game.servers import is_valid_bundle_config
from ww_manager.ui.reminder import incremental_reminder_text, render_incremental_reminder

CACHE_FILE_NAME = "incremental_reminder.json"
SCHEDULE_CACHE_FILE_NAME = "incremental_schedule.json"
CHECK_TTL = 30 * 60
RETRY_COOLDOWN = 5 * 60
CALENDAR_RETRY_COOLDOWN = 24 * 60 * 60
NOTICE_RETRY_COOLDOWN = 6 * 60 * 60
NETWORK_TIMEOUT = 5.0
MAX_NOTICE_CANDIDATES = 2
SKIP_COMMANDS = frozenset({"predownload", "incremental"})
APPLY_POLICY_IMMEDIATE = "immediate"
APPLY_POLICY_WAIT = "wait_until_maintenance"
APPLY_POLICY_NONE = "none"
RELEASE_KIND_UNKNOWN = "unknown"
CALENDAR_URLS = (
    "https://ww1.loping151.top/XutheringWavesUID/resource/calendar/versions.json",
    "https://ww2.loping151.top/XutheringWavesUID/resource/calendar/versions.json",
    "https://ww3.loping151.cn/XutheringWavesUID/resource/calendar/versions.json",
    "https://cnb.cool/loping151/XutheringWavesUID-Resources/-/git/raw/main/XutheringWavesUID/resource/calendar/versions.json",
)
ARTICLE_MENU_URL = "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/ArticleMenu.json"
ARTICLE_DETAIL_URL = (
    "https://media-cdn-mingchao.kurogame.com/akiwebsite/website2.0/json/G152/zh/article/{article_id}.json"
)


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


def _schedule_cache_file() -> Path:
    return appconfig.cache_path(SCHEDULE_CACHE_FILE_NAME)


def _load_schedule_cache(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    raw_calendar = data.get("calendar") if isinstance(data, dict) else None
    calendar = raw_calendar if isinstance(raw_calendar, dict) else {}
    raw_versions = calendar.get("versions")
    versions = raw_versions if isinstance(raw_versions, dict) else {}
    raw_notice = data.get("notice") if isinstance(data, dict) else None
    notice = dict(raw_notice) if isinstance(raw_notice, dict) else {}
    normalized = {
        "last_attempt_at": schedule.parse_number(calendar.get("last_attempt_at")) or 0.0,
        "versions": versions,
    }
    pending_version = calendar.get("pending_version")
    if isinstance(pending_version, str):
        normalized_pending = schedule.normalize_version(pending_version)
        if normalized_pending is not None:
            normalized["pending_version"] = normalized_pending
    return {"calendar": normalized, "notice": notice}


def _calendar_windows(cache: Dict[str, Any]) -> Dict[str, schedule.VersionWindow]:
    return schedule.parse_calendar_cache(cache["calendar"].get("versions"))


def _calendar_retry_due(cache: Dict[str, Any], now: float) -> bool:
    last = schedule.parse_number(cache["calendar"].get("last_attempt_at"))
    return last is None or now - last >= CALENDAR_RETRY_COOLDOWN


def _notice_retry_due(notice: Any, now: float) -> bool:
    if not isinstance(notice, dict):
        return True
    last = schedule.parse_number(notice.get("last_attempt_at"))
    return last is None or now - last >= NOTICE_RETRY_COOLDOWN


def _mark_notice_attempt(cache: Dict[str, Any], now: float) -> None:
    raw = cache.get("notice")
    notice = dict(raw) if isinstance(raw, dict) else {}
    notice["last_attempt_at"] = now
    cache["notice"] = notice


def classify_release_kind(current: Optional[str], target: Optional[str]) -> str:
    """按数字版本号把更新分成 patch、minor、major；无法判断时返回 unknown。"""
    if not isinstance(current, str) or not isinstance(target, str):
        return RELEASE_KIND_UNKNOWN
    current_text = current.strip()
    target_text = target.strip()
    if not re.fullmatch(r"\d+(?:\.\d+)*", current_text) or not re.fullmatch(r"\d+(?:\.\d+)*", target_text):
        return RELEASE_KIND_UNKNOWN
    left = tuple(int(part) for part in current_text.split("."))
    right = tuple(int(part) for part in target_text.split("."))
    width = max(3, len(left), len(right))
    padded_left = left + (0,) * (width - len(left))
    padded_right = right + (0,) * (width - len(right))
    if padded_right <= padded_left:
        return RELEASE_KIND_UNKNOWN
    if padded_right[0] != padded_left[0]:
        return "major"
    if padded_right[1] != padded_left[1]:
        return "minor"
    return "patch"


def update_apply_policy(predownload: bool, maintenance_end: Optional[float], now: Optional[float] = None) -> str:
    """返回更新处理策略：正式更新或维护已结束可立即应用，否则等待维护结束。"""
    if not predownload:
        return APPLY_POLICY_IMMEDIATE
    current = time.time() if now is None else now
    if maintenance_end is not None and current >= maintenance_end:
        return APPLY_POLICY_IMMEDIATE
    return APPLY_POLICY_WAIT


def _predownload_time(notice: Optional[schedule.Notice]) -> Optional[float]:
    return None if notice is None else notice.predownload_at


def _predownload_pending(notice: Optional[schedule.Notice], now: float) -> bool:
    predownload_at = _predownload_time(notice)
    return predownload_at is not None and now < predownload_at


def _detection_allowed(window: Optional[schedule.VersionWindow], notice: Optional[schedule.Notice], now: float) -> bool:
    if window is None:
        return True
    if not schedule.in_detection_window(window, now, notice):
        return False
    return not _predownload_pending(notice, now)


def _schedule_hint_from_cache(
    schedule_cache: Dict[str, Any], context: ReminderContext
) -> Optional[schedule.ScheduleHint]:
    windows = _calendar_windows(schedule_cache)
    notice = schedule.parse_notice(schedule_cache.get("notice"), context.common_version)
    if notice is not None:
        return schedule.ScheduleHint.from_notice(notice)
    window = schedule.calendar_window(windows, context.common_version)
    if window is None:
        return None
    return schedule.ScheduleHint(
        schedule.next_calendar_version(windows, context.common_version) or "",
        window.end,
        None,
        None,
    )


def load_schedule_hint(game_folder: Path, server: Optional[str] = None) -> Optional[schedule.ScheduleHint]:
    """只读本地日程缓存，返回当前版本的下一版本日程；没有可用缓存返回 None。"""
    context = build_context(game_folder, server)
    if context is None:
        return None
    return _schedule_hint_from_cache(_load_schedule_cache(_schedule_cache_file()), context)


def schedule_time_text(timestamp: float) -> str:
    """把时间戳格式化为带 UTC+8 标记的展示文本。"""
    return t("{time}（UTC+8）", time=schedule.format_beijing_time(timestamp))


def schedule_target_text(hint: Optional[schedule.ScheduleHint]) -> str:
    """返回日程中的目标版本文本；未知时返回空串。"""
    if hint is None:
        return ""
    return hint.target_version


def schedule_predownload_text(hint: Optional[schedule.ScheduleHint]) -> str:
    """返回预下载时间文本；公告确认未开启时返回未开启，日历推断时返回空串。"""
    if hint is None:
        return ""
    if hint.predownload_at is None:
        return t("未开启") if hint.predownload_known else ""
    return schedule_time_text(hint.predownload_at)


def schedule_maintenance_text(hint: Optional[schedule.ScheduleHint]) -> str:
    """返回日程中的维护时间文本；无日程时返回空串。"""
    if hint is None:
        return ""
    if hint.maintenance_end is not None:
        text = schedule.format_beijing_range(hint.maintenance_start, hint.maintenance_end)
        return t("{time}（UTC+8）", time=text)
    return schedule_time_text(hint.maintenance_start)


def schedule_hint_fields(hint: Optional[schedule.ScheduleHint]) -> list[tuple[str, str]]:
    """返回可展示的日程字段 (target/predownload/maintenance, 值)，跳过获取不到的字段。"""
    if hint is None:
        return []
    fields = []
    target = schedule_target_text(hint)
    if target:
        fields.append(("target", target))
    predownload = schedule_predownload_text(hint)
    if predownload:
        fields.append(("predownload", predownload))
    maintenance = schedule_maintenance_text(hint)
    if maintenance:
        fields.append(("maintenance", maintenance))
    return fields


def schedule_hint_lines(hint: Optional[schedule.ScheduleHint]) -> list[str]:
    """返回提醒面板使用的日程文案行。"""
    lines = []
    for kind, value in schedule_hint_fields(hint):
        if kind == "target":
            lines.append(t("下一版本：{version}", version=value))
        elif kind == "predownload":
            lines.append(t("预下载：{time}", time=value))
        else:
            lines.append(t("维护时间：{time}", time=value))
    return lines


def _is_fresh(entry: Any, now: float, anchor: Optional[float] = None) -> bool:
    if not isinstance(entry, dict):
        return False
    checked = schedule.parse_number(entry.get("checked_at"))
    if checked is None or now - checked >= CHECK_TTL:
        return False
    return anchor is None or checked >= anchor


def _recent_attempt(entry: Any, now: float) -> bool:
    if not isinstance(entry, dict):
        return False
    attempted = schedule.parse_number(entry.get("attempted_at"))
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
        now = time.time()
        schedule_cache = _load_schedule_cache(_schedule_cache_file())
        window = schedule.calendar_window(_calendar_windows(schedule_cache), context.common_version)
        anchor: Optional[float] = None
        if window is not None:
            notice = schedule.parse_notice(schedule_cache.get("notice"), context.common_version)
            if not _detection_allowed(window, notice, now):
                return
            anchor = _predownload_time(notice)
        cache = _load_cache(path)
        entries = cache["entries"]
        entry = entries.get(context.key)
        if _is_fresh(entry, now, anchor):
            if isinstance(entry, dict) and entry.get("available") is True:
                version = entry.get("target_version")
                target = version if isinstance(version, str) else ""
                schedule_lines = schedule_hint_lines(_schedule_hint_from_cache(schedule_cache, context))
                render_incremental_reminder(target, schedule_lines=schedule_lines)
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


def update_metadata(
    context: ReminderContext,
    selected: Any,
    maintenance_end: Optional[float],
    now: float,
) -> Dict[str, Any]:
    """把选中的更新包统一成前端可直接消费的状态字段。"""
    _packs, predownload = _selected_bundle(selected)
    target_version = _target_version(selected)
    return {
        "target_version": target_version,
        "predownload": predownload,
        "release_kind": classify_release_kind(context.common_version, target_version),
        "apply_policy": update_apply_policy(predownload, maintenance_end, now),
    }


def _fetch_calendar_windows() -> Dict[str, schedule.VersionWindow]:
    for url in CALENDAR_URLS:
        data = request_json(url, timeout=NETWORK_TIMEOUT, retries=1, log_errors=False)
        windows = schedule.parse_calendar(data)
        if windows:
            return windows
    return {}


def _fetch_notice(
    current_version: str,
    next_version: Optional[str],
    window_end: float,
    now: float,
) -> Optional[tuple[schedule.ArticleRef, schedule.AnnouncementSchedule]]:
    menu = request_json(ARTICLE_MENU_URL, timeout=NETWORK_TIMEOUT, retries=1, log_errors=False)
    candidates = schedule.parse_article_menu(menu, current_version, next_version)
    for ref in candidates[:MAX_NOTICE_CANDIDATES]:
        url = ARTICLE_DETAIL_URL.format(article_id=ref.article_id)
        data = request_json(url, timeout=NETWORK_TIMEOUT, retries=1, log_errors=False)
        if not isinstance(data, dict):
            continue
        parsed = schedule.parse_announcement_content(data.get("articleContent"))
        if parsed is None or not schedule.notice_matches_window(parsed, window_end, now):
            continue
        return ref, parsed
    return None


def _refresh_schedule_cache(
    schedule_path: Path,
    schedule_cache: Dict[str, Any],
    context: ReminderContext,
    now: float,
) -> tuple[Optional[schedule.VersionWindow], Optional[schedule.Notice]]:
    calendar = schedule_cache["calendar"]
    windows = _calendar_windows(schedule_cache)
    normalized_current = schedule.normalize_version(context.common_version)
    window = schedule.calendar_window(windows, context.common_version)
    missing_unattempted = (
        window is None and normalized_current is not None and calendar.get("pending_version") != normalized_current
    )
    if _calendar_retry_due(schedule_cache, now) or missing_unattempted:
        fetched = _fetch_calendar_windows()
        calendar["last_attempt_at"] = now
        if fetched:
            calendar["versions"] = schedule.serialize_calendar(fetched)
            windows = fetched
        window = schedule.calendar_window(windows, context.common_version)
        if window is not None:
            calendar.pop("pending_version", None)
        elif normalized_current is not None:
            calendar["pending_version"] = normalized_current
        schedule_cache["calendar"] = calendar
        _save_cache(schedule_path, schedule_cache)
    if window is None:
        return None, None
    notice = schedule.parse_notice(schedule_cache.get("notice"), context.common_version)
    if not schedule.in_detection_window(window, now, notice):
        return window, notice
    if notice is None and _notice_retry_due(schedule_cache.get("notice"), now):
        next_version = schedule.next_calendar_version(windows, context.common_version)
        found = _fetch_notice(context.common_version, next_version, window.end, now)
        if found is None:
            _mark_notice_attempt(schedule_cache, now)
        else:
            ref, parsed = found
            schedule_cache["notice"] = {
                "target_version": ref.version,
                "article_id": ref.article_id,
                "title": ref.title,
                "maintenance_start": parsed.maintenance_start,
                "maintenance_end": parsed.maintenance_end,
                "predownload_at": parsed.predownload_at,
                "has_predownload": parsed.predownload_at is not None,
                "fetched_at": now,
                "last_attempt_at": now,
            }
            notice = schedule.parse_notice(schedule_cache["notice"], context.common_version)
        _save_cache(schedule_path, schedule_cache)
    return window, notice


def _plan_ready(game_folder: Path, tier: str, target_version: str) -> bool:
    """读取本地待应用计划，判断目标版本的更新包是否已下载合并完成。"""
    try:
        plan_path = Workspace(Path(game_folder)).path(PACK_PLAN)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return False
    if not isinstance(plan, dict) or plan.get("ready") is not True or plan.get("tier") != tier:
        return False
    packs = plan.get("packs")
    if not isinstance(packs, dict):
        return False
    entry = packs.get(tier)
    return isinstance(entry, dict) and entry.get("to_version") == target_version


def plan_update_metadata(
    game_folder: Path,
    tier: str,
    maintenance_end: Optional[float],
    now: float,
) -> Optional[Dict[str, Any]]:
    """读取本地待处理计划，按当前时间计算发布类型与应用策略。"""
    try:
        plan_path = Workspace(Path(game_folder)).path(PACK_PLAN)
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(plan, dict) or plan.get("schema") != 1 or plan.get("tier") != tier:
        return None
    packs = plan.get("packs")
    if not isinstance(packs, dict):
        return None
    common = packs.get("common")
    if not isinstance(common, dict):
        return None
    from_version = common.get("from_version")
    to_version = common.get("to_version")
    if not isinstance(from_version, str) or not isinstance(to_version, str):
        return None
    if not from_version or not to_version:
        return None
    predownload = bool(plan.get("predownload"))
    return {
        "ready": bool(plan.get("ready")),
        "target_version": to_version,
        "from_version": from_version,
        "predownload": predownload,
        "release_kind": classify_release_kind(from_version, to_version),
        "apply_policy": update_apply_policy(predownload, maintenance_end, now),
    }


def check_game_update(game_folder: Path, server: Optional[str] = None) -> Dict[str, Any]:
    """联网检查是否有可用的游戏增量更新；只返回检测结果，不发送桌面通知。"""
    set_language(settings.get("lang"))
    result: Dict[str, Any] = {
        "available": False,
        "target_version": None,
        "predownload": False,
        "cached": False,
        "release_kind": RELEASE_KIND_UNKNOWN,
        "apply_policy": APPLY_POLICY_NONE,
        "maintenance_start": None,
        "maintenance_end": None,
    }
    context = build_context(game_folder, server)
    if context is None:
        return result
    hint = load_schedule_hint(Path(game_folder), context.server)
    if hint is not None:
        result["maintenance_start"] = hint.maintenance_start
        result["maintenance_end"] = hint.maintenance_end
    try:
        bundle = _fetch_bundle_config(context.server)
        versions: Dict[str, Optional[str]] = {
            "common": context.common_version,
            context.tier: context.tier_version,
        }
        selected = select_incremental_bundle(bundle, versions, context.tier)
    except (WWError, OSError, ValueError, TypeError, KeyError):
        return result
    if selected is None:
        return result
    maintenance_end = result.get("maintenance_end")
    metadata = update_metadata(
        context,
        selected,
        maintenance_end if isinstance(maintenance_end, (int, float)) else None,
        time.time(),
    )
    target_version = metadata["target_version"]
    result.update(
        {
            "available": True,
            "target_version": target_version or None,
            "predownload": metadata["predownload"],
            "cached": _plan_ready(Path(game_folder), context.tier, target_version),
            "release_kind": metadata["release_kind"],
            "apply_policy": metadata["apply_policy"],
        }
    )
    return result


def refresh_and_notify(game_folder: Path, server: Optional[str] = None) -> None:
    """后台刷新可下载状态，并在首次发现时发送可选的桌面通知。"""
    set_language(settings.get("lang"))
    context = build_context(game_folder, server)
    if context is None:
        return
    now = time.time()
    schedule_path = _schedule_cache_file()
    schedule_cache = _load_schedule_cache(schedule_path)
    window, notice = _refresh_schedule_cache(schedule_path, schedule_cache, context, now)
    if not _detection_allowed(window, notice, now):
        return
    path = _cache_file()
    cache = _load_cache(path)
    entries = cache["entries"]
    entry = entries.get(context.key)
    updated = dict(entry) if isinstance(entry, dict) else {}
    schedule_hint = _schedule_hint_from_cache(schedule_cache, context)
    schedule_lines = schedule_hint_lines(schedule_hint)
    maintenance_end = schedule_hint.maintenance_end if schedule_hint is not None else None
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

    if selected is not None:
        metadata = update_metadata(context, selected, maintenance_end, now)
    else:
        metadata = {
            "target_version": "",
            "predownload": False,
            "release_kind": RELEASE_KIND_UNKNOWN,
            "apply_policy": APPLY_POLICY_NONE,
        }
    target_version = metadata["target_version"]
    updated["checked_at"] = now
    updated["attempted_at"] = now
    updated["available"] = available
    updated["signature"] = signature
    updated["target_version"] = target_version
    updated["predownload"] = metadata["predownload"]
    updated["release_kind"] = metadata["release_kind"]
    updated["apply_policy"] = metadata["apply_policy"]
    if not available:
        updated.pop("notified_signature", None)
    else:
        should_notify = settings.get("remind.desktop") and updated.get("notified_signature") != signature
        if should_notify:
            title, body = incremental_reminder_text(target_version, schedule_lines)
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
