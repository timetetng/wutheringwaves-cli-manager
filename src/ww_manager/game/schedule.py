"""版本日历与官方更新公告的解析、时间窗口和候选公告判断。"""

import html
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

UTC_PLUS_8 = timezone(timedelta(hours=8))
DETECTION_WINDOW_SECONDS = 3 * 24 * 60 * 60
NOTICE_WINDOW_TOLERANCE_SECONDS = 24 * 60 * 60
FIELD_SEGMENT_LIMIT = 220

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)(?:\.\d+)*$")
_TITLE_VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)\s*版本更新维护预告")
_DATETIME_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*(\d{1,2})\s*[:：]\s*(\d{2})")
_PARTIAL_DATETIME_RE = re.compile(
    r"(?:(\d{4})\s*年\s*)?(?:(\d{1,2})\s*月\s*)?(?:(\d{1,2})\s*日\s*)?(\d{1,2})\s*[:：]\s*(\d{2})"
)
_MAINTENANCE_LABEL_RE = re.compile(r"更新维护时间\s*[:：]")
_PREDOWNLOAD_LABEL_RE = re.compile(r"(?:PC)?预下载(?:开启|开放)时间\s*[:：]")
_FIELD_END_RE = re.compile(r"[✦※【]")
_TAG_RE = re.compile(r"<[^>]*>")
_SPACE_RE = re.compile(r"\s+")
_CALENDAR_DATETIME_RE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*$")
_CREATE_TIME_RE = re.compile(r"^\s*(\d{4})-(\d{1,2})-(\d{1,2})(?:\s+(\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*$")


@dataclass(frozen=True)
class VersionWindow:
    """一个版本的日历窗口，时间为 UTC+8 解析出的时间戳。"""

    version: str
    start: float
    end: float


@dataclass(frozen=True)
class AnnouncementSchedule:
    """官方更新维护预告中解析出的时间。"""

    maintenance_start: float
    maintenance_end: float
    predownload_at: Optional[float]


@dataclass(frozen=True)
class Notice:
    """缓存中针对当前版本的下一次更新公告。"""

    target_version: str
    article_id: int
    title: str
    maintenance_start: float
    maintenance_end: float
    predownload_at: Optional[float]


@dataclass(frozen=True)
class ArticleRef:
    """公告列表中可能是下一版本维护预告的条目。"""

    article_id: int
    version: str
    title: str
    created_at: float


@dataclass(frozen=True)
class ScheduleHint:
    """供界面展示的下一版本日程；公告缺失时只有日历维护开始时间。"""

    target_version: str
    maintenance_start: float
    maintenance_end: Optional[float]
    predownload_at: Optional[float]
    predownload_known: bool = False

    @classmethod
    def from_notice(cls, notice: Notice) -> "ScheduleHint":
        """从已校验的公告记录构造展示日程。"""
        return cls(
            notice.target_version,
            notice.maintenance_start,
            notice.maintenance_end,
            notice.predownload_at,
            True,
        )


def format_beijing_time(timestamp: float) -> str:
    """把时间戳格式化为 UTC+8 的 YYYY-MM-DD HH:MM。"""
    return datetime.fromtimestamp(timestamp, UTC_PLUS_8).strftime("%Y-%m-%d %H:%M")


def format_beijing_range(start: float, end: Optional[float]) -> str:
    """把起止时间格式化为 UTC+8 文本；同一天省略结束日期。"""
    start_text = format_beijing_time(start)
    if end is None:
        return start_text
    start_time = datetime.fromtimestamp(start, UTC_PLUS_8)
    end_time = datetime.fromtimestamp(end, UTC_PLUS_8)
    if start_time.date() == end_time.date():
        return f"{start_text}~{end_time:%H:%M}"
    return f"{start_text} ~ {format_beijing_time(end)}"


def normalize_version(version: Optional[str]) -> Optional[str]:
    """把版本号归一化成主.次版本；无法解析时返回 None。"""
    if not isinstance(version, str):
        return None
    match = _VERSION_RE.fullmatch(version.strip())
    if match is None:
        return None
    return f"{int(match.group(1))}.{int(match.group(2))}"


def version_key(version: Optional[str]) -> Optional[Tuple[int, int]]:
    """返回可比较的主次版本元组；无法解析时返回 None。"""
    normalized = normalize_version(version)
    if normalized is None:
        return None
    major, minor = normalized.split(".", 1)
    return int(major), int(minor)


def parse_number(value: Any) -> Optional[float]:
    """把有限数字转为浮点数；布尔、非数字及非有限值返回 None。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _parse_beijing_datetime(text: Any) -> Optional[float]:
    if not isinstance(text, str):
        return None
    match = _CALENDAR_DATETIME_RE.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
    second = int(match.group(6)) if match.group(6) is not None else 0
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC_PLUS_8).timestamp()
    except ValueError:
        return None


def parse_window_numbers(version: Any, start: Any, end: Any) -> Optional[VersionWindow]:
    """用版本号与时间戳构造窗口；非法或逆序时返回 None。"""
    if not isinstance(version, str):
        return None
    normalized = normalize_version(version)
    start_at = parse_number(start)
    end_at = parse_number(end)
    if normalized is None or start_at is None or end_at is None or end_at <= start_at:
        return None
    return VersionWindow(normalized, start_at, end_at)


def parse_calendar(data: Any) -> Dict[str, VersionWindow]:
    """解析远程 versions.json，忽略结构或时间非法的条目。"""
    if not isinstance(data, dict):
        return {}
    windows: Dict[str, VersionWindow] = {}
    for version, raw in data.items():
        if not isinstance(version, str) or not isinstance(raw, dict):
            continue
        start = _parse_beijing_datetime(raw.get("start"))
        end = _parse_beijing_datetime(raw.get("end"))
        window = parse_window_numbers(version, start, end)
        if window is not None:
            windows[window.version] = window
    return windows


def parse_calendar_cache(data: Any) -> Dict[str, VersionWindow]:
    """解析缓存中已存为数值时间戳的日历版本条目。"""
    if not isinstance(data, dict):
        return {}
    windows: Dict[str, VersionWindow] = {}
    for version, raw in data.items():
        if not isinstance(version, str) or not isinstance(raw, dict):
            continue
        window = parse_window_numbers(version, raw.get("start"), raw.get("end"))
        if window is not None:
            windows[window.version] = window
    return windows


def serialize_calendar(versions: Mapping[str, VersionWindow]) -> Dict[str, Dict[str, float]]:
    """把日历窗口序列化为缓存使用的数值时间戳条目。"""
    return {version: {"start": window.start, "end": window.end} for version, window in versions.items()}


def calendar_window(versions: Mapping[str, VersionWindow], current_version: Optional[str]) -> Optional[VersionWindow]:
    """取当前版本对应的日历窗口。"""
    normalized = normalize_version(current_version)
    if normalized is None:
        return None
    return versions.get(normalized)


def next_calendar_version(versions: Mapping[str, VersionWindow], current_version: Optional[str]) -> Optional[str]:
    """返回日历中当前版本之后的最近一个版本。"""
    current_key = version_key(current_version)
    if current_key is None:
        return None
    later = []
    for version in versions:
        key = version_key(version)
        if key is not None and key > current_key:
            later.append((key, version))
    if not later:
        return None
    later.sort(key=lambda item: item[0])
    return later[0][1]


def window_bounds(window: VersionWindow, notice: Optional[Notice] = None) -> Tuple[float, float]:
    """返回检测窗口起止时间；有效公告的维护开始时间覆盖日历结束时间。"""
    end = notice.maintenance_start if notice is not None else window.end
    return window.end - DETECTION_WINDOW_SECONDS, end


def in_detection_window(window: VersionWindow, now: float, notice: Optional[Notice] = None) -> bool:
    """判断时间是否位于当前版本维护前 3 天到维护开始之间。"""
    start, end = window_bounds(window, notice)
    return start <= now < end


def strip_html(raw: str) -> str:
    """去除公告 HTML 标签并合并空白。"""
    text = html.unescape(_TAG_RE.sub(" ", raw))
    text = text.replace("\u3000", " ").replace("\u00a0", " ")
    return _SPACE_RE.sub(" ", text).strip()


def parse_announcement_title(title: Any) -> Optional[str]:
    """从更新维护预告标题中提取归一化版本号。"""
    if not isinstance(title, str):
        return None
    match = _TITLE_VERSION_RE.search(title)
    if match is None:
        return None
    return normalize_version(match.group(1))


def _field_segment(text: str, label_re: re.Pattern[str]) -> Optional[str]:
    match = label_re.search(text)
    if match is None:
        return None
    tail = text[match.end() : match.end() + FIELD_SEGMENT_LIMIT]
    stop = _FIELD_END_RE.search(tail)
    if stop is not None:
        tail = tail[: stop.start()]
    return tail


def _has_utc8(segment: str) -> bool:
    return "UTC+8" in segment.upper().replace(" ", "")


def _parse_field_datetimes(segment: str) -> List[float]:
    first = _DATETIME_RE.search(segment)
    if first is None:
        return []
    year, month, day, hour, minute = (int(first.group(i)) for i in range(1, 6))
    try:
        base = datetime(year, month, day, hour, minute, tzinfo=UTC_PLUS_8)
    except ValueError:
        return []
    result = [base.timestamp()]
    match = _PARTIAL_DATETIME_RE.search(segment[first.end() :])
    if match is None:
        return result
    next_year = int(match.group(1)) if match.group(1) is not None else base.year
    next_month = int(match.group(2)) if match.group(2) is not None else base.month
    next_day = int(match.group(3)) if match.group(3) is not None else base.day
    next_hour = int(match.group(4))
    next_minute = int(match.group(5))
    try:
        result.append(datetime(next_year, next_month, next_day, next_hour, next_minute, tzinfo=UTC_PLUS_8).timestamp())
    except ValueError:
        return result
    return result


def _validate_schedule(start: float, end: float, predownload: Optional[float]) -> Optional[AnnouncementSchedule]:
    if end <= start or end - start > 24 * 60 * 60:
        return None
    if predownload is not None and (predownload > start or start - predownload > 7 * 24 * 60 * 60):
        return None
    return AnnouncementSchedule(start, end, predownload)


def parse_announcement_content(raw_html: Any) -> Optional[AnnouncementSchedule]:
    """解析官方更新维护预告正文；缺少维护时间或校验失败返回 None。"""
    if not isinstance(raw_html, str):
        return None
    text = strip_html(raw_html)
    maintenance_segment = _field_segment(text, _MAINTENANCE_LABEL_RE)
    if maintenance_segment is None or not _has_utc8(maintenance_segment):
        return None
    maintenance = _parse_field_datetimes(maintenance_segment)
    if len(maintenance) < 2:
        return None
    predownload: Optional[float] = None
    if _PREDOWNLOAD_LABEL_RE.search(text) is not None:
        predownload_segment = _field_segment(text, _PREDOWNLOAD_LABEL_RE)
        if predownload_segment is None or not _has_utc8(predownload_segment):
            return None
        predownload_times = _parse_field_datetimes(predownload_segment)
        if not predownload_times:
            return None
        predownload = predownload_times[0]
    return _validate_schedule(maintenance[0], maintenance[1], predownload)


def _parse_article_time(text: Any) -> float:
    if not isinstance(text, str):
        return 0.0
    match = _CREATE_TIME_RE.fullmatch(text)
    if match is None:
        return 0.0
    year, month, day = (int(match.group(i)) for i in range(1, 4))
    hour = int(match.group(4)) if match.group(4) is not None else 0
    minute = int(match.group(5)) if match.group(5) is not None else 0
    second = int(match.group(6)) if match.group(6) is not None else 0
    try:
        return datetime(year, month, day, hour, minute, second, tzinfo=UTC_PLUS_8).timestamp()
    except ValueError:
        return 0.0


def _article_id(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit() and int(value) > 0:
        return int(value)
    return None


def parse_article_menu(
    menu: Any, current_version: Optional[str], next_version: Optional[str] = None
) -> List[ArticleRef]:
    """从官方公告列表筛出版本号大于当前版本的维护预告，优先下一版本。"""
    current_key = version_key(current_version)
    if current_key is None or not isinstance(menu, list):
        return []
    expected_next = normalize_version(next_version)
    candidates: List[ArticleRef] = []
    for item in menu:
        if not isinstance(item, dict):
            continue
        title = item.get("articleTitle")
        version = parse_announcement_title(title)
        key = version_key(version)
        if version is None or key is None or key <= current_key or not isinstance(title, str):
            continue
        article_id = _article_id(item.get("articleId"))
        if article_id is None:
            continue
        created_at = _parse_article_time(item.get("createTime"))
        candidates.append(ArticleRef(article_id, version, title, created_at))
    candidates.sort(
        key=lambda ref: (
            0 if expected_next is not None and ref.version == expected_next else 1,
            -ref.created_at,
            version_key(ref.version) or (0, 0),
        )
    )
    return candidates


def notice_matches_window(schedule: AnnouncementSchedule, window_end: float, now: float) -> bool:
    """公告维护开始时间必须在当前时间之后，且贴近日历中的版本结束时间。"""
    if schedule.maintenance_start <= now:
        return False
    return abs(schedule.maintenance_start - window_end) <= NOTICE_WINDOW_TOLERANCE_SECONDS


def parse_notice(raw: Any, current_version: Optional[str]) -> Optional[Notice]:
    """校验缓存中的公告记录，只接受目标版本晚于当前版本且时间合法的记录。"""
    if not isinstance(raw, dict):
        return None
    current_key = version_key(current_version)
    target = normalize_version(raw.get("target_version"))
    target_key = version_key(target)
    if current_key is None or target is None or target_key is None or target_key <= current_key:
        return None
    article_id = _article_id(raw.get("article_id"))
    title = raw.get("title")
    fetched_at = parse_number(raw.get("fetched_at"))
    last_attempt_at = parse_number(raw.get("last_attempt_at"))
    start_at = parse_number(raw.get("maintenance_start"))
    end_at = parse_number(raw.get("maintenance_end"))
    has_predownload = raw.get("has_predownload")
    if (
        article_id is None
        or not isinstance(title, str)
        or fetched_at is None
        or fetched_at <= 0
        or last_attempt_at is None
        or start_at is None
        or end_at is None
        or not isinstance(has_predownload, bool)
    ):
        return None
    predownload: Optional[float] = None
    if has_predownload:
        predownload = parse_number(raw.get("predownload_at"))
        if predownload is None:
            return None
    validated = _validate_schedule(start_at, end_at, predownload)
    if validated is None:
        return None
    return Notice(
        target,
        article_id,
        title,
        validated.maintenance_start,
        validated.maintenance_end,
        validated.predownload_at,
    )
