from __future__ import annotations

import unittest

from aif.terminal.http_security import is_loopback_host, is_trusted_origin


class HttpSecurityTests(unittest.TestCase):
    def test_loopback_hosts_are_trusted(self):
        self.assertTrue(is_loopback_host("localhost"))
        self.assertTrue(is_loopback_host("127.0.0.1"))
        self.assertTrue(is_loopback_host("::1"))
        self.assertTrue(is_trusted_origin("http://localhost:8765"))
        self.assertTrue(is_trusted_origin("https://127.0.0.1"))

    def test_non_browser_client_without_origin_is_trusted(self):
        self.assertTrue(is_trusted_origin(None))
        self.assertTrue(is_trusted_origin(""))

    def test_remote_or_opaque_origins_are_rejected(self):
        self.assertFalse(is_trusted_origin("https://example.com"))
        self.assertFalse(is_trusted_origin("https://localhost.example.com"))
        self.assertFalse(is_trusted_origin("null"))
        self.assertFalse(is_trusted_origin("file:///tmp/client.html"))


if __name__ == "__main__":
    unittest.main()
