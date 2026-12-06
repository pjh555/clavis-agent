from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.terminal.auth import TokenAuth


class TokenAuthTests(unittest.TestCase):
    def test_disabled_allows_everything(self):
        with tempfile.TemporaryDirectory() as temp:
            auth = TokenAuth(Path(temp) / "api-token", enabled=False)
            self.assertTrue(auth.authorized({}))
            self.assertTrue(auth.enabled() is False)

    def test_enabled_requires_matching_token(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "api-token"
            auth = TokenAuth(path, enabled=True)
            token = auth.token()
            self.assertTrue(token)
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(auth.authorized({"Authorization": "Bearer " + token}))
            self.assertTrue(auth.authorized({"X-Clavis-Token": token}))
            self.assertFalse(auth.authorized({"Authorization": "Bearer wrong"}))
            self.assertFalse(auth.authorized({}))

    def test_token_is_stable_across_instances(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "api-token"
            first = TokenAuth(path, enabled=True).token()
            second = TokenAuth(path, enabled=True).token()
            self.assertEqual(first, second)

    def test_enabled_callable_is_respected(self):
        with tempfile.TemporaryDirectory() as temp:
            flag = {"enabled": False}
            auth = TokenAuth(Path(temp) / "api-token",
                             enabled=lambda: flag["enabled"])
            self.assertTrue(auth.authorized({}))
            flag["enabled"] = True
            self.assertFalse(auth.authorized({}))
            self.assertTrue(auth.authorized({"X-Clavis-Token": auth.token()}))


if __name__ == "__main__":
    unittest.main()
