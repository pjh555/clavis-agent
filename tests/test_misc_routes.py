from __future__ import annotations

import unittest

from aif.terminal.http_router import HttpRouter
from aif.terminal.misc_routes import MiscRouteDependencies, register_misc_routes


def deps():
    return MiscRouteDependencies(
        skills=lambda: {"ok": True, "skills": []},
        skill_create=lambda n, d, c: (not not n, "name required"),
        skill_set=lambda n, e: (not not n, "name required"),
        captions_state=lambda: {"active": False},
        captions_start=lambda s, t: {"ok": True, "source": s, "target": t},
        captions_stop=lambda: {"ok": True},
        captions_clear=lambda: {"ok": True},
        knowledge_profile=lambda: {"ok": True, "items": []},
        knowledge_search=lambda q: [{"value": q}],
        knowledge_remember=lambda v, d, s, c: {"ok": True, "value": v},
        knowledge_feedback=lambda r, a, d, v: {"ok": True, "action": a})


class MiscRouteTests(unittest.TestCase):
    def setUp(self):
        self.router = HttpRouter()
        register_misc_routes(self.router, deps())

    def test_knowledge_search_query(self):
        r = self.router.dispatch("GET", "/v1/knowledge/search?q=王者", {}, lambda: {})
        self.assertEqual(r.body["items"][0]["value"], "王者")

    def test_captions_start_body(self):
        r = self.router.dispatch("POST", "/v1/captions/start", {},
                                 lambda: {"source": "system", "translate_to": "zh"})
        self.assertEqual(r.body["target"], "zh")

    def test_skill_validation_status(self):
        bad = self.router.dispatch("POST", "/v1/skills/create", {}, lambda: {"name": ""})
        self.assertEqual(bad.status, 400)
        good = self.router.dispatch("POST", "/v1/skills/create", {}, lambda: {"name": "s"})
        self.assertTrue(good.body["ok"])

if __name__ == "__main__":
    unittest.main()
