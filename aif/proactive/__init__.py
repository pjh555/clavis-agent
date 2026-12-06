"""Proactive runtime: OODA loop with fast triage.

Design references (verified on GitHub 2026-11):
- mmorris35/restless: observe → orient → decide → act → repeat; observation is
  the default state, waiting is the fallback; observer plugins + scorer + state.
- kuro-agent/mushi: System 1 fast triage (hard rules + cheap model) decides
  whether a full System 2 OODA cycle is worth running; critical events bypass
  triage via hard rules.
- joonspk-research/genagents: reflections are written back to memory and feed
  the next cycle instead of being one-off text.
"""
from .actions import ActOutcome, ActRequest, ProactiveActionPolicy, ProactiveActuator
from .loop import (
    ActionDecision,
    CompositeObserver,
    Observation,
    Observer,
    ProactiveLoop,
    Triage,
    TriageEngine,
    LoopState,
)

__all__ = [
    "ActionDecision", "CompositeObserver", "Observation", "Observer",
    "ProactiveLoop", "Triage", "TriageEngine", "LoopState",
    "ActOutcome", "ActRequest", "ProactiveActionPolicy", "ProactiveActuator",
]
