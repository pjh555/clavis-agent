"""Model router: model-agnostic ordered fallback with provider health."""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field, replace
from typing import Callable, Iterable

from .base import ModelProvider, ModelReply, ModelRequest, ProviderError


@dataclass
class ProviderHealth:
    failures: int = 0
    cooldown_until: float = 0.0
    last_error: str = ""

    def as_dict(self) -> dict:
        return {"failures": self.failures,
                "cooldown_until": round(self.cooldown_until, 3),
                "last_error": self.last_error}


@dataclass
class ModelRouter:
    providers: dict[str, ModelProvider] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    default: str = ""
    failure_threshold: int = 2
    cooldown_seconds: float = 30.0
    clock: Callable[[], float] = time.monotonic
    _health: dict[str, ProviderHealth] = field(default_factory=dict,
                                               init=False, repr=False)
    _bound: dict[tuple[str, str], ModelProvider] = field(
        default_factory=dict, init=False, repr=False)
    _factories: dict[str, Callable[[str], ModelProvider]] = field(
        default_factory=dict, init=False, repr=False)

    def add(self, name: str, provider: ModelProvider, *, primary: bool = False) -> None:
        self.providers[name] = provider
        self._health.setdefault(name, ProviderHealth())
        if name in self.order:
            self.order.remove(name)
        if primary:
            self.order.insert(0, name)
            self.default = name
        else:
            self.order.append(name)
            if not self.default:
                self.default = name

    def add_factory(self, name: str,
                    factory: Callable[[str], ModelProvider]) -> None:
        self._factories[name] = factory

    def get(self, name: str = "") -> ModelProvider | None:
        return self.providers.get(name or self.default)

    def _record_failure(self, name: str, error: ProviderError) -> None:
        health = self._health.setdefault(name, ProviderHealth())
        health.last_error = str(error)[:300]
        retryable = bool(getattr(error, "retryable", False))
        status = int(getattr(error, "status", 0) or 0)
        if not (retryable or status == 429 or status >= 500 or status == 0):
            return
        health.failures += 1
        if health.failures >= max(1, int(self.failure_threshold)):
            health.cooldown_until = self.clock() + max(1.0, self.cooldown_seconds)

    def _record_success(self, name: str) -> None:
        self._health[name] = ProviderHealth()

    def _provider_for(self, name: str, model: str) -> ModelProvider | None:
        provider = self.providers.get(name)
        if provider is None:
            return None
        model = str(model or "").strip()
        if not model:
            return provider
        bind = getattr(provider, "bind_model", None)
        key = (name, model)
        bound = self._bound.get(key)
        if bound is not None:
            return bound
        if callable(bind):
            try:
                bound = bind(model)
            except Exception:
                bound = provider
        elif hasattr(provider, "model"):
            # Generic adapter for providers that expose a model attribute but
            # do not implement bind_model().  Request-level model remains the
            # fallback if copying fails.
            try:
                bound = copy.copy(provider)
                bound.model = model
            except Exception:
                bound = provider
        elif name in self._factories:
            try:
                bound = self._factories[name](model)
            except Exception:
                bound = provider
        else:
            bound = provider
        self._bound[key] = bound
        return bound

    def complete(self, request: ModelRequest, *, prefer: str = "",
                 model: str = "") -> ModelReply:
        model = str(model or request.model or "").strip()
        order = list(self.order)
        if prefer and prefer in self.providers:
            order = [prefer] + [name for name in order if name != prefer]
        now = self.clock()
        ready = [name for name in order
                 if self._health.get(name, ProviderHealth()).cooldown_until <= now]
        # If every provider is cooling down, make one last attempt instead of
        # failing the turn deterministically.
        candidates = ready or order
        errors: list[str] = []
        for name in candidates:
            provider = self._provider_for(name, model)
            if provider is None:
                continue
            try:
                reply = provider.complete(
                    replace(request, model=model) if model else request)
                self._record_success(name)
                return reply
            except ProviderError as error:
                self._record_failure(name, error)
                errors.append(f"{name}: {error}")
                continue
            except Exception as error:
                self._record_failure(
                    name, ProviderError(str(error), retryable=True))
                errors.append(f"{name}: {error}")
                continue
        raise ProviderError("；".join(errors) or "没有可用的模型供应商")

    def stream(self, request: ModelRequest, *, prefer: str = "",
               model: str = ""):
        """Yield provider stream events, falling back before the first delta."""
        model = str(model or request.model or "").strip()
        order = list(self.order)
        if prefer and prefer in self.providers:
            order = [prefer] + [name for name in order if name != prefer]
        now = self.clock()
        ready = [name for name in order
                 if self._health.get(name, ProviderHealth()).cooldown_until <= now]
        candidates = ready or order
        errors: list[str] = []
        for name in candidates:
            provider = self._provider_for(name, model)
            if provider is None:
                continue
            emitted = False
            bound_request = replace(request, model=model) if model else request
            try:
                streamer = getattr(provider, "stream", None)
                events = (streamer(bound_request) if callable(streamer)
                          else ({"type": "done",
                                 "reply": provider.complete(bound_request)},))
                for event in events:
                    emitted = True
                    yield event
                self._record_success(name)
                return
            except ProviderError as error:
                self._record_failure(name, error)
                errors.append(f"{name}: {error}")
                if emitted:
                    raise
                continue
            except Exception as error:
                self._record_failure(
                    name, ProviderError(str(error), retryable=True))
                errors.append(f"{name}: {error}")
                if emitted:
                    raise ProviderError(str(error), retryable=True) from error
                continue
        raise ProviderError("；".join(errors) or "没有可用的模型供应商")

    def capabilities(self) -> dict:
        return {name: provider.capabilities().to_dict()
                for name, provider in self.providers.items()}

    def health(self) -> dict:
        return {name: self._health.get(name, ProviderHealth()).as_dict()
                for name in self.order}

    def reset_health(self) -> None:
        self._health = {name: ProviderHealth() for name in self.order}
