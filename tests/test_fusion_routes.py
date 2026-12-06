from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from aif.terminal.http_router import HttpRouter
from aif.terminal.tool_permission_routes import (
    ToolPermissionDependencies, register_tool_permission_routes,
)
from aif.tool_permissions import ToolPermissionStore


class FusionRouteTests(unittest.TestCase):
    def test_tool_permission_routes(self):
        with tempfile.TemporaryDirectory() as temp:
            store = ToolPermissionStore(Path(temp) / "aif.sqlite3")
            router = HttpRouter()
            register_tool_permission_routes(
                router, ToolPermissionDependencies(store=lambda: store))
            updated = router.dispatch(
                "POST", "/v1/aif/tool-permissions", {},
                lambda: {"tool": "echo", "mode": "always_allow", "action": "set"})
            self.assertEqual(updated.status, 200)
            snapshot = router.dispatch(
                "GET", "/v1/aif/tool-permissions", {}, lambda: {})
            self.assertEqual(snapshot.body["permissions"][0]["tool"], "echo")
            self.assertEqual(snapshot.body["permissions"][0]["mode"],
                             "always_allow")


if __name__ == "__main__":
    unittest.main()
