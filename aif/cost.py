"""Token cost accounting for plans and turns."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass
class CostTracker:
    prices: dict[str, dict[str, float]] = field(default_factory=dict)
    default_model: str = "default"

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None) -> "CostTracker":
        config = config if isinstance(config, Mapping) else {}
        aif = config.get("aif") if isinstance(config.get("aif"), Mapping) else {}
        raw = aif.get("cost") if isinstance(aif.get("cost"), Mapping) else {}
        prices = {}
        for model, value in (raw.get("prices") or {}).items():
            if isinstance(value, Mapping):
                prices[str(model)] = {
                    key: float(value.get(key) or 0.0)
                    for key in ("prompt_per_1k", "completion_per_1k",
                                "cached_per_1k")
                }
        return cls(prices=prices,
                   default_model=str(raw.get("default_model") or "default"))

    def calculate(self, usage: Mapping[str, Any] | None,
                  model: str = "") -> float:
        usage = usage if isinstance(usage, Mapping) else {}
        price = self.prices.get(str(model or self.default_model)
                                or self.default_model)
        if not price:
            return 0.0
        prompt = float(usage.get("prompt_tokens") or 0)
        completion = float(usage.get("completion_tokens") or 0)
        cached = float(usage.get("cached_tokens") or 0)
        billable_prompt = max(0.0, prompt - cached)
        return (billable_prompt / 1000.0
                * float(price.get("prompt_per_1k") or 0.0)
                + cached / 1000.0
                * float(price.get("cached_per_1k") or 0.0)
                + completion / 1000.0
                * float(price.get("completion_per_1k") or 0.0))

    def apply(self, metrics: dict[str, Any], *, model: str = "") -> dict[str, Any]:
        usage = metrics.get("usage")
        if isinstance(usage, Mapping) and usage:
            metrics["cost_usd"] = round(self.calculate(usage, model), 6)
            metrics["cost_model"] = str(model or self.default_model)
        return metrics
