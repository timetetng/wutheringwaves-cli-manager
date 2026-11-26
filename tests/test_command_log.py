"""`ww log`：日志里的抽卡链接提取（明文/加密/无链接/无文件）。"""

import tempfile
import unittest
from pathlib import Path

from ww_manager.commands import log as log_commands

LINK = "https://aki-gm-resources.aki-game.com/aki/gacha/index.html#/record?svr_id=76402&record_id=abc"


def encrypt(plain: bytes, prefix: bytes = b"\x00TP") -> bytes:
    return prefix + bytes(b ^ (0xEF if b % 2 else 0xA5) for b in plain)


class GachaUrlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.log_file = log_commands.client_log_path(self.root)
        self.log_file.parent.mkdir(parents=True)

    def test_log_path_is_fixed_under_client_saved(self):
        self.assertEqual(self.log_file, self.root / "Client/Saved/Logs/Client.log")

    def test_missing_file_yields_none(self):
        self.assertIsNone(log_commands.gacha_url(self.log_file))

    def test_link_in_plaintext_log(self):
        body = f'Log file open, [2026.01.02-10.00.00:123][1]LogHttp: url="{LINK}"\n'
        self.log_file.write_text(body, encoding="utf-8")
        self.assertEqual(log_commands.gacha_url(self.log_file), LINK)

    def test_link_in_encrypted_log(self):
        body = f"Log file open, [2026.01.02-10.00.00:123][1]LogHttp: url={LINK}\n"
        self.log_file.write_bytes(encrypt(body.encode("utf-8")))
        self.assertEqual(log_commands.gacha_url(self.log_file), LINK)

    def test_first_matching_line_wins(self):
        other = "https://aki-gm-resources.aki-game.com/aki/gacha/index.html#/record?record_id=second"
        body = f'[2026.01.02-10.00.00:1] url="{LINK}"\n[2026.01.02-10.00.01:2] url="{other}"\n'
        self.log_file.write_text(body, encoding="utf-8")
        self.assertEqual(log_commands.gacha_url(self.log_file), LINK)

    def test_log_without_marker_yields_none(self):
        self.log_file.write_text("[2026.01.02-10.00.00:1] nothing interesting\n", encoding="utf-8")
        self.assertIsNone(log_commands.gacha_url(self.log_file))

    def test_garbage_bytes_do_not_raise(self):
        self.log_file.write_bytes(b"Log file open, \xff\xfe" + bytes(range(256)))
        self.assertIsNone(log_commands.gacha_url(self.log_file))


if __name__ == "__main__":
    unittest.main()
