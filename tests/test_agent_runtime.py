from __future__ import annotations

import threading
import time
import unittest

from aif.terminal.runtime import AgentRuntime


class AgentRuntimeTests(unittest.TestCase):
    def test_lazy_singleton(self):
        calls = []
        runtime = AgentRuntime()
        runtime.register("x", lambda: calls.append(1) or object())
        first = runtime.get("x")
        second = runtime.get("x")
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1)

    def test_close_reverse_order(self):
        events = []

        class Resource:
            def __init__(self, name):
                self.name = name

            def close(self):
                events.append(self.name)

        runtime = AgentRuntime()
        runtime.register("first", lambda: Resource("first"))
        runtime.register("second", lambda: Resource("second"))
        runtime.get("first")
        runtime.get("second")
        self.assertEqual(runtime.close(), ["second", "first"])
        self.assertEqual(events, ["second", "first"])

    def test_concurrent_get_builds_factory_once(self):
        calls = []
        lock = threading.Lock()

        def factory():
            time.sleep(0.05)
            with lock:
                calls.append(1)
            return object()

        runtime = AgentRuntime()
        runtime.register("x", factory)
        results = []

        def worker():
            results.append(runtime.get("x"))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(item is results[0] for item in results))

    def test_cannot_reregister_initialized(self):
        runtime = AgentRuntime()
        runtime.register("x", lambda: object())
        runtime.get("x")
        with self.assertRaises(RuntimeError):
            runtime.register("x", lambda: object())

    def test_close_disposes_a_factory_result_that_arrives_late(self):
        runtime = AgentRuntime()
        entered, release, closed = (threading.Event() for _ in range(3))
        errors = []

        class Resource:
            def close(self):
                closed.set()

        def build():
            entered.set()
            release.wait(2)
            return Resource()

        def get():
            try:
                runtime.get("x")
            except RuntimeError as error:
                errors.append(error)

        runtime.register("x", build)
        thread = threading.Thread(target=get)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            runtime.close()
        finally:
            release.set()
            thread.join(2)
        self.assertTrue(closed.is_set())
        self.assertEqual(len(errors), 1)
        with self.assertRaises(RuntimeError):
            runtime.get("x")


if __name__ == "__main__":
    unittest.main()
