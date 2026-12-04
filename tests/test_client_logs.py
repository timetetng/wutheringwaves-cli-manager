"""客户端日志的解密格式：三种明文头部、加密帧、过短输入与非日志内容。"""

import unittest

from ww_manager.game.logs import decrypt_client_log, is_log_encrypted

PLAIN_BODY = b"Log file open, [2026.01.02-10.00.00:123][1] LogInit: Display: hello\n"


def encrypt(plain: bytes, prefix: bytes = b"\x00TP") -> bytes:
    """按格式约定把正文加密：奇数按 0xA5 异或，偶数按 0xEF。

    加密与解密共用同一张表，所以 encrypt 的值必须让「再解一次」还原；
    这是测试自己构造数据的约定，不是实现细节的复述。
    """
    return prefix + bytes(b ^ (0xEF if b % 2 else 0xA5) for b in plain)


class DecryptClientLogTests(unittest.TestCase):
    def test_short_data_is_returned_untouched(self):
        for data in (b"", b"\x00", b"\x00T"):
            self.assertEqual(decrypt_client_log(data), data)

    def test_skips_three_byte_prefix_and_flips_parity(self):
        self.assertEqual(decrypt_client_log(encrypt(b"abc")), b"abc")


class IsLogEncryptedTests(unittest.TestCase):
    def test_short_data_is_not_encrypted(self):
        for data in (b"", b"\x00T"):
            self.assertFalse(is_log_encrypted(data))

    def test_plain_headers_are_detected(self):
        for head in (
            b"Log file open, [2026.01.02-",
            b"[2026.01.02-10.00.00:123]",
            b"\xef\xbb\xbf[2026.01.02-",
        ):
            self.assertFalse(is_log_encrypted(head + PLAIN_BODY), head)

    def test_encrypted_log_is_detected(self):
        frame = encrypt(PLAIN_BODY)
        self.assertTrue(is_log_encrypted(frame))
        self.assertEqual(decrypt_client_log(frame), PLAIN_BODY)

    def test_encrypted_prefix_varies_but_still_detected(self):
        """前 3 字节每次运行都变，解密只看正文，所以换前缀也要认得出。"""
        for prefix in (b"\xef\xbb\xbf", b"\xa5\xf1\xf5", b"\x4a\x1e\x1a"):
            self.assertTrue(is_log_encrypted(encrypt(PLAIN_BODY, prefix)), prefix)

    def test_non_log_content_is_not_encrypted(self):
        self.assertFalse(is_log_encrypted(b"garbage that is definitely not a client log"))


if __name__ == "__main__":
    unittest.main()
