from __future__ import annotations

import unittest

from aif.terminal.document_routes import (
    DocumentRouteDependencies, register_document_routes,
)
from aif.terminal.http_router import HttpRouter


def deps():
    return DocumentRouteDependencies(
        annotations_state=lambda: {"active": False},
        annotations_clear=lambda: {"ok": True, "state": {}},
        office_status=lambda: (200, {"ok": True}),
        annotate=lambda body: (200 if body.get("goal") else 400,
                               {"ok": bool(body.get("goal"))}),
        writing_assist=lambda body: (200 if body.get("instruction") else 400,
                                     {"ok": bool(body.get("instruction"))}))


class DocumentRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_document_routes(self.router, deps())

    def test_get_contracts(self):
        self.assertFalse(self.router.dispatch("GET", "/v1/document/annotations", {},
                                              lambda: {}).body["active"])
        self.assertTrue(self.router.dispatch("GET", "/v1/office/status", {},
                                             lambda: {}).body["ok"])

    def test_annotate_status_mapping(self):
        ok = self.router.dispatch("POST", "/v1/document/annotate", {}, lambda: {"goal": "x"})
        bad = self.router.dispatch("POST", "/v1/document/annotate", {}, lambda: {})
        self.assertEqual(ok.status, 200)
        self.assertEqual(bad.status, 400)

    def test_writing_assist(self):
        r = self.router.dispatch("POST", "/v1/writing/assist", {},
                                 lambda: {"instruction": "续写"})
        self.assertTrue(r.body["ok"])


if __name__ == "__main__":
    unittest.main()
