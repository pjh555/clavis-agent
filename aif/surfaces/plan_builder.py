"""Build AIP ActionPlans from structured intents and app-agent profiles.

This is the planning layer between the intent grammar (what the user wants)
and the unified PlanRuntime (permissions, checkpoints, resume).  Plans use explicit step
ids and dataflow placeholders such as ``{search.0.url}`` so a later
step can consume an earlier step's observation without ad-hoc shared state.
"""
from __future__ import annotations

from typing import Any

from ..protocol import ActionPlan, ActionStep
from .action_grammar import ActionIntent
from .apps import AppIdentity, app_profile


def build_plan(intent: ActionIntent, identity: AppIdentity) -> ActionPlan | None:
    profile = app_profile(identity)
    tools = set(profile["tools"])
    steps: list[ActionStep] = []

    if intent.verb == "howto":
        topic = intent.app_ref or identity.name
        query = (f"{topic} 新手攻略 怎么玩" if identity.category == "gaming"
                 else str(intent.slots.get("query") or intent.raw))
        steps = [
            ActionStep(step_id="search", capability="web_search",
                       arguments={"query": query, "limit": 5}, label="搜索攻略"),
            ActionStep(step_id="open", capability="open_url",
                       arguments={"url": "{search.0.url}"},
                       depends_on=["search"], label="打开攻略页"),
        ]
    elif intent.verb == "search":
        query = str(intent.slots.get("query") or intent.raw)
        steps = [
            ActionStep(step_id="search", capability="web_search",
                       arguments={"query": query, "limit": 5}, label="搜索"),
            ActionStep(step_id="open", capability="open_url",
                       arguments={"url": "{search.0.url}"},
                       depends_on=["search"], label="打开结果"),
        ]
    elif intent.verb in ("open", "play", "operate"):
        steps = [ActionStep(step_id="app", capability="app_task",
                            arguments={"goal": intent.raw, "max_steps": 8},
                            label="执行应用目标")]
    elif intent.verb == "screenshot":
        steps = [ActionStep(step_id="capture", capability="capture_screen",
                            arguments={}, label="截图")]
    elif intent.verb == "annotate" and identity.category in ("docs", "coding"):
        steps = [ActionStep(step_id="annotate", capability="annotate_document",
                            arguments={"goal": intent.raw}, label="标注重点")]

    raw_steps = steps
    steps = [step for step in raw_steps if step.capability in tools]
    if not steps:
        # Per-app toolsets must not silently disable a generic user intent.
        generic = {"web_search", "open_url", "app_task", "capture_screen"}
        steps = [step for step in raw_steps if step.capability in generic]
    if not steps:
        return None
    return ActionPlan(
        goal=intent.raw, steps=steps,
        policy={"plan_style": profile["plan_style"], "observation": profile["observation"]},
        meta={"verb": intent.verb, "app": identity.name, "tone": profile["tone"],
              "confidence": intent.confidence})
