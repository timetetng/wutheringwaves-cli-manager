#!/usr/bin/env python3
"""通用下载器回归测试：分段并行、Range 回退、粗粒度续传。仅访问本地 HTTP。"""

import hashlib
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from settings_stub import stub_settings

from ww_manager.base import download
from ww_manager.base.download import download_single_file

PAYLOAD = os.urandom(4 * 1024 * 1024)
BLOCK = 256 * 1024


def md5(data):
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


class RangeServer(ThreadingHTTPServer):
    payload: bytes
    requests: list
    allow_range: bool
    fail_ranges: set


class RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args):
        pass

    def do_GET(self):
        assert isinstance(self.server, RangeServer)
        header = self.headers.get("Range")
        self.server.requests.append((self.path, header))
        payload = self.server.payload
        if self.path == "/missing":
            self.send_error(404)
            return
        if header and self.server.allow_range:
            start, end = header.split("=")[1].split("-")
            start = int(start)
            end = int(end) if end else len(payload) - 1
            if start in self.server.fail_ranges:
                self.send_error(500)
                return
            end = min(end, len(payload) - 1)
            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class CountingSemaphore:
    """带计数的连接预算，用来断言「按块申请」而不是按文件一次性预占。"""

    def __init__(self, value):
        self._sem = threading.BoundedSemaphore(value)
        self._lock = threading.Lock()
        self.held = 0
        self.max_held = 0
        self.acquires = 0

    def acquire(self, timeout=None):
        acquired = self._sem.acquire(timeout=timeout) if timeout is not None else self._sem.acquire()
        if not acquired:
            return False
        with self._lock:
            self.held += 1
            self.acquires += 1
            self.max_held = max(self.max_held, self.held)
        return True

    def release(self):
        with self._lock:
            self.held -= 1
        self._sem.release()


class RecordingProgress:
    """记录每次 update 的最小假进度条：断言「总条有没有走过头」。"""

    def __init__(self):
        self.tasks = []
        self.add_calls = []
        self.updates = []

    def add_task(self, description=None, total=None, **kwargs):
        self.add_calls.append({"description": description, "total": total, **kwargs})
        self.tasks.append(total)
        return len(self.tasks) - 1

    def update(self, task_id, **kwargs):
        self.updates.append((task_id, kwargs))

    def remove_task(self, task_id):
        pass


class DownloadSegmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = RangeServer(("127.0.0.1", 0), RangeHandler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/file"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ww-download-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.server.payload = PAYLOAD
        self.server.requests = []
        self.server.allow_range = True
        self.server.fail_ranges = set()
        for patcher in (
            stub_settings(
                **{
                    "download.segment_threshold": BLOCK,
                    "download.segments": 4,
                    "download.connections": 8,
                }
            ),
            patch.object(download, "SEGMENT_BLOCK_SIZE", BLOCK),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        download.default_session.reset_connection_budget()
        self.addCleanup(download.default_session.reset_connection_budget)
        sleeper = patch("ww_manager.base.download.time.sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def test_segmented_download_matches_md5(self):
        dest = self.root / "big.pak"
        self.assertTrue(download_single_file(self.url, dest, len(PAYLOAD), expected_md5=md5(PAYLOAD)))
        self.assertEqual(dest.read_bytes(), PAYLOAD)
        self.assertFalse((self.root / "big.pak.temp").exists())
        self.assertFalse((self.root / "big.pak.temp.segments").exists())
        ranges = [r for _, r in self.server.requests if r]
        self.assertGreater(len(ranges), 1, "大文件应使用多个 Range 请求")

    def test_ignored_range_falls_back_to_single_connection(self):
        dest = self.root / "fallback.pak"
        self.server.allow_range = False
        self.assertTrue(download_single_file(self.url, dest, len(PAYLOAD), expected_md5=md5(PAYLOAD)))
        self.assertEqual(dest.read_bytes(), PAYLOAD)

    def test_progress_tracks_current_bytes_when_cdn_ignores_range(self):
        """CDN 忽略 Range 时要从头覆盖：总进度条按当前字节计，允许退回已丢弃的部分。

        两种上报方式共用同一个基准，复位那一下 delta 变成负数，总条跟着退回；
        只有这样才能保证「已下载字节之和」不超过文件大小。
        """

        recorded = RecordingProgress()
        dest = self.root / "resume.pak"
        resume_from = 1024 * 1024
        temp = dest.with_suffix(dest.suffix + ".temp")
        temp.write_bytes(PAYLOAD[:resume_from])
        self.server.allow_range = False
        with stub_settings(**{"download.segment_threshold": len(PAYLOAD) * 2}):
            self.assertTrue(
                download_single_file(
                    self.url,
                    dest,
                    len(PAYLOAD),
                    progress=recorded,  # type: ignore[arg-type]
                    overall_task_id=1,
                    expected_md5=md5(PAYLOAD),
                )
            )
        self.assertEqual(dest.read_bytes(), PAYLOAD)
        overall = [kwargs for task, kwargs in recorded.updates if task == 1]
        advances = [kwargs["advance"] for kwargs in overall if "advance" in kwargs]
        self.assertTrue(advances, "总进度条应当收到过增量")
        self.assertEqual(sum(advances), len(PAYLOAD), "总进度条最终应正好等于文件大小")
        self.assertLessEqual(max(self._cumulative(advances)), len(PAYLOAD), "总进度条走过了头")
        own = [kwargs["completed"] for task, kwargs in recorded.updates if task == 0 and "completed" in kwargs]
        self.assertEqual(own[-1], len(PAYLOAD))

    @staticmethod
    def _cumulative(advances):
        running = 0
        seen = []
        for value in advances:
            running += value
            seen.append(running)
        return seen

    def test_retry_after_failed_segment_does_not_overrun_total(self):
        """「分段下载完整 → MD5 不符 → 丢弃重下」时总进度条不能超过 100%。

        每次尝试的分段上报都从 0 累加：不封顶的话，重下一次总条就会走过两遍整份文件。
        第一次写入坏内容，逼出真正的「丢弃 + 重试」分支——只在一个尝试里重复上报是测不到这条路径的。
        """

        recorded = RecordingProgress()
        dest = self.root / "retry.pak"
        attempts = []

        def fake_segmented(url, temp_file, expected_size, report_bytes, session=None, on_stall=None):
            attempts.append(1)
            report_bytes(expected_size)
            temp_file.write_bytes(b"\0" * expected_size if len(attempts) == 1 else PAYLOAD)
            return True

        with patch.object(download, "_download_segmented", side_effect=fake_segmented):
            self.assertTrue(
                download_single_file(
                    self.url,
                    dest,
                    len(PAYLOAD),
                    progress=recorded,  # type: ignore[arg-type]
                    overall_task_id=1,
                    expected_md5=md5(PAYLOAD),
                )
            )
        self.assertGreaterEqual(len(attempts), 2, "这条用例必须真的重试一次，否则测不到丢弃分支")
        self.assertEqual(dest.read_bytes(), PAYLOAD)
        advances = [kwargs["advance"] for task, kwargs in recorded.updates if task == 1 and "advance" in kwargs]
        self.assertEqual(sum(advances), len(PAYLOAD), "总进度条被重复累加")
        self.assertLessEqual(max(self._cumulative(advances)), len(PAYLOAD), "总进度条走过了头")

    def test_progress_row_is_created_on_first_received_bytes(self):
        """文件进度行在收到第一批数据前不创建，避免等待连接期间显示空速度。"""
        recorded = RecordingProgress()
        dest = self.root / "lazy.pak"
        payload = os.urandom(64 * 1024)
        observed = []

        def fake_segmented(url, temp_file, expected_size, report_bytes, session=None, on_stall=None):
            observed.append(("before", list(recorded.tasks)))
            report_bytes(16 * 1024)
            observed.append(("after", list(recorded.tasks)))
            report_bytes(expected_size - 16 * 1024)
            temp_file.write_bytes(payload)
            return True

        self.server.payload = payload
        self.server.allow_range = True
        with (
            stub_settings(**{"download.segment_threshold": 1024}),
            patch.object(download, "probe_range_support", return_value=len(payload)),
            patch.object(download, "_download_segmented", side_effect=fake_segmented),
        ):
            self.assertTrue(
                download_single_file(
                    self.url,
                    dest,
                    len(payload),
                    progress=recorded,  # type: ignore[arg-type]
                    overall_task_id=1,
                    expected_md5=md5(payload),
                )
            )
        self.assertEqual(observed, [("before", []), ("after", [len(payload)])])
        self.assertEqual(recorded.add_calls[0].get("completed"), 0, "新文件进度行应从 0 开始")
        own = [kwargs["advance"] for task, kwargs in recorded.updates if task == 0 and "advance" in kwargs]
        self.assertEqual(sum(own), len(payload))

    def test_progress_does_not_reach_full_when_verification_keeps_failing(self):
        """每次尝试都校验失败时，总进度条不能停在 100%。

        只记录高水位时，三次尝试各累加一遍，总条封顶在 100% 却一个文件也没落地。
        """

        recorded = RecordingProgress()
        dest = self.root / "always-bad.pak"
        self.assertFalse(
            download_single_file(
                self.url,
                dest,
                len(PAYLOAD),
                progress=recorded,  # type: ignore[arg-type]
                overall_task_id=1,
                expected_md5="0" * 32,
            )
        )
        advances = [kwargs["advance"] for task, kwargs in recorded.updates if task == 1 and "advance" in kwargs]
        self.assertTrue(advances, "总进度条应当收到过增量")
        self.assertLessEqual(max(self._cumulative(advances)), len(PAYLOAD), "总进度条走过了头")
        self.assertEqual(sum(advances), 0, "失败重试必须把已计入的字节退回去")

    def test_wrong_md5_keeps_no_dest(self):
        dest = self.root / "bad.pak"
        self.assertFalse(download_single_file(self.url, dest, len(PAYLOAD), expected_md5="0" * 32))
        self.assertFalse(dest.exists())
        self.assertFalse(Path(str(dest) + ".temp").exists())

    def test_unknown_size_without_digest_is_rejected(self):
        """大小和摘要都没有时无法判断完整性，不能把「文件存在」当成成功。"""
        dest = self.root / "unverified.pak"
        self.assertFalse(download_single_file(self.url, dest, 0, expected_md5=None))
        self.assertFalse(dest.exists())

    def test_unknown_size_still_checks_digest(self):
        good = self.root / "unknown-good.pak"
        self.assertTrue(download_single_file(self.url, good, 0, expected_md5=md5(PAYLOAD)))
        self.assertEqual(good.read_bytes(), PAYLOAD)
        bad = self.root / "unknown-bad.pak"
        self.assertFalse(download_single_file(self.url, bad, 0, expected_md5="0" * 32))
        self.assertFalse(bad.exists())

    def test_small_file_skips_segmentation(self):
        dest = self.root / "small.pak"
        data = PAYLOAD[: BLOCK // 2]
        self.server.payload = data
        self.assertTrue(download_single_file(self.url, dest, len(data), expected_md5=md5(data)))
        ranges = [r for _, r in self.server.requests if r]
        self.assertEqual(ranges, [])

    def test_resume_only_requests_missing_blocks(self):
        dest = self.root / "resume.pak"
        failing_block = 2
        self.server.fail_ranges = {failing_block * BLOCK}
        self.assertFalse(download_single_file(self.url, dest, len(PAYLOAD), expected_md5=md5(PAYLOAD)))
        temp = Path(str(dest) + ".temp")
        state = Path(str(temp) + ".segments")
        self.assertTrue(state.is_file())
        done = download._load_segment_done(state, len(PAYLOAD), BLOCK)
        self.assertNotIn(failing_block, done)

        self.server.requests = []
        self.server.fail_ranges = set()
        self.assertTrue(download_single_file(self.url, dest, len(PAYLOAD), expected_md5=md5(PAYLOAD)))
        self.assertEqual(dest.read_bytes(), PAYLOAD)
        requested_blocks = {
            int(r.split("=")[1].split("-")[0]) // BLOCK for _, r in self.server.requests if r and r != "bytes=0-0"
        }
        self.assertIn(failing_block, requested_blocks)
        self.assertFalse(requested_blocks & done, "已完成的块不应重新请求")
        self.assertFalse(state.exists())

    def test_connection_slots_are_acquired_per_block(self):
        """连接预算必须按块申请；按文件一次性预占会让批量下载退化成串行。"""
        blocks = len(PAYLOAD) // BLOCK
        semaphore = CountingSemaphore(4)
        with patch.object(download.default_session, "_slots", semaphore):
            dest = self.root / "per-block.pak"
            self.assertTrue(download_single_file(self.url, dest, len(PAYLOAD), expected_md5=md5(PAYLOAD)))
        self.assertEqual(semaphore.acquires, blocks)
        self.assertLessEqual(semaphore.max_held, 4)
        self.assertEqual(semaphore.held, 0, "结束后必须全部归还连接预算")

    def test_batch_download_shares_connection_budget(self):
        """多文件并行时总连接数不超预算，且每个文件都能完成。"""
        semaphore = CountingSemaphore(2)
        tasks = []
        for index in range(2):
            tasks.append({"url": self.url, "path": self.root / f"batch{index}.pak", "size": len(PAYLOAD)})
        with patch.object(download.default_session, "_slots", semaphore):
            failed, names = download.batch_download(tasks, progress=None, max_workers=2)
        self.assertEqual(failed, 0, names)
        self.assertLessEqual(semaphore.max_held, 2)
        self.assertEqual(semaphore.held, 0)
        for task in tasks:
            self.assertEqual(task["path"].read_bytes(), PAYLOAD)

    def test_batch_download_tolerates_unknown_size(self):
        """探测阶段的任务可能只有 size=None，总进度按 0 计，不能让整批抛 TypeError。"""
        task = {"url": self.url, "path": self.root / "unknown.pak", "size": None}
        with patch.object(download, "download_single_file", return_value=True) as single:
            failed, names = download.batch_download([task], progress=None, max_workers=1)
        self.assertEqual((failed, names), (0, []))
        single.assert_called_once()

    def test_batch_ctrl_c_cancels_session(self):
        """Ctrl-C 必须取消会话并取消未开始的 future，而不是等所有线程跑完。"""
        task = {"url": self.url, "path": self.root / "ctrlc.pak", "size": len(PAYLOAD)}
        with patch.object(download, "download_single_file", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                download.batch_download([task], progress=None, max_workers=1)
        self.assertTrue(download.default_session.cancelled())

    def test_resume_restarts_when_state_size_mismatch(self):
        dest = self.root / "mismatch.pak"
        temp = Path(str(dest) + ".temp")
        temp.parent.mkdir(parents=True, exist_ok=True)
        with temp.open("wb") as stream:
            stream.truncate(len(PAYLOAD))
        Path(str(temp) + ".segments").write_text("size 123\nblock 456\n0\n1\n2\n", encoding="utf-8")
        self.assertTrue(download_single_file(self.url, dest, len(PAYLOAD), expected_md5=md5(PAYLOAD)))
        self.assertEqual(dest.read_bytes(), PAYLOAD)


class SlowServer(ThreadingHTTPServer):
    payload: bytes
    chunk_delay: float


class SlowHandler(BaseHTTPRequestHandler):
    """分块慢速发送，用来验证 Ctrl-C 能不能及时停下。"""

    chunk = 64 * 1024

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        assert isinstance(self.server, SlowServer)
        payload = self.server.payload
        header = self.headers.get("Range")
        if header:
            start, end = header.split("=")[1].split("-")
            start = int(start)
            end = int(end) if end else len(payload) - 1
            end = min(end, len(payload) - 1)
            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
        else:
            body = payload
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            for offset in range(0, len(body), self.chunk):
                self.wfile.write(body[offset : offset + self.chunk])
                self.wfile.flush()
                time.sleep(self.server.chunk_delay)
        except (BrokenPipeError, ConnectionResetError):
            # 客户端按了 Ctrl-C：服务端写不进去是预期结果。
            return


class CancellationTests(unittest.TestCase):
    """Ctrl-C 必须及时中断下载，并保留续传现场。"""

    PAYLOAD_SIZE = 8 * 1024 * 1024

    @classmethod
    def setUpClass(cls):
        cls.server = SlowServer(("127.0.0.1", 0), SlowHandler)
        cls.server.payload = os.urandom(cls.PAYLOAD_SIZE)
        cls.server.chunk_delay = 0.05
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/slow"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ww-cancel-test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for patcher in (
            stub_settings(
                **{"download.segments": 4, "download.connections": 4, "download.segment_threshold": 256 * 1024}
            ),
            patch.object(download, "SEGMENT_BLOCK_SIZE", 256 * 1024),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        download.default_session.reset_connection_budget()
        self.addCleanup(download.default_session.reset_connection_budget)

    def test_cancel_stops_segmented_download_and_keeps_state(self):
        dest = self.root / "cancel.pak"
        errors = []

        def run():
            try:
                download_single_file(self.url, dest, self.PAYLOAD_SIZE)
            except BaseException as exc:
                errors.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        time.sleep(0.6)
        cancelled_at = time.monotonic()
        download.cancel_downloads()
        worker.join(timeout=5)
        elapsed = time.monotonic() - cancelled_at

        self.assertFalse(worker.is_alive(), "取消后下载线程必须退出")
        self.assertLess(elapsed, 2.0, f"取消响应过慢: {elapsed:.2f}s")
        self.assertTrue(errors and isinstance(errors[0], KeyboardInterrupt), f"应抛 KeyboardInterrupt，实际: {errors}")
        self.assertFalse(dest.exists(), "未完成的下载不得落正式文件")
        self.assertTrue(Path(str(dest) + ".temp").exists(), "临时文件应保留供续传")
        self.assertTrue(Path(str(dest) + ".temp.segments").exists(), "续传状态应保留")

    def test_cancel_flag_cleared_for_next_download(self):
        download.cancel_downloads()
        dest = self.root / "after-cancel.pak"
        self.server.chunk_delay = 0
        self.addCleanup(setattr, self.server, "chunk_delay", 0.05)
        self.assertTrue(download_single_file(self.url, dest, self.PAYLOAD_SIZE))
        self.assertEqual(dest.stat().st_size, self.PAYLOAD_SIZE)

    def test_independent_session_is_not_affected_by_global_cancel(self):
        """自建 session 的取消与默认 session 隔离：库调用方互不打断。"""
        download.cancel_downloads()
        session = download.DownloadSession()
        dest = self.root / "own-session.pak"
        self.server.chunk_delay = 0
        self.addCleanup(setattr, self.server, "chunk_delay", 0.05)
        self.assertFalse(session.cancelled())
        self.assertTrue(download_single_file(self.url, dest, self.PAYLOAD_SIZE, session=session))
        self.assertEqual(dest.stat().st_size, self.PAYLOAD_SIZE)
        # 反向：取消自建 session 不应影响默认 session 后续的下载。
        session.cancel()
        other = self.root / "default-again.pak"
        self.assertTrue(download_single_file(self.url, other, self.PAYLOAD_SIZE))
        self.assertEqual(other.stat().st_size, self.PAYLOAD_SIZE)


if __name__ == "__main__":
    unittest.main()
