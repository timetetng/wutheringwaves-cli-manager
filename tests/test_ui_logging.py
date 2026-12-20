#!/usr/bin/env python3
"""日志渲染回归测试：级别上色、方括号不被当成标记、与进度条共用 Console。"""

import logging
import re
import unittest
from io import StringIO
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from rich.console import Console
from rich.progress import Progress, Task, TextColumn

from ww_manager.ui.console import console as shared_console
from ww_manager.ui.logging import ConsoleLogHandler, render_log, setup_logging
from ww_manager.ui.progress import (
    StageActivityTracker,
    WaitingSpeedColumn,
    create_apply_progress,
    create_download_progress,
    emit_progress_log,
)


def capture() -> tuple[Console, StringIO]:
    buffer = StringIO()
    return Console(file=buffer, force_terminal=True, color_system="standard", width=120), buffer


def visible_index(line: str, needle: str) -> int:
    """去掉 ANSI 转义后再取列号，避免上色宽度干扰对齐判断。"""
    return re.sub(r"\x1b\[[0-9;]*m", "", line).index(needle)


class RenderLogTests(unittest.TestCase):
    def test_levels_are_visually_distinct(self) -> None:
        rendered = {}
        for level in ("INFO", "WARNING", "ERROR"):
            console, buffer = capture()
            render_log(console, level, "同一句话")
            rendered[level] = buffer.getvalue()
            self.assertIn(level, rendered[level])
            self.assertIn("同一句话", rendered[level])
        self.assertEqual(len(set(rendered.values())), 3, "三个级别必须渲染成三种样子")

    def test_levels_are_plain_colored_letters(self) -> None:
        for level in ("INFO", "DEBUG"):
            console, buffer = capture()
            render_log(console, level, "读取资源 index")
            output = buffer.getvalue()
            self.assertNotIn("48;5;", output, "级别不应铺底色")
            self.assertNotIn("◖", output)
            self.assertNotIn("◗", output)

    def test_level_column_is_aligned(self) -> None:
        console, buffer = capture()
        render_log(console, "INFO", "第一行")
        render_log(console, "DEBUG", "第二行")
        lines = buffer.getvalue().splitlines()
        self.assertEqual(visible_index(lines[0], "第一行"), visible_index(lines[1], "第二行"))

    def test_error_uses_rounded_panel(self) -> None:
        console, buffer = capture()
        render_log(console, "ERROR", "下载失败 pakchunk0")
        output = buffer.getvalue()
        self.assertIn("╭", output)
        self.assertIn("╰", output)
        self.assertIn("ERROR", output)
        self.assertNotIn("◖", output)

    def test_warning_uses_yellow_panel(self) -> None:
        console, buffer = capture()
        render_log(console, "WARNING", "下载停滞")
        output = buffer.getvalue()
        self.assertIn("╭", output)
        self.assertIn("╰", output)
        self.assertIn("WARNING", output)
        self.assertIn("33m", output, "WARNING 面板边框与标题用黄色")
        self.assertNotIn("31m", output, "WARNING 不用 ERROR 的红色")

    def test_message_brackets_stay_literal(self) -> None:
        console, buffer = capture()
        render_log(console, "INFO", "校验 [bold]失败[/bold] 的文件")
        self.assertIn("[bold]失败[/bold]", buffer.getvalue())

    def test_unknown_level_falls_back(self) -> None:
        console, buffer = capture()
        render_log(console, "NOTICE", "自定义级别")
        self.assertIn("NOTICE", buffer.getvalue())


class HandlerTests(unittest.TestCase):
    def make_logger(self, handler):
        logger = logging.getLogger(f"WW_Manager.test_handler.{id(handler)}")
        logger.propagate = False
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        return logger

    def test_handler_writes_through_given_console(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_delay=0)
        logger = self.make_logger(handler)
        logger.warning("磁盘空间不足")
        logger.debug("这句不该出现")
        handler.flush_pending()
        output = buffer.getvalue()
        self.assertIn("磁盘空间不足", output)
        self.assertIn("WARNING", output)
        self.assertNotIn("这句不该出现", output)

    def test_error_burst_merges_into_one_panel(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_delay=0)
        logger = self.make_logger(handler)
        for index in range(3):
            logger.error(f"分块校验失败 {index}")
        handler.flush_pending()
        output = buffer.getvalue()
        self.assertEqual(output.count("╭"), 1, "连续错误必须合并成一块面板")
        for index in range(3):
            self.assertIn(f"分块校验失败 {index}", output)

    def test_warning_burst_merges_into_one_panel(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_delay=0)
        logger = self.make_logger(handler)
        for index in range(3):
            logger.warning(f"下载停滞 {index}")
        handler.flush_pending()
        output = buffer.getvalue()
        self.assertEqual(output.count("╭"), 1, "连续警告必须合并成一块面板")
        self.assertIn("WARNING", output)
        for index in range(3):
            self.assertIn(f"下载停滞 {index}", output)

    def test_warning_and_error_use_separate_panels(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_delay=0)
        logger = self.make_logger(handler)
        logger.warning("下载停滞")
        logger.error("下载失败")
        handler.flush_pending()
        output = buffer.getvalue()
        self.assertEqual(output.count("╭"), 2, "警告与错误各占一块面板")
        self.assertLess(output.index("下载停滞"), output.index("下载失败"))

    def test_repeated_error_counts_instead_of_repeating(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_delay=0)
        logger = self.make_logger(handler)
        for _ in range(3):
            logger.error("目标服探测超时")
        handler.flush_pending()
        output = buffer.getvalue()
        self.assertEqual(output.count("目标服探测超时"), 1)
        self.assertIn("×3", output)

    def test_burst_is_capped_with_summary(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_lines=2, burst_delay=0)
        logger = self.make_logger(handler)
        for index in range(4):
            logger.error(f"错误 {index}")
        handler.flush_pending()
        output = buffer.getvalue()
        self.assertIn("错误 0", output)
        self.assertIn("错误 1", output)
        self.assertNotIn("错误 2", output)
        self.assertIn("还有 2 条", output)

    def test_normal_log_flushes_pending_first(self) -> None:
        console, buffer = capture()
        handler = ConsoleLogHandler(console, burst_delay=0)
        logger = self.make_logger(handler)
        logger.error("先报错")
        logger.warning("后告警")
        logger.info("普通日志")
        output = buffer.getvalue()
        self.assertLess(output.index("先报错"), output.index("后告警"))
        self.assertLess(output.index("后告警"), output.index("普通日志"))


class SetupLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        root = logging.getLogger()
        self.saved_handlers = list(root.handlers)
        self.saved_level = root.level

    def tearDown(self) -> None:
        root = logging.getLogger()
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in self.saved_handlers:
            root.addHandler(handler)
        root.setLevel(self.saved_level)

    def test_installs_single_handler_and_level(self) -> None:
        console, _ = capture()
        setup_logging(verbose=True, console=console)
        setup_logging(verbose=True, console=console)
        root = logging.getLogger()
        ours = [handler for handler in root.handlers if isinstance(handler, ConsoleLogHandler)]
        self.assertEqual(len(ours), 1, "重复调用不应叠加处理器")
        self.assertEqual(root.level, logging.DEBUG)

    def test_quiet_by_default(self) -> None:
        console, _ = capture()
        setup_logging(console=console)
        self.assertEqual(logging.getLogger().level, logging.INFO)


class ProgressConsoleTests(unittest.TestCase):
    def test_progress_uses_shared_console(self) -> None:
        self.assertIs(create_download_progress().console, shared_console)
        self.assertIs(create_apply_progress().console, shared_console)

    def test_speed_column_waits_before_samples_exist(self) -> None:
        column = WaitingSpeedColumn()
        waiting = cast(Task, SimpleNamespace(finished_speed=None, speed=None))
        moving = cast(Task, SimpleNamespace(finished_speed=None, speed=2_000_000))
        self.assertEqual(column.render(waiting).plain, "等待中")
        self.assertEqual(column.render(moving).plain, "2.0 MB/s")

    def test_emit_progress_log_reuses_rendering(self) -> None:
        console, buffer = capture()
        progress = Progress(TextColumn("{task.description}"), console=console)
        emit_progress_log(progress, "ERROR", "校验失败: pakchunk0")
        output = buffer.getvalue()
        self.assertIn("ERROR", output)
        self.assertIn("校验失败: pakchunk0", output)

    def test_emit_without_progress_falls_back_to_logging(self) -> None:
        with self.assertLogs("WW_Manager", level="WARNING") as logs:
            emit_progress_log(None, "WARNING", "无进度条时的告警")
        self.assertIn("无进度条时的告警", "\n".join(logs.output))

    def test_download_progress_keeps_stage_summary_and_active_rows(self) -> None:
        buffer = StringIO()
        console = Console(file=buffer, force_terminal=False, color_system=None, width=140)
        with patch("ww_manager.ui.progress.shared_console", console):
            progress = create_download_progress(transient=False)
        progress.add_task("下载资源 (增量包 1/2)", total=100, completed=50, kind="download_overall")
        progress.add_task("update_common.krpdiff", total=100, completed=10)
        tracker = StageActivityTracker(progress, 2)
        key = ("common", "update_common.krpdiff")
        tracker.update_group(key, "common", "update_common.krpdiff", "缓存输出 1/1")
        progress.add_task("pakchunk0-Windows.pak", total=100, completed=20)
        tracker.update_summary(done=1, failed=0, running=1, queued=0)
        console.print(progress.make_tasks_table(progress.tasks))
        lines = [line.strip() for line in buffer.getvalue().splitlines()]
        download_line = next(i for i, line in enumerate(lines) if "下载资源" in line)
        summary_line = next(i for i, line in enumerate(lines) if "预合并补丁" in line)
        file_line = next(i for i, line in enumerate(lines) if line.startswith("update_common.krpdiff"))
        second_file_line = next(i for i, line in enumerate(lines) if line.startswith("pakchunk0-Windows.pak"))
        group_line = next(i for i, line in enumerate(lines) if "common/update_common" in line)
        self.assertLess(download_line, summary_line)
        self.assertLess(summary_line, file_line)
        self.assertLess(file_line, second_file_line)
        self.assertLess(second_file_line, group_line)
        summary = next(line for line in lines if "预合并补丁" in line)
        self.assertIn("合并中 1", summary)
        self.assertIn("1/2", summary)
        group = next(line for line in lines if "common/update_common" in line)
        self.assertIn("缓存输出 1/1", group)

        tracker.finish_group(key)
        self.assertEqual(tracker.active, {})
        progress.remove_task(tracker.summary_task)


if __name__ == "__main__":
    unittest.main()
