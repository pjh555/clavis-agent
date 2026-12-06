from __future__ import annotations

import unittest

from aif.terminal.execution_routes import (
    ExecutionRouteDependencies, register_execution_routes,
)
from aif.terminal.http_router import HttpRouter


class ExecutionRouteTests(unittest.TestCase):
    def test_execution_routes_are_registered(self):
        router = HttpRouter()
        register_execution_routes(router, ExecutionRouteDependencies(
            runs=lambda task_id, limit: [],
            run=lambda run_id: None,
            replay=lambda run_id: None,
            fork=lambda run_id, task_id, persist: None,
        ))
        routes = set(router.routes())
        self.assertIn(("GET", "/v1/aif/execution-runs"), routes)
        self.assertIn(("GET", "/v1/aif/execution-runs/{run_id}"), routes)
        self.assertIn(("GET", "/v1/aif/execution-runs/{run_id}/replay"), routes)
        self.assertIn(("POST", "/v1/aif/execution-runs/{run_id}/fork"), routes)


if __name__ == "__main__":
    unittest.main()
