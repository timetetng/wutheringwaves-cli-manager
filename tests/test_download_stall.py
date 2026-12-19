#!/usr/bin/env python3
"""停滞检测回归测试：对端保持连接却只给细流时，必须判停滞并重开连接，而不是永远等下去。"""

import hashlib
import os
import re
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from ww_manager.base import download
from ww_manager.base.download import (
    DownloadSession,
    _download_block,
    _download_segmented,
    _segment_block_size,
    _segment_done_bytes,
    _segment_thread_count,
    _StallGuard,
    _watch_stalls,
    download_single_file,
)
from ww_manager.base.errors import DownloadStalled


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class FakeClock:
    """手动推进的单调时钟，避免测试真的等 20 秒。"""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeResponse:
    """模拟保持连接、只按小块吐数据的响应；每次 read 推进假时钟。"""

    def __init__(self, start: int, end: int, size: int, chunk: int, clock: FakeClock, advance: float) -> None:
        self.status = 206
        self.headers = {"Content-Range": f"bytes {start}-{end}/{size}"}
        self.remaining = end - start + 1
        self.chunk = chunk
        self.clock = clock
        self.advance = advance

    def read(self, size: int) -> bytes:
        if self.remaining <= 0:
            return b""
        self.clock.advance(self.advance)
        count = min(self.chunk, size, self.remaining)
        self.remaining -= count
        return b"x" * count

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc) -> None:
        return None


class StallGuardTests(unittest.TestCase):
    def test_fast_stream_is_not_stalled(self) -> None:
        clock = FakeClock()
        guard = _StallGuard(window=10, min_rate=8 * 1024, clock=clock)
        for _ in range(12):
            clock.advance(1.0)
            self.assertIsNone(guard.add(1024 * 1024))

    def test_trickle_is_stalled(self) -> None:
        clock = FakeClock()
        guard = _StallGuard(window=10, min_rate=4 * 1024, clock=clock)
        reason = None
        for _ in range(30):
            clock.advance(1.0)
            reason = guard.add(1024)
            if reason:
                break
        self.assertIsNotNone(reason)
        self.assertIn("KiB/s", reason or "")

    def test_collapse_after_fast_window_is_stalled(self) -> None:
        """先快后掉：峰值高时不用等到绝对下限就能认出骤降。"""
        clock = FakeClock()
        guard = _StallGuard(window=5, min_rate=0, clock=clock)
        for _ in range(5):
            clock.advance(1.0)
            self.assertIsNone(guard.add(4 * 1024 * 1024))
        reason = None
        for _ in range(10):
            clock.advance(1.0)
            reason = guard.add(1024)
            if reason:
                break
        self.assertIsNotNone(reason)

    def test_reconnect_epoch_invalidates_block(self) -> None:
        session = DownloadSession()
        guard = _StallGuard(window=10, min_rate=0, clock=FakeClock(), session=session)
        self.assertIsNone(guard.add(4096))
        session.force_reconnect()
        self.assertIn("重建连接", guard.add(4096) or "")


class BlockStallTests(unittest.TestCase):
    def test_trickle_block_raises_stalled(self) -> None:
        clock = FakeClock()
        guard = _StallGuard(window=5, min_rate=4 * 1024, clock=clock)
        size = 8 * 1024 * 1024
        with TemporaryDirectory() as tmp:
            temp = Path(tmp) / "part.temp"
            with temp.open("wb") as stream:
                stream.truncate(size)
            response = FakeResponse(0, size - 1, size, 1024, clock, advance=1.0)
            with patch.object(download, "open_url", return_value=response):
                with self.assertRaises(DownloadStalled):
                    _download_block("http://cdn/x", temp, 0, size - 1, lambda count: None, guard=guard)


class SegmentedRetryTests(unittest.TestCase):
    def test_stall_retries_and_reports(self) -> None:
        attempts = []

        def failing_block(*args, **kwargs):
            attempts.append(kwargs.get("guard"))
            raise DownloadStalled("5 秒内只收到 1 KiB（0.2 KiB/s）")

        session = DownloadSession(segments=1, max_connections=1, block_size=1024, stall_seconds=5)
        stalls = []
        with TemporaryDirectory() as tmp:
            temp = Path(tmp) / "part.temp"
            with patch.object(download, "_download_block", failing_block), patch.object(download.time, "sleep"):
                ok = _download_segmented(
                    "http://cdn/x", temp, 4096, lambda count: None, block=1024, session=session, on_stall=stalls.append
                )
        self.assertFalse(ok)
        self.assertEqual(len(attempts), 3)
        self.assertTrue(all(guard is not None for guard in attempts))
        self.assertEqual(len(stalls), 3)


class RecordingProgress:
    """记录进度条收到的更新，用来检查「续传先打底」是否生效。"""

    def __init__(self) -> None:
        self.adds = []
        self.updates = []
        self.removed = []

    def add_task(self, description, total=None, **kwargs):
        self.adds.append((description, total))
        return 7

    def update(self, task_id, **kwargs):
        self.updates.append((task_id, kwargs))

    def remove_task(self, task_id):
        self.removed.append(task_id)


class ResumeProgressTests(unittest.TestCase):
    def make_state(self, tmp, size, block, blocks, content=None):
        temp = Path(tmp) / "file.pak.temp"
        temp.write_bytes(content if content is not None else b"\0" * size)
        state = Path(str(temp) + ".segments")
        state.write_text(f"size {size}\nblock {block}\n" + "".join(f"{index}\n" for index in blocks))
        return temp

    def test_done_bytes_counts_partial_last_block(self) -> None:
        size, block = 3000, 1024
        with TemporaryDirectory() as tmp:
            temp = self.make_state(tmp, size, block, [0, 1, 2])
            self.assertEqual(_segment_done_bytes(temp, size, block), size)

    def test_done_bytes_is_zero_without_state(self) -> None:
        with TemporaryDirectory() as tmp:
            temp = Path(tmp) / "file.pak.temp"
            temp.write_bytes(b"\0" * 1024)
            self.assertEqual(_segment_done_bytes(temp, 1024, 1024), 0)

    def test_resume_seeds_progress_before_downloading(self) -> None:
        size, block = 4096, 1024
        payload = os.urandom(size)
        session = DownloadSession(segments=1, max_connections=1, block_size=block, segment_threshold=0, stall_seconds=5)

        def fake_segment(url, temp_file, expected_size, report, block=None, timeout=30, session=None, on_stall=None):
            temp_file.write_bytes(payload)
            report(expected_size - 2048)
            return True

        with TemporaryDirectory() as tmp:
            # 前两块已完成、后两块是零填充：md5 不符才走分段续传分支。
            self.make_state(tmp, size, block, [0, 1], content=payload[:2048] + b"\0" * (size - 2048))
            dest = Path(tmp) / "file.pak"
            progress = RecordingProgress()
            with (
                patch.object(download, "probe_range_support", return_value=size),
                patch.object(download, "_download_segmented", fake_segment),
            ):
                ok = download_single_file(
                    "http://cdn/x",
                    dest,
                    size,
                    progress=progress,
                    overall_task_id=0,
                    expected_md5=md5(payload),
                    session=session,
                )
        self.assertTrue(ok)

        advances = [kwargs["advance"] for task, kwargs in progress.updates if task == 0 and "advance" in kwargs]
        self.assertEqual(advances[0], 2048, "续传应先按已完成块给总进度打底")
        self.assertEqual(sum(advances), size, "打底 + 新下载应正好等于文件大小")


class SegmentBlockSizeTests(unittest.TestCase):
    def test_adaptive_block_size_covers_small_files(self) -> None:
        self.assertEqual(_segment_block_size(32 * 1024 * 1024, 16), 2 * 1024 * 1024, "32 MiB 应切成 16 块")
        self.assertEqual(_segment_block_size(64 * 1024 * 1024, 16), 4 * 1024 * 1024)
        self.assertEqual(_segment_block_size(128 * 1024 * 1024, 16), 8 * 1024 * 1024)

    def test_adaptive_block_size_respects_bounds(self) -> None:
        self.assertEqual(_segment_block_size(1024 * 1024, 16), 2 * 1024 * 1024, "下限为 2 MiB")
        self.assertEqual(_segment_block_size(1024**3, 16), 16 * 1024 * 1024, "上限为 16 MiB")

    def test_explicit_block_size_overrides_adaptive(self) -> None:
        session = DownloadSession(segments=16, block_size=1024)
        self.assertEqual(session.block_size_for(1024**3), 1024)
        self.assertEqual(DownloadSession(segments=16).block_size_for(64 * 1024 * 1024), 4 * 1024 * 1024)


class SegmentThreadCountTests(unittest.TestCase):
    def test_connection_budget_is_shared_across_active_files(self) -> None:
        session = DownloadSession(segments=16, max_connections=16)
        self.assertEqual(_segment_thread_count(session, 100), 16)
        for expected in (16, 8, 5, 4):
            session.enter_segmented()
            self.assertEqual(_segment_thread_count(session, 100), expected)
        for _ in range(4):
            session.enter_segmented()
        self.assertEqual(_segment_thread_count(session, 100), 2)
        for _ in range(8):
            session.enter_segmented()
        self.assertEqual(_segment_thread_count(session, 100), 1)
        for _ in range(15):
            session.exit_segmented()
        self.assertEqual(session.active_segmented(), 1)
        self.assertEqual(_segment_thread_count(session, 1), 1)


class SingleFileMessageTests(unittest.TestCase):
    def test_stall_reason_reaches_error(self) -> None:
        session = DownloadSession(segments=1, max_connections=1, block_size=1024, stall_seconds=5, segment_threshold=0)

        def failing_segment(*args, **kwargs):
            on_stall = kwargs.get("on_stall")
            if on_stall is not None:
                on_stall("20 秒内只收到 1 KiB（0.1 KiB/s）")
            return False

        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / "pakchunk.pak"
            with (
                patch.object(download, "probe_range_support", return_value=4096),
                patch.object(download, "_download_segmented", failing_segment),
                patch.object(download.time, "sleep"),
                self.assertLogs("WW_Manager", level="WARNING") as logs,
            ):
                ok = download_single_file("http://cdn/x", dest, 4096, session=session)
        self.assertFalse(ok)
        joined = "\n".join(logs.output)
        self.assertIn("下载停滞", joined)
        self.assertIn("20 秒内只收到 1 KiB", joined)


class WatchdogTests(unittest.TestCase):
    def test_slow_batch_forces_reconnect(self) -> None:
        session = DownloadSession(global_stall_seconds=0.2)
        stop = threading.Event()
        thread = threading.Thread(target=_watch_stalls, args=(session, stop), kwargs={"interval": 0.02}, daemon=True)
        with self.assertLogs("WW_Manager", level="WARNING") as logs:
            thread.start()
            time.sleep(0.4)
            stop.set()
            thread.join(2)
        self.assertGreaterEqual(session.reconnect_epoch(), 1)
        self.assertTrue(any("停滞" in line for line in logs.output))

    def test_healthy_batch_keeps_connections(self) -> None:
        session = DownloadSession(global_stall_seconds=0.2)
        stop = threading.Event()

        def feed() -> None:
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                session.note_bytes(2048)
                time.sleep(0.02)

        with patch.object(download.logger, "warning") as warning:
            thread = threading.Thread(
                target=_watch_stalls, args=(session, stop), kwargs={"interval": 0.02}, daemon=True
            )
            feeder = threading.Thread(target=feed, daemon=True)
            thread.start()
            feeder.start()
            feeder.join(2)
            stop.set()
            thread.join(2)
        warning.assert_not_called()
        self.assertEqual(session.reconnect_epoch(), 0)


# --- 端到端：本地服务器先把一条连接变成细流，验证能自行换连接下完 ---


class TrickleServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    payload: bytes = b""
    stall_once: bool = True


class TrickleHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, format: str, *args) -> None:
        pass

    def do_GET(self) -> None:
        server = self.server
        assert isinstance(server, TrickleServer)
        match = re.match(r"bytes=(\d+)-(\d+)", self.headers.get("Range", "") or "")
        if not match:
            self.send_error(400)
            return
        start, end = int(match.group(1)), int(match.group(2))
        end = min(end, len(server.payload) - 1)
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(server.payload)}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        if (start, end) == (0, 0):  # 探测请求
            self.wfile.write(server.payload[:1])
            return
        data = server.payload[start : end + 1]
        if server.stall_once:
            server.stall_once = False
            for offset in range(0, min(len(data), 32 * 512), 512):
                try:
                    self.wfile.write(data[offset : offset + 512])
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(0.2)
            return
        self.wfile.write(data)


class TrickleIntegrationTests(unittest.TestCase):
    def test_trickle_connection_is_replaced(self) -> None:
        payload = os.urandom(512 * 1024)
        server = TrickleServer(("127.0.0.1", 0), TrickleHandler)
        server.payload = payload
        server.stall_once = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        session = DownloadSession(
            segments=2,
            max_connections=2,
            block_size=256 * 1024,
            segment_threshold=0,
            stall_seconds=1,
            stall_rate=8 * 1024,
            global_stall_seconds=60,
        )
        try:
            with TemporaryDirectory() as tmp:
                dest = Path(tmp) / "file.pak"
                url = f"http://127.0.0.1:{server.server_address[1]}/file.pak"
                with self.assertLogs("WW_Manager", level="WARNING") as logs:
                    ok = download_single_file(url, dest, len(payload), expected_md5=md5(payload), session=session)
                self.assertTrue(ok, "细流连接应被换掉后下完")
                self.assertEqual(dest.read_bytes(), payload)
                self.assertTrue(any("下载停滞" in line for line in logs.output))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
