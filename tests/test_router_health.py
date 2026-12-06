from __future__ import annotations

import unittest

from aif.cognitive.base import ModelReply, ModelRequest, ProviderError
from aif.cognitive.router import ModelRouter


class _Provider:
    def __init__(self, name: str, failures: int = 0):
        self.name = name
        self.failures = failures
        self.calls = 0

    def complete(self, request):
        self.calls += 1
        if self.calls <= self.failures:
            raise ProviderError("busy", status=429, retryable=True)
        return ModelReply(text=self.name)

    def capabilities(self):
        return type("Caps", (), {"to_dict": lambda self: {}})()


class RouterHealthTests(unittest.TestCase):
    def test_failed_provider_is_cooled_down(self):
        now = [100.0]
        primary = _Provider("primary", failures=2)
        fallback = _Provider("fallback")
        router = ModelRouter(failure_threshold=1, cooldown_seconds=30,
                             clock=lambda: now[0])
        router.add("primary", primary, primary=True)
        router.add("fallback", fallback)
        first = router.complete(ModelRequest(messages=[]))
        self.assertEqual(first.text, "fallback")
        self.assertEqual(primary.calls, 1)
        self.assertGreater(router.health()["primary"]["cooldown_until"], now[0])
        # While cooling down, primary is skipped entirely.
        second = router.complete(ModelRequest(messages=[]))
        self.assertEqual(second.text, "fallback")
        self.assertEqual(primary.calls, 1)
        # After the cooldown it is tried again.
        now[0] += 31
        primary.failures = 0
        third = router.complete(ModelRequest(messages=[]))
        self.assertEqual(third.text, "primary")
        self.assertEqual(primary.calls, 2)

    def test_prefer_selects_named_provider(self):
        primary = _Provider("primary")
        fallback = _Provider("fallback")
        router = ModelRouter(clock=lambda: 0.0)
        router.add("primary", primary, primary=True)
        router.add("fallback", fallback)
        self.assertEqual(router.complete(
            ModelRequest(messages=[]), prefer="fallback").text, "fallback")
        self.assertEqual(primary.calls, 0)
        self.assertEqual(fallback.calls, 1)

    def test_router_binds_model_without_request_support(self):
        class Bound:
            def __init__(self, model):
                self.model = model
                self.calls = 0
            def complete(self, request):
                self.calls += 1
                return ModelReply(text=self.model)
            def capabilities(self):
                return type("C", (), {"to_dict": lambda self: {}})()

        class Base(Bound):
            def __init__(self):
                super().__init__("base")
                self.bound = []
            def bind_model(self, model):
                bound = Bound(model)
                self.bound.append(bound)
                return bound

        base = Base()
        router = ModelRouter(clock=lambda: 0.0)
        router.add("base", base, primary=True)
        result = router.complete(ModelRequest(messages=[], model="special"))
        self.assertEqual(result.text, "special")
        self.assertEqual(base.calls, 0)
        self.assertEqual(len(base.bound), 1)
        self.assertEqual(base.bound[0].calls, 1)

    def test_router_copies_plain_provider_for_model_override(self):
        class Plain:
            def __init__(self):
                self.model = "base"
            def complete(self, request):
                return ModelReply(text=self.model)
            def capabilities(self):
                return type("C", (), {"to_dict": lambda self: {}})()

        router = ModelRouter(clock=lambda: 0.0)
        router.add("plain", Plain(), primary=True)
        result = router.complete(ModelRequest(messages=[], model="special"))
        self.assertEqual(result.text, "special")

    def test_router_factory_handles_provider_without_model(self):
        class Plain:
            def complete(self, request):
                return ModelReply(text="plain")
            def capabilities(self):
                return type("C", (), {"to_dict": lambda self: {}})()

        class Bound:
            def __init__(self, model):
                self.model = model
                self.calls = 0
            def complete(self, request):
                self.calls += 1
                return ModelReply(text=self.model)
            def capabilities(self):
                return type("C", (), {"to_dict": lambda self: {}})()

        bound = Bound("special")
        router = ModelRouter(clock=lambda: 0.0)
        router.add("plain", Plain(), primary=True)
        router.add_factory("plain", lambda model: bound)
        result = router.complete(ModelRequest(messages=[], model="special"))
        self.assertEqual(result.text, "special")
        self.assertEqual(bound.calls, 1)

    def test_success_resets_health(self):
        primary = _Provider("primary", failures=1)
        fallback = _Provider("fallback")
        router = ModelRouter(failure_threshold=5, clock=lambda: 10.0)
        router.add("primary", primary, primary=True)
        router.add("fallback", fallback)
        self.assertEqual(router.complete(ModelRequest(messages=[])).text, "fallback")
        self.assertEqual(router.health()["primary"]["failures"], 1)
        self.assertEqual(router.complete(ModelRequest(messages=[])).text, "primary")
        self.assertEqual(router.health()["primary"]["failures"], 0)


if __name__ == "__main__":
    unittest.main()
