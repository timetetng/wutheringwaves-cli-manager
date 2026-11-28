#!/usr/bin/env python3
"""http 层回归测试：重试策略、gzip、HEAD 与流式落盘。仅访问本地 HTTP。"""

import gzip
import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from ww_manager.base import http
from ww_manager.base.errors import NetworkError

PAYLOAD = json.dumps({"resource": [{"dest": "Client/Content/Paks/common.pak", "size": 4096}]}).encode()
BINARY = os.urandom(300 * 1024)


class StubServer(ThreadingHTTPServer):
    hits: list
    gzip_json: bool
    flaky_remain: int


class StubHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args):
        pass

    def do_HEAD(self):
        assert isinstance(self.server, StubServer)
        self.server.hits.append(("HEAD", self.path))
        if self.path == "/no-head":
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(BINARY)))
        self.end_headers()

    def do_GET(self):
        assert isinstance(self.server, StubServer)
        self.server.hits.append(("GET", self.path))

        if self.path == "/missing":
            self.send_error(404)
            return
        if self.path == "/flaky":
            if self.server.flaky_remain > 0:
                self.server.flaky_remain -= 1
                self.send_error(503)
                return
            body, ctype, extra = PAYLOAD, "application/json", {}
        elif self.path == "/json":
            body, ctype, extra = PAYLOAD, "application/json", {}
        elif self.path == "/binary":
            body, ctype, extra = BINARY, "application/octet-stream", {}
        else:
            self.send_error(404)
            return

        if self.server.gzip_json and ctype == "application/json":
            body = gzip.compress(body)
            extra["Content-Encoding"] = "gzip"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.server = StubServer(("127.0.0.1", 0), StubHandler)
        self.server.hits = []
        self.server.gzip_json = False
        self.server.flaky_remain = 0
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_json_parses_plain_response(self):
        data = http.request_json(f"{self.base}/json") or {}
        self.assertEqual(data["resource"][0]["size"], 4096)

    def test_json_decompresses_gzip(self):
        self.server.gzip_json = True
        data = http.request_json(f"{self.base}/json") or {}
        self.assertEqual(data["resource"][0]["size"], 4096)

    def test_404_is_not_retried(self):
        self.assertIsNone(http.request_json(f"{self.base}/missing"))
        self.assertEqual(len(self.server.hits), 1)

    def test_5xx_is_retried_until_success(self):
        self.server.flaky_remain = 2
        with patch.object(http.time, "sleep"):
            data = http.request_json(f"{self.base}/flaky", retries=3) or {}
        self.assertEqual(data["resource"][0]["size"], 4096)
        self.assertEqual(len(self.server.hits), 3)

    def test_retries_exhausted_returns_none(self):
        self.server.flaky_remain = 5
        with patch.object(http.time, "sleep"):
            self.assertIsNone(http.request_json(f"{self.base}/flaky", retries=2))
        self.assertEqual(len(self.server.hits), 2)

    def test_request_bytes_raises_network_error(self):
        with self.assertRaises(NetworkError):
            http.request_bytes(f"{self.base}/missing", retries=1)

    def test_content_length_uses_head(self):
        self.assertEqual(http.content_length(f"{self.base}/binary"), len(BINARY))

    def test_content_length_none_when_head_rejected(self):
        self.assertIsNone(http.content_length(f"{self.base}/no-head"))

    def test_stream_to_file_writes_and_hashes(self):
        digest = hashlib.sha256()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "nested" / "krpatch"
            written = http.stream_to_file(f"{self.base}/binary", dest, hasher=digest)
            self.assertEqual(written, len(BINARY))
            self.assertEqual(dest.read_bytes(), BINARY)
            self.assertEqual(digest.hexdigest(), hashlib.sha256(BINARY).hexdigest())

    def test_request_range_rejects_200_instead_of_reading_whole_file(self):
        with self.assertRaises(NetworkError):
            http.request_range(f"{self.base}/binary", 0, 1024, retries=1)

    def test_stream_to_file_raises_network_error(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(NetworkError):
            http.stream_to_file(f"{self.base}/missing", Path(tmp) / "x")


if __name__ == "__main__":
    unittest.main()
