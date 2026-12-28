"""Model router: model-agnostic ordered fallback with provider health."""
from __future__ import annotations

import copy
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable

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

    @staticmethod
    def _check_cancelled(request: ModelRequest) -> None:
        signal = request.options.get("cancellation")
        if isinstance(signal, threading.Event) and signal.is_set():
            raise ProviderError("turn cancelled")

    def _record_failure(self, name: str, error: Exception, request: ModelRequest) -> ProviderError:
        # User interruption must not trigger fallback or penalize provider health.
        self._check_cancelled(request)
        if not isinstance(error, ProviderError):
            error = ProviderError(str(error), retryable=True)
        health = self._health.setdefault(name, ProviderHealth())
        health.last_error = str(error)[:300]
        if error.retryable or error.status in (0, 429) or error.status >= 500:
            health.failures += 1
            if health.failures >= max(1, int(self.failure_threshold)):
                health.cooldown_until = self.clock() + max(1.0, self.cooldown_seconds)
        return error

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

    def _candidates(self, request: ModelRequest, prefer: str, model: str):
        model = str(model or request.model or "").strip()
        order = list(self.order)
        if prefer and prefer in self.providers:
            order = [prefer] + [name for name in order if name != prefer]
        now = self.clock()
        ready = [name for name in order
                 if self._health.get(name, ProviderHealth()).cooldown_until <= now]
        # If every provider is cooling down, make one last attempt instead of
        # failing the turn deterministically.
        for name in ready or order:
            self._check_cancelled(request)
            provider = self._provider_for(name, model)
            if provider is not None:
                yield name, provider, replace(request, model=model) if model else request

    @staticmethod
    def _failure(errors: list[tuple[str, ProviderError]]) -> ProviderError:
        # A single rejection can be handled by the caller (e.g. text-only
        # retry). Do not infer one provider's status from mixed failures.
        message = "；".join(f"{name}: {error}" for name, error in errors)
        return ProviderError(message or "没有可用的模型供应商",
                             status=errors[0][1].status if len(errors) == 1 else 0)

    def complete(self, request: ModelRequest, *, prefer: str = "",
                 model: str = "") -> ModelReply:
        errors = []
        for name, provider, bound in self._candidates(request, prefer, model):
            try:
                reply = provider.complete(bound)
            except Exception as exc:
                error = self._record_failure(name, exc, request)
                errors.append((name, error))
            else:
                self._record_success(name)
                return reply
        raise self._failure(errors)

    def stream(self, request: ModelRequest, *, prefer: str = "",
               model: str = ""):
        """Yield provider stream events, falling back before the first delta."""
        errors = []
        for name, provider, bound in self._candidates(request, prefer, model):
            emitted = False
            try:
                streamer = getattr(provider, "stream", None)
                events = (streamer(bound) if callable(streamer)
                          else ({"type": "done", "reply": provider.complete(bound)},))
                for event in events:
                    emitted = True
                    yield event
            except Exception as exc:
                error = self._record_failure(name, exc, request)
                if emitted:
                    raise error
                errors.append((name, error))
            else:
                self._record_success(name)
                return
        raise self._failure(errors)

    def capabilities(self) -> dict:
        return {name: provider.capabilities().to_dict()
                for name, provider in self.providers.items()}

    def health(self) -> dict:
        return {name: self._health.get(name, ProviderHealth()).as_dict()
                for name in self.order}

    def reset_health(self) -> None:
        self._health = {name: ProviderHealth() for name in self.order}
