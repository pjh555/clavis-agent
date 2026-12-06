from __future__ import annotations

import unittest

from aif.terminal.http_router import HttpRouter, json_response


class HttpRouterTests(unittest.TestCase):
    def test_exact_route_parses_query_without_loading_body(self):
        router = HttpRouter()
        router.add("GET", "/items", lambda request: json_response({
            "query": request.query_one("q"), "header": request.header("X-Test")
        }))
        body_calls = []

        response = router.dispatch(
            "GET", "/items?q=hello%20world", {"x-test": "value"},
            lambda: body_calls.append(True) or {"unused": True},
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, {"query": "hello world", "header": "value"})
        self.assertEqual(body_calls, [])

    def test_template_route_decodes_params_and_loads_body_once(self):
        router = HttpRouter()
        router.add("POST", "/tasks/{task_id}/{action}", lambda request: json_response({
            "task": request.params["task_id"],
            "action": request.params["action"],
            "first": request.json(),
            "second": request.json(),
        }))
        calls = []

        response = router.dispatch(
            "POST", "/tasks/a%20b/resume", {}, lambda: calls.append(True) or {"ok": True}
        )

        self.assertEqual(response.body["task"], "a b")
        self.assertEqual(response.body["first"], {"ok": True})
        self.assertEqual(response.body["second"], {"ok": True})
        self.assertEqual(len(calls), 1)

    def test_unmatched_method_does_not_consume_body(self):
        router = HttpRouter()
        router.add("GET", "/health", lambda _request: json_response({"ok": True}))
        calls = []

        response = router.dispatch("POST", "/health", {}, lambda: calls.append(True) or {})

        self.assertIsNone(response)
        self.assertEqual(calls, [])

    def test_duplicate_route_is_rejected(self):
        router = HttpRouter()
        router.add("GET", "/health", lambda _request: json_response({}))
        with self.assertRaises(ValueError):
            router.add("GET", "/health", lambda _request: json_response({}))


if __name__ == "__main__":
    unittest.main()
