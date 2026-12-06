from __future__ import annotations

import unittest

from aif.terminal.http_router import HttpRouter
from aif.terminal.surface_routes import (
    SurfaceRouteDependencies, register_surface_routes,
)


def handlers():
    return {
        "POST /v1/text/analyze": lambda b: (200 if b.get("text") else 400,
                                            {"text": b.get("text", "")}),
        "POST /v1/files/analyze": lambda b: (200, {"files": b.get("paths", [])}),
        "GET /v1/activity/summary": lambda b: (200, {"hours": b.get("hours")}),
    }


class SurfaceRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_surface_routes(self.router, SurfaceRouteDependencies(handlers()))

    def test_status_mapping(self):
        ok = self.router.dispatch("POST", "/v1/text/analyze", {},
                                  lambda: {"text": "hello"})
        bad = self.router.dispatch("POST", "/v1/text/analyze", {}, lambda: {})
        self.assertEqual(ok.status, 200)
        self.assertEqual(bad.status, 400)

    def test_body_is_passed_to_adapter(self):
        r = self.router.dispatch("POST", "/v1/files/analyze", {},
                                 lambda: {"paths": ["/tmp/a"]})
        self.assertEqual(r.body["files"], ["/tmp/a"])

    def test_get_query_is_passed_to_adapter(self):
        r = self.router.dispatch(
            "GET", "/v1/activity/summary?hours=1", {}, lambda: {})
        self.assertEqual(r.body["hours"], "1")

    def test_unregistered_path_stays_unmatched(self):
        self.assertIsNone(
            self.router.dispatch("POST", "/v1/image/analyze", {}, lambda: {}))


if __name__ == "__main__":
    unittest.main()
