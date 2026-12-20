"""chunkInfos 分块修复：只重取坏块，取不到就交回整文件下载。"""

import hashlib
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from ww_manager.base.chunk_repair import (
    bad_chunks,
    chunk_map,
    file_md5,
    normalize_chunks,
    repair_file,
)
from ww_manager.base.download import download_single_file

CHUNK = 1024
PAYLOAD = bytes(range(256)) * 12  # 3072 字节，正好 3 个 CHUNK


def md5(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


def chunk_list(payload: bytes) -> list:
    return [
        {"start": start, "end": min(start + CHUNK - 1, len(payload) - 1), "md5": md5(payload[start : start + CHUNK])}
        for start in range(0, len(payload), CHUNK)
    ]


class RangeServer(ThreadingHTTPServer):
    payload: bytes
    ignore_range: bool
    requested: list


class RangeHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        server = self.server
        server.requested.append(self.headers.get("Range"))
        payload = server.payload
        header = self.headers.get("Range")
        if header and not server.ignore_range:
            start_s, end_s = header.removeprefix("bytes=").split("-")
            start = int(start_s)
            end = int(end_s) if end_s else len(payload) - 1
            body = payload[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
        else:
            body = payload
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ChunkRepairTests(unittest.TestCase):
    def setUp(self):
        self.server = RangeServer(("127.0.0.1", 0), RangeHandler)
        self.server.payload = PAYLOAD
        self.server.ignore_range = False
        self.server.requested = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}/f.bin"
        temporary = tempfile.TemporaryDirectory(prefix="ww-chunk-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.chunks = chunk_list(PAYLOAD)

    def corrupt(self, path: Path, offset: int):
        data = bytearray(path.read_bytes())
        data[offset] ^= 0xFF
        path.write_bytes(bytes(data))

    def test_normalize_rejects_gaps_overlaps_and_size_mismatch(self):
        self.assertEqual(len(normalize_chunks(self.chunks)), 3)
        gap = [self.chunks[0], {**self.chunks[2]}]
        self.assertIsNone(normalize_chunks(gap))
        overlap = [self.chunks[0], {**self.chunks[1], "start": 512}]
        self.assertIsNone(normalize_chunks(overlap))
        self.assertIsNone(normalize_chunks(self.chunks, total_size=len(PAYLOAD) + 1))
        self.assertIsNone(normalize_chunks([{"start": 0, "end": 9, "md5": "xyz"}]))
        self.assertIsNone(normalize_chunks([]))
        self.assertIsNone(normalize_chunks(None))

    def test_chunk_map_collects_resource_and_group_dst_files(self):
        index = {
            "resource": [{"dest": "a.krpdiff", "size": len(PAYLOAD), "chunkInfos": self.chunks}],
            "groupInfos": [
                {
                    "dest": "a.krpdiff",
                    "dstFiles": [
                        {"dest": "Client/Content/Paks/x.pak", "size": len(PAYLOAD), "chunkInfos": self.chunks}
                    ],
                }
            ],
        }
        collected = chunk_map(index)
        self.assertEqual(set(collected), {"a.krpdiff", "Client/Content/Paks/x.pak"})
        # 分块表没覆盖整份文件时不参与修复，避免按猜测拼接。
        index["resource"].append({"dest": "b.pak", "size": len(PAYLOAD) * 2, "chunkInfos": self.chunks})
        self.assertNotIn("b.pak", chunk_map(index))

    def test_bad_chunks_detects_corruption_and_truncation(self):
        path = self.root / "f.bin"
        path.write_bytes(PAYLOAD)
        self.assertEqual(bad_chunks(path, self.chunks), [])
        self.corrupt(path, CHUNK + 5)
        self.assertEqual([c[0] for c in bad_chunks(path, self.chunks)], [CHUNK])
        path.write_bytes(PAYLOAD[: CHUNK * 2 + 10])
        self.assertEqual([c[0] for c in bad_chunks(path, self.chunks)], [CHUNK * 2])

    def test_repair_only_fetches_bad_chunk(self):
        path = self.root / "f.bin"
        path.write_bytes(PAYLOAD)
        self.corrupt(path, CHUNK + 7)
        self.assertTrue(repair_file(self.url, path, self.chunks, md5(PAYLOAD)))
        self.assertEqual(path.read_bytes(), PAYLOAD)
        ranges = [r for r in self.server.requested if r]
        self.assertEqual(ranges, [f"bytes={CHUNK}-{CHUNK * 2 - 1}"])

    def test_repair_restores_truncated_tail(self):
        path = self.root / "f.bin"
        path.write_bytes(PAYLOAD[: CHUNK + 10])
        self.assertTrue(repair_file(self.url, path, self.chunks, md5(PAYLOAD)))
        self.assertEqual(path.read_bytes(), PAYLOAD)

    def test_repair_gives_up_when_server_ignores_range(self):
        self.server.ignore_range = True
        path = self.root / "f.bin"
        path.write_bytes(PAYLOAD)
        self.corrupt(path, CHUNK + 7)
        self.assertFalse(repair_file(self.url, path, self.chunks, md5(PAYLOAD)))
        # 放弃修复时不动文件，交给调用方整文件重下。
        self.assertNotEqual(path.read_bytes(), PAYLOAD)

    def test_repair_rejects_whole_file_md5_mismatch(self):
        path = self.root / "f.bin"
        path.write_bytes(PAYLOAD)
        # 分块 md5 全对，但整文件名单不同：说明分块表与清单不是同一版本，不能认为修好了。
        self.assertFalse(repair_file(self.url, path, self.chunks, "0" * 32))
        self.assertEqual(self.server.requested, [])

    def test_repair_reports_downloaded_bytes(self):
        path = self.root / "f.bin"
        path.write_bytes(PAYLOAD)
        self.corrupt(path, CHUNK * 2 + 3)
        received = []
        self.assertTrue(repair_file(self.url, path, self.chunks, md5(PAYLOAD), on_bytes=received.append))
        self.assertEqual(sum(received), CHUNK)

    def test_download_single_file_reports_repair_bytes_to_progress(self):
        class RecordingProgress:
            def __init__(self):
                self.updates = []

            def add_task(self, description=None, total=None, **kwargs):
                return 0

            def update(self, task_id, **kwargs):
                self.updates.append(kwargs)

            def remove_task(self, task_id):
                pass

        dest = self.root / "f.bin"
        dest.write_bytes(PAYLOAD)
        self.corrupt(dest, CHUNK * 2 + 3)
        progress = RecordingProgress()
        self.assertTrue(
            download_single_file(
                self.url,
                dest,
                len(PAYLOAD),
                progress=progress,  # type: ignore[arg-type]
                expected_md5=md5(PAYLOAD),
                chunk_infos=self.chunks,
            )
        )
        self.assertIn({"advance": CHUNK}, progress.updates)
        self.assertEqual(dest.read_bytes(), PAYLOAD)

    def test_all_chunks_bad_skips_repair(self):
        path = self.root / "f.bin"
        path.write_bytes(b"\0" * len(PAYLOAD))
        with patch("ww_manager.base.chunk_repair._fetch_range") as fetch:
            self.assertFalse(repair_file(self.url, path, self.chunks, md5(PAYLOAD)))
        fetch.assert_not_called()

    def test_download_single_file_redownloads_when_all_chunks_bad(self):
        dest = self.root / "f.bin"
        dest.write_bytes(b"\0" * len(PAYLOAD))
        with patch("ww_manager.base.chunk_repair._fetch_range") as fetch:
            self.assertTrue(
                download_single_file(
                    self.url,
                    dest,
                    len(PAYLOAD),
                    expected_md5=md5(PAYLOAD),
                    chunk_infos=self.chunks,
                )
            )
        fetch.assert_not_called()
        self.assertEqual(dest.read_bytes(), PAYLOAD)

    def test_download_single_file_repairs_existing_target(self):
        dest = self.root / "f.bin"
        dest.write_bytes(PAYLOAD)
        self.corrupt(dest, CHUNK * 2 + 3)
        self.assertTrue(
            download_single_file(
                self.url,
                dest,
                len(PAYLOAD),
                expected_md5=md5(PAYLOAD),
                chunk_infos=self.chunks,
            )
        )
        self.assertEqual(dest.read_bytes(), PAYLOAD)
        self.assertEqual([r for r in self.server.requested if r], [f"bytes={CHUNK * 2}-{len(PAYLOAD) - 1}"])
        self.assertFalse(dest.with_suffix(".bin.temp").exists())

    def test_download_falls_back_to_full_file_when_repair_fails(self):
        self.server.ignore_range = True
        dest = self.root / "f.bin"
        dest.write_bytes(PAYLOAD)
        self.corrupt(dest, CHUNK)
        with patch("ww_manager.base.download.probe_range_support", return_value=None):
            self.assertTrue(
                download_single_file(
                    self.url,
                    dest,
                    len(PAYLOAD),
                    expected_md5=md5(PAYLOAD),
                    chunk_infos=self.chunks,
                )
            )
        self.assertEqual(dest.read_bytes(), PAYLOAD)


class ChunkTableValidationTests(unittest.TestCase):
    """清单被篡改或格式不对时的拒绝路径：宁可不修，也不按猜测拼接。"""

    def test_non_list_and_empty_tables_are_rejected(self):
        for case in (None, [], "chunkInfos", {}):
            self.assertIsNone(normalize_chunks(case), case)

    def test_malformed_entries_are_rejected(self):
        base = {"start": 0, "end": CHUNK - 1, "md5": md5(PAYLOAD[:CHUNK])}
        cases = [
            ["not-a-dict"],
            [{**base, "start": "0"}],
            [{**base, "end": None}],
            [{**base, "md5": 123}],
            [{**base, "md5": "too-short"}],
            [{**base, "start": True}],
            [{**base, "start": 1}],  # 不从 0 开始
            [{**base, "end": base["start"] - 1}],  # end < start
            [{**base}, {**base, "start": CHUNK + 1, "end": CHUNK * 2}],  # 缺口
        ]
        for case in cases:
            self.assertIsNone(normalize_chunks(case), case)

    def test_digest_is_lowercased(self):
        chunks = [{"start": 0, "end": CHUNK - 1, "md5": md5(PAYLOAD[:CHUNK]).upper()}]
        self.assertEqual(normalize_chunks(chunks), [(0, CHUNK - 1, md5(PAYLOAD[:CHUNK]))])

    def test_chunk_map_ignores_unusable_indexes_and_entries(self):
        self.assertEqual(chunk_map(None), {})
        self.assertEqual(chunk_map([1, 2]), {})
        entry = {"dest": "a.pak", "size": CHUNK, "chunkInfos": chunk_list(PAYLOAD[:CHUNK])}
        index = {
            "resource": [
                "not-a-dict",
                {**entry, "size": "1024"},
                {**entry, "size": True},
                {**entry, "dest": ""},
                {**entry, "size": 0},
                {**entry, "chunkInfos": None},
                {**entry, "dest": "kept.pak"},
            ],
            "groupInfos": ["not-a-group", {"dstFiles": "not-a-list"}],
        }
        self.assertEqual(set(chunk_map(index)), {"kept.pak"})

    def test_file_md5_matches_digest_of_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.bin"
            path.write_bytes(PAYLOAD)
            self.assertEqual(file_md5(path), md5(PAYLOAD))

    def test_bad_chunks_ignores_missing_files_and_bad_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "absent.bin"
            self.assertEqual(bad_chunks(path, chunk_list(PAYLOAD)), [])
            self.assertEqual(bad_chunks(path, "junk"), [])


class FakeResponse:
    """最小的 urlopen 替身：只实现 _fetch_range 用到的 status/headers/read。"""

    def __init__(self, status=206, content_range="", body=b"", read_limit=None):
        self.status = status
        self.headers = {"Content-Range": content_range}
        self._body = body
        self._read_limit = read_limit

    def read(self, size=-1):
        if self._read_limit is not None:
            body, self._read_limit = self._body[: self._read_limit], None
        else:
            body, self._body = self._body, b""
        return body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FetchRangeTests(unittest.TestCase):
    """服务端不配合时的四种放弃：非 206、Content-Range 不符、长度不足、连接出错。"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-chunk-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "f.bin"

    def repair_with(self, response):
        data = bytearray(PAYLOAD)
        data[CHUNK + 1] ^= 0xFF
        self.path.write_bytes(bytes(data))
        with patch("ww_manager.base.chunk_repair.urlopen", return_value=response):
            return repair_file("http://example/f.bin", self.path, chunk_list(PAYLOAD), md5(PAYLOAD))

    def test_non_partial_response_is_refused(self):
        self.assertFalse(self.repair_with(FakeResponse(status=200, body=PAYLOAD)))

    def test_wrong_content_range_is_refused(self):
        response = FakeResponse(content_range="bytes 0-1023/3072", body=PAYLOAD[CHUNK : CHUNK * 2])
        self.assertFalse(self.repair_with(response))

    def test_short_body_is_refused(self):
        response = FakeResponse(content_range=f"bytes {CHUNK}-{CHUNK * 2 - 1}/3072", body=PAYLOAD[CHUNK : CHUNK + 5])
        self.assertFalse(self.repair_with(response))

    def test_url_errors_are_swallowed(self):
        self.path.write_bytes(PAYLOAD)
        data = bytearray(PAYLOAD)
        data[CHUNK + 1] ^= 0xFF
        self.path.write_bytes(bytes(data))
        with patch("ww_manager.base.chunk_repair.urlopen", side_effect=URLError("连接被拒绝")):
            self.assertFalse(repair_file("http://example/f.bin", self.path, chunk_list(PAYLOAD), md5(PAYLOAD)))

    def test_truncated_stream_is_detected(self):
        self.assertFalse(self.repair_with(FakeResponse(content_range="bytes 1024-2047/3072", body=b"")))


class RepairEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ww-chunk-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "f.bin"
        self.chunks = chunk_list(PAYLOAD)

    def corrupt(self, offset: int):
        self.path.write_bytes(PAYLOAD)
        data = bytearray(PAYLOAD)
        data[offset] ^= 0xFF
        self.path.write_bytes(bytes(data))

    def test_invalid_table_or_missing_file_is_refused_before_any_fetch(self):
        with patch("ww_manager.base.chunk_repair._fetch_range") as fetch:
            self.assertFalse(repair_file("http://example/f.bin", self.path, self.chunks))
            self.assertFalse(repair_file("http://example/f.bin", Path(self.root / "absent"), self.chunks))
        fetch.assert_not_called()

    def test_oversized_file_is_left_to_full_download(self):
        self.path.write_bytes(PAYLOAD + b"extra")
        with patch("ww_manager.base.chunk_repair._fetch_range") as fetch:
            self.assertFalse(repair_file("http://example/f.bin", self.path, self.chunks))
        fetch.assert_not_called()

    def test_cancellation_stops_before_writing(self):
        self.corrupt(CHUNK + 3)
        with patch("ww_manager.base.chunk_repair._fetch_range") as fetch, self.assertRaises(KeyboardInterrupt):
            repair_file("http://example/f.bin", self.path, self.chunks, cancelled=lambda: True)
        fetch.assert_not_called()

    def test_chunk_digest_mismatch_aborts_repair(self):
        self.corrupt(CHUNK + 3)
        with patch("ww_manager.base.chunk_repair._fetch_range", return_value=b"\x00" * CHUNK):
            self.assertFalse(repair_file("http://example/f.bin", self.path, self.chunks, md5(PAYLOAD)))

    def test_write_failure_is_reported(self):
        self.corrupt(CHUNK + 3)
        with (
            patch("ww_manager.base.chunk_repair._fetch_range", return_value=PAYLOAD[CHUNK : CHUNK * 2]),
            patch.object(Path, "open", side_effect=OSError("只读")),
        ):
            self.assertFalse(repair_file("http://example/f.bin", self.path, self.chunks, md5(PAYLOAD)))

    def test_whole_digest_mismatch_after_rewrite_warns(self):
        self.corrupt(CHUNK + 3)
        chunk_bytes = PAYLOAD[CHUNK : CHUNK * 2]
        with (
            patch("ww_manager.base.chunk_repair._fetch_range", return_value=chunk_bytes),
            self.assertLogs("WW_Manager", level="WARNING"),
        ):
            self.assertFalse(repair_file("http://example/f.bin", self.path, self.chunks, "0" * 32))

    def test_chunk_rescan_failure_warns_without_whole_digest(self):
        self.corrupt(CHUNK + 3)
        chunk_bytes = PAYLOAD[CHUNK : CHUNK * 2]
        first_digests = [c["md5"] for c in self.chunks]
        first_digests[1] = "0" * 32
        broken = ["0" * 32 for _ in self.chunks]
        with (
            patch("ww_manager.base.chunk_repair._fetch_range", return_value=chunk_bytes),
            patch(
                "ww_manager.base.chunk_repair.verify.scan",
                side_effect=[(md5(PAYLOAD), first_digests), (md5(PAYLOAD), broken)],
            ),
            self.assertLogs("WW_Manager", level="WARNING"),
        ):
            self.assertFalse(repair_file("http://example/f.bin", self.path, self.chunks))

    def test_verified_digest_is_reported_to_caller(self):
        self.corrupt(CHUNK + 3)
        seen = []
        chunk_bytes = PAYLOAD[CHUNK : CHUNK * 2]
        with patch("ww_manager.base.chunk_repair._fetch_range", return_value=chunk_bytes):
            self.assertTrue(
                repair_file(
                    "http://example/f.bin",
                    self.path,
                    self.chunks,
                    md5(PAYLOAD),
                    on_verified=lambda path, digest: seen.append((path, digest)),
                )
            )
        self.assertEqual(seen, [(self.path, md5(PAYLOAD))])


if __name__ == "__main__":
    unittest.main()
