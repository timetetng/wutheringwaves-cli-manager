"""版本日历与官方更新公告解析的纯函数测试。"""

import unittest
from datetime import datetime, timedelta, timezone

from ww_manager.game import schedule

TZ = timezone(timedelta(hours=8))

TITLES = [
    "《鸣潮》1.1版本更新维护预告",
    "《鸣潮》1.2版本更新维护预告",
    "《鸣潮》1.3版本更新维护预告",
    "《鸣潮》1.4版本更新维护预告",
    "《鸣潮》2.0版本更新维护预告",
    "《鸣潮》2.1版本更新维护预告",
    "《鸣潮》2.2版本更新维护预告",
    "《鸣潮》2.3版本更新维护预告",
    "《鸣潮》2.4版本更新维护预告",
    "《鸣潮》2.5版本更新维护预告",
    "《鸣潮》2.6版本更新维护预告",
    "《鸣潮》2.7版本更新维护预告",
    "《鸣潮》2.8版本更新维护预告",
    "《鸣潮》3.0版本更新维护预告",
    "《鸣潮》3.1版本更新维护预告",
    "《鸣潮》3.2版本更新维护预告",
    "《鸣潮》3.3版本更新维护预告",
    "《鸣潮》3.4版本更新维护预告",
    "《鸣潮》3.5版本更新维护预告",
    "《鸣潮》3.6版本更新维护预告",
    "《鸣潮》3.7版本更新维护预告",
    "《鸣潮》3.8版本更新维护预告",
    "《鸣潮》4.0版本更新维护预告",
]

# 官方公告正文片段，保留标签、全角/半角符号与空格差异。
NOTICE_11 = (
    "<strong>《鸣潮》1.1版本更新维护预告</strong><br />"
    "<span>✦更新维护时间：2024年6月28日06:00 ~ 2024年6月28日13:00（UTC+8)</span><br />"
    "<span>✦更新维护补偿：星声*300</span>"
)
NOTICE_14 = (
    "<span>【维护时间＆补偿说明】</span><br>"
    "<span>✦更新维护时间：2024年11月14日04:00 ~ 2024年11月14日11:00（UTC+8)</span><br>"
    "<span>【PC预下载说明】</span><br>"
    "<span>✦PC预下载开启时间：2024年11月12日09:30（UTC+8)</span><br>"
    "<span>※预下载开启后，PC端启动器界面将出现【预下载新版本】</span>"
)
NOTICE_20 = (
    '<div data-line="true">✦更新维护时间：2025年1月2日04:00 ~ 2025年1月2日11:00（UTC+8）</div>'
    '<div data-line="true">【PC预下载说明】</div>'
    '<div data-line="true">✦PC预下载开启时间：2024年12月31日09:30（UTC+8）</div>'
)
NOTICE_23 = (
    "<div><span>✦更新维护时间：</span><span>2025年4月29日04:00 ~ 2025年4月29日11:00（UTC+8）</span></div>"
    "<div><span>【移动端预下载开放说明】</span></div>"
    "<div><span>预下载开放时间： 2025年4月27日10:00（UTC+8）</span></div>"
)
NOTICE_40 = (
    "<div>✦更新维护时间：<span>2026年12月22日04:00 ~ 2026年12月22日11:00（UTC+8）</span></div>"
    "<div>【预下载开放说明】</div>"
    "<div>预下载开启时间： 2026年12月20日10:00（UTC+8）</div>"
)


def beijing(year, month, day, hour, minute):
    return datetime(year, month, day, hour, minute, tzinfo=TZ).timestamp()


class FormatTests(unittest.TestCase):
    def test_beijing_time_and_same_day_range(self):
        start = beijing(2026, 12, 22, 4, 0)
        end = beijing(2026, 12, 22, 11, 0)
        self.assertEqual(schedule.format_beijing_time(start), "2026-12-22 04:00")
        self.assertEqual(schedule.format_beijing_range(start, end), "2026-12-22 04:00~11:00")

    def test_cross_day_range_keeps_both_dates(self):
        start = beijing(2026, 12, 31, 23, 0)
        end = beijing(2027, 1, 1, 2, 0)
        self.assertEqual(schedule.format_beijing_range(start, end), "2026-12-31 23:00 ~ 2027-01-01 02:00")

    def test_range_without_end_is_start_only(self):
        self.assertEqual(schedule.format_beijing_range(beijing(2026, 12, 22, 4, 0), None), "2026-12-22 04:00")


class VersionTests(unittest.TestCase):
    def test_real_titles_extract_versions(self):
        for title in TITLES:
            with self.subTest(title=title):
                expected = title.removeprefix("《鸣潮》").removesuffix("版本更新维护预告")
                self.assertEqual(schedule.parse_announcement_title(title), expected)

    def test_normalize_and_numeric_compare(self):
        self.assertEqual(schedule.normalize_version("3.8.0"), "3.8")
        self.assertEqual(schedule.normalize_version("v4.0.1"), "4.0")
        self.assertIsNone(schedule.normalize_version("unknown"))
        key10 = schedule.version_key("3.10")
        key9 = schedule.version_key("3.9")
        self.assertIsNotNone(key10)
        self.assertIsNotNone(key9)
        assert key10 is not None and key9 is not None
        self.assertGreater(key10, key9)
        self.assertIsNone(schedule.version_key("x"))

    def test_title_without_known_suffix_returns_none(self):
        self.assertIsNone(schedule.parse_announcement_title("角色活动公告"))
        self.assertIsNone(schedule.parse_announcement_title(None))


class AnnouncementParserTests(unittest.TestCase):
    def test_real_fragments_with_and_without_predownload(self):
        cases = (
            (NOTICE_11, beijing(2024, 6, 28, 6, 0), beijing(2024, 6, 28, 13, 0), None),
            (NOTICE_14, beijing(2024, 11, 14, 4, 0), beijing(2024, 11, 14, 11, 0), beijing(2024, 11, 12, 9, 30)),
            (NOTICE_20, beijing(2025, 1, 2, 4, 0), beijing(2025, 1, 2, 11, 0), beijing(2024, 12, 31, 9, 30)),
            (NOTICE_23, beijing(2025, 4, 29, 4, 0), beijing(2025, 4, 29, 11, 0), beijing(2025, 4, 27, 10, 0)),
            (NOTICE_40, beijing(2026, 12, 22, 4, 0), beijing(2026, 12, 22, 11, 0), beijing(2026, 12, 20, 10, 0)),
        )
        for raw, start, end, predownload in cases:
            with self.subTest(start=start):
                parsed = schedule.parse_announcement_content(raw)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed.maintenance_start, start)
                self.assertEqual(parsed.maintenance_end, end)
                self.assertEqual(parsed.predownload_at, predownload)

    def test_second_datetime_can_inherit_year_or_date(self):
        raw = (
            "<div>更新维护时间：2024年6月28日06:00 ~ 13:00（UTC+8）</div>"
            "<div>预下载开启时间：2024年6月26日09:00（UTC+8）</div>"
        )
        parsed = schedule.parse_announcement_content(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maintenance_end, beijing(2024, 6, 28, 13, 0))

        raw = (
            "<div>更新维护时间：2024年6月28日06:00 ~ 6月29日01:00（UTC+8）</div>"
            "<div>预下载开启时间：2024年6月26日09:00（UTC+8）</div>"
        )
        parsed = schedule.parse_announcement_content(raw)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.maintenance_end, beijing(2024, 6, 29, 1, 0))

    def test_invalid_dates_and_order_return_none(self):
        invalid_dates = (
            "<div>更新维护时间：2024年2月30日06:00 ~ 2024年2月30日13:00（UTC+8）</div>",
            "<div>更新维护时间：2024年6月28日13:00 ~ 2024年6月28日06:00（UTC+8）</div>",
            "<div>更新维护时间：2024年6月28日06:00 ~ 2024年6月29日07:00（UTC+8）</div>",
            "<div>更新维护时间：2024年6月28日06:00 ~ 2024年6月28日13:00</div>",
            "<div>更新维护时间：2024年6月28日06:00</div>",
            "<div>更新维护时间：2024/06/28 06:00 ~ 2024/06/28 13:00（UTC+8）</div>",
        )
        for raw in invalid_dates:
            with self.subTest(raw=raw):
                self.assertIsNone(schedule.parse_announcement_content(raw))
        self.assertIsNone(schedule.parse_announcement_content(None))

    def test_invalid_predownload_time_returns_none(self):
        invalid_predownloads = (
            "<div>更新维护时间：2024年6月28日06:00 ~ 2024年6月28日13:00（UTC+8）</div>"
            "<div>预下载开启时间：2024年6月29日09:00（UTC+8）</div>",
            "<div>更新维护时间：2024年6月28日06:00 ~ 2024年6月28日13:00（UTC+8）</div>"
            "<div>预下载开启时间：2024年6月20日09:00（UTC+8）</div>",
            "<div>更新维护时间：2024年6月28日06:00 ~ 2024年6月28日13:00（UTC+8）</div>"
            "<div>预下载开启时间：2024年6月26日09:00</div>",
        )
        for raw in invalid_predownloads:
            with self.subTest(raw=raw):
                self.assertIsNone(schedule.parse_announcement_content(raw))


class CalendarAndWindowTests(unittest.TestCase):
    def test_parse_calendar_ignores_invalid_entries(self):
        data = {
            "3.7": {"start": "2026-11-01 04:00:00", "end": "2026-11-01 11:00:00"},
            "3.8": {"start": "2026-12-01 04:00", "end": "2026-12-01 11:00"},
            "bad": {"start": "not a date", "end": "2026-12-01 11:00"},
            "4.0": {"start": "2026-12-01 11:00", "end": "2026-12-01 04:00"},
        }
        windows = schedule.parse_calendar(data)
        self.assertEqual(set(windows), {"3.7", "3.8"})
        self.assertEqual(windows["3.8"].end, beijing(2026, 12, 1, 11, 0))
        self.assertEqual(schedule.parse_calendar([]), {})

    def test_detection_window_boundaries(self):
        end = beijing(2026, 12, 1, 11, 0)
        window = schedule.VersionWindow("3.8", end - 10 * 86400, end)
        start = end - schedule.DETECTION_WINDOW_SECONDS
        self.assertFalse(schedule.in_detection_window(window, start - 1))
        self.assertTrue(schedule.in_detection_window(window, start))
        self.assertTrue(schedule.in_detection_window(window, end - 1))
        self.assertFalse(schedule.in_detection_window(window, end))

    def test_notice_maintenance_start_overrides_window_end(self):
        end = beijing(2026, 12, 1, 11, 0)
        window = schedule.VersionWindow("3.8", end - 10 * 86400, end)
        maintenance_start = end - 3600
        notice = schedule.Notice(
            "3.8",
            5929,
            "《鸣潮》3.8版本更新维护预告",
            maintenance_start,
            maintenance_start + 7 * 3600,
            maintenance_start - 42 * 3600,
        )
        self.assertFalse(schedule.in_detection_window(window, end))
        self.assertTrue(schedule.in_detection_window(window, maintenance_start - 1, notice))
        self.assertFalse(schedule.in_detection_window(window, maintenance_start, notice))
        self.assertEqual(
            schedule.window_bounds(window, notice),
            (end - schedule.DETECTION_WINDOW_SECONDS, maintenance_start),
        )

    def test_next_calendar_version(self):
        end = beijing(2026, 12, 1, 11, 0)
        versions = {
            "3.8": schedule.VersionWindow("3.8", end - 86400, end),
            "3.10": schedule.VersionWindow("3.10", end, end + 86400),
            "3.9": schedule.VersionWindow("3.9", end, end + 86400),
        }
        self.assertEqual(schedule.next_calendar_version(versions, "3.7.1"), "3.8")
        self.assertEqual(schedule.next_calendar_version(versions, "3.9.0"), "3.10")
        self.assertIsNone(schedule.next_calendar_version(versions, "4.0.0"))


class ArticleSelectionTests(unittest.TestCase):
    def test_selects_next_version_notice_and_ignores_old(self):
        menu = []
        for index, title in enumerate(TITLES, start=1):
            menu.append(
                {
                    "articleId": str(index),
                    "articleTitle": title,
                    "createTime": f"2026-{index:02d}-01 12:00:00",
                }
            )
        refs = schedule.parse_article_menu(menu, "3.7.1", "3.8")
        self.assertEqual([ref.version for ref in refs], ["3.8", "4.0"])
        self.assertEqual(refs[0].article_id, 22)

    def test_without_expected_next_uses_latest_create_time(self):
        menu = [
            {"articleId": 1, "articleTitle": "《鸣潮》3.8版本更新维护预告", "createTime": "2026-11-01 12:00:00"},
            {"articleId": 2, "articleTitle": "《鸣潮》4.0版本更新维护预告", "createTime": "2026-12-01 12:00:00"},
            {"articleId": 3, "articleTitle": "《鸣潮》3.7版本更新维护预告", "createTime": "2026-12-15 12:00:00"},
            {"articleId": 4, "articleTitle": "角色活动公告", "createTime": "2026-12-16 12:00:00"},
        ]
        refs = schedule.parse_article_menu(menu, "3.7.1")
        self.assertEqual([ref.version for ref in refs], ["4.0", "3.8"])
        self.assertEqual(schedule.parse_article_menu(menu, "bad"), [])

    def test_notice_matches_window_tolerance(self):
        window_end = beijing(2026, 12, 1, 11, 0)
        now = window_end - 86400
        matches = schedule.AnnouncementSchedule(window_end + 3600, window_end + 8 * 3600, None)
        too_early = schedule.AnnouncementSchedule(window_end - 2 * 86400, window_end - 2 * 86400 + 7 * 3600, None)
        past = schedule.AnnouncementSchedule(now - 1, now + 7 * 3600, None)
        self.assertTrue(schedule.notice_matches_window(matches, window_end, now))
        self.assertFalse(schedule.notice_matches_window(too_early, window_end, now))
        self.assertFalse(schedule.notice_matches_window(past, window_end, now))

    def test_parse_notice_validates_target_and_predownload(self):
        raw = {
            "target_version": "3.8",
            "article_id": 22,
            "title": "《鸣潮》3.8版本更新维护预告",
            "maintenance_start": 1000.0,
            "maintenance_end": 2000.0,
            "predownload_at": 900.0,
            "has_predownload": True,
            "fetched_at": 500.0,
            "last_attempt_at": 500.0,
        }
        notice = schedule.parse_notice(raw, "3.7.1")
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertEqual(notice.target_version, "3.8")
        self.assertIsNone(schedule.parse_notice(raw, "3.8.0"))
        invalid = dict(raw, predownload_at=1500.0)
        self.assertIsNone(schedule.parse_notice(invalid, "3.7.1"))
        no_predownload = dict(raw, predownload_at=None, has_predownload=False)
        parsed = schedule.parse_notice(no_predownload, "3.7.1")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertIsNone(parsed.predownload_at)


if __name__ == "__main__":
    unittest.main()
