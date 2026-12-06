from __future__ import annotations

import io
import unittest
import urllib.error
from unittest import mock

from aif import transport


class _Response:
    status = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, body: bytes = b'{"ok": true}'):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _limit: int):
        return self._body


class TransportRetryTests(unittest.TestCase):
    def test_retry_after_429_then_success(self):
        error = urllib.error.HTTPError(
            "http://example.test", 429, "rate limited",
            {"Retry-After": "0"}, io.BytesIO(b"slow down"))
        calls = []
        def fake_urlopen(*args, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise error
            return _Response()

        with mock.patch.object(transport.urllib.request, "urlopen",
                               side_effect=fake_urlopen):
            response = transport.request(
                "GET", "http://example.test", retries=1,
                sleep=lambda _: None)
        self.assertEqual(response.status, 200)
        self.assertEqual(len(calls), 2)

    def test_non_retryable_error_fails_once(self):
        error = urllib.error.HTTPError(
            "http://example.test", 400, "bad request", {}, io.BytesIO(b"bad"))
        with mock.patch.object(transport.urllib.request, "urlopen",
                               side_effect=error) as opened:
            with self.assertRaises(transport.TransportError):
                transport.request("GET", "http://example.test", retries=2,
                                  sleep=lambda _: None)
        self.assertEqual(opened.call_count, 1)


if __name__ == "__main__":
    unittest.main()
