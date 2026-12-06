"""Safe proactive action policy, bound to the shared plan runtime.

Automatic execution is deliberately narrower than the capability registry:
only low-risk, reversible actions may run without a user approval.  Everything
else becomes an approval request, and a cancel flag stops queued work.

The actual action is a one-node ``TaskPlan`` executed by ``PlanRuntime`` through
``PlanNodeExecutor``; this module no longer owns a second execute/verify loop.
"""
from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from ..planning import Budget, NodeKind, PlanNode, PlanNodeExecutor, PlanRuntime, TaskPlan
from ..planning.runtime import NodeResult

AUTO_ALLOWED = frozenset({
    "focus_window", "list_windows", "list_monitors", "list_installed_apps",
    "list_audio_devices", "read_focused_app_text",
    "get_clipboard", "web_search", "read_url", "open_url",
})
NEVER_AUTO = frozenset({
    "run_shell", "send_file_to_device", "pull_file_from_device",
    "receive_files_from_phone", "manage_mcp", "manage_skill",
    "app_task", "android_semantic", "android_tap", "android_input_text",
    "android_keyevent", "android_swipe", "create_document", "office_insert_text",
    "office_insert_table", "office_insert_image", "office_edit_selected_image",
})
_DESTRUCTIVE = ("删除", "支付", "购买", "转账", "发送", "卸载", "授权",
                "delete", "pay", "buy", "send", "uninstall", "transfer")


@dataclass(frozen=True)
class ActRequest:
    capability: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    risk: str = "low"
    benefit: str = ""
    reversible: bool | None = None
    value: float = 0.5


@dataclass(frozen=True)
class ActOutcome:
    capability: str
    status: str          # executed | approval | denied | cancelled | failed | unverified
    result: Mapping[str, Any] = field(default_factory=dict)
    error: str = ""
    assessment: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {"capability": self.capability, "status": self.status,
                "result": dict(self.result), "error": self.error,
                "assessment": dict(self.assessment)}


@dataclass(frozen=True)
class ActionAssessment:
    decision: str        # auto | approval | deny
    score: float
    risk: str
    benefit: str
    reversible: bool
    reason: str

    def as_dict(self) -> dict:
        return {"decision": self.decision, "score": round(self.score, 3),
                "risk": self.risk, "benefit": self.benefit,
                "reversible": self.reversible, "reason": self.reason}


class ProactiveActionPolicy:
    def assess(self, request: ActRequest) -> ActionAssessment:
        capability = str(request.capability or "")
        text = " ".join((capability, str(dict(request.arguments)))).casefold()
        destructive = any(word in text for word in _DESTRUCTIVE)
        risk = "high" if destructive or str(request.risk).lower() in (
            "high", "critical") else ("medium" if str(request.risk).lower() == "medium"
                                      else "low")
        reversible = (bool(request.reversible) if request.reversible is not None
                      else capability in AUTO_ALLOWED and not destructive)
        benefit = str(request.benefit or "").strip() or (
            "读取状态" if capability in AUTO_ALLOWED else "推进用户目标")
        score = max(0.0, min(1.0, float(request.value)))
        if capability in AUTO_ALLOWED:
            score += 0.3
        elif capability in NEVER_AUTO:
            score -= 0.35
        else:
            score -= 0.2
        if reversible:
            score += 0.15
        if risk == "high":
            score -= 0.45
        elif risk == "medium":
            score -= 0.15
        score = max(0.0, min(1.0, score))
        if capability in NEVER_AUTO or risk == "high":
            decision = "approval"
            reason = "动作不可自动执行或风险过高"
        elif capability in AUTO_ALLOWED and score >= 0.45:
            decision = "auto"
            reason = "低风险可逆动作，收益明确"
        else:
            decision = "deny"
            reason = "未知动作或收益不足"
        return ActionAssessment(decision, score, risk, benefit,
                                reversible, reason)

    def decide(self, request: ActRequest) -> str:
        return self.assess(request).decision


class ProactiveActuator:
    def __init__(self, *, execute: Callable[[str, dict], Mapping[str, Any]],
                 observe: Callable[[], Mapping[str, Any]] | None = None,
                 verify: Callable[[ActRequest, Mapping[str, Any]], bool] | None = None,
                 policy: ProactiveActionPolicy | None = None,
                 request_approval: Callable[[ActRequest], Mapping[str, Any]] | None = None):
        self.execute = execute
        self.observe = observe
        self.verify = verify
        self.policy = policy or ProactiveActionPolicy()
        self.request_approval = request_approval
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    def reset(self) -> None:
        self._cancel.clear()

    def run(self, requests: Iterable[ActRequest]) -> list[ActOutcome]:
        outcomes = []
        for request in requests:
            if self._cancel.is_set():
                outcomes.append(ActOutcome(request.capability, "cancelled"))
                break
            assessment = self.policy.assess(request)
            mode = assessment.decision
            if mode == "approval":
                submitted = {}
                if self.request_approval is not None:
                    try:
                        submitted = dict(self.request_approval(request) or {})
                    except Exception as error:
                        submitted = {"ok": False, "error": str(error)}
                outcomes.append(ActOutcome(request.capability, "approval",
                                           submitted, "需要用户确认",
                                           assessment.as_dict()))
                continue
            if mode == "deny":
                outcomes.append(ActOutcome(request.capability, "denied",
                                           error="主动执行策略不允许该动作",
                                           assessment=assessment.as_dict()))
                continue
            outcomes.append(self._execute(request, assessment))
        return outcomes

    def _execute(self, request: ActRequest,
                 assessment: ActionAssessment | None = None) -> ActOutcome:
        plan = TaskPlan(
            plan_id="proactive_" + uuid.uuid4().hex[:16],
            goal=request.capability,
            nodes=[PlanNode(
                id="action", goal=request.capability, kind=NodeKind.ACT,
                capability=request.capability,
                arguments=dict(request.arguments),
                resources=("proactive",),
                budget=Budget(max_steps=1, max_seconds=120),
            )],
        )

        def act(node, context):
            try:
                result = dict(self.execute(request.capability,
                                           dict(request.arguments)) or {})
            except Exception as error:
                return NodeResult(False, error=str(error))
            if not result.get("ok", "error" not in result):
                return NodeResult(False, output=result,
                                  error=str(result.get("error") or ""))
            observation = dict(self.observe() if self.observe else {})
            if self.verify is not None and not self.verify(request, observation):
                return NodeResult(False, output=result,
                                  error="动作结果未通过验证")
            return NodeResult(True, output=result,
                              meta={"observation": observation})

        run = PlanRuntime(max_workers=1).run(
            plan, PlanNodeExecutor(act))
        if run.status.value == "succeeded":
            node = run.plan.nodes[0]
            result = node.result if isinstance(node.result, Mapping) else {}
            return ActOutcome(request.capability, "executed", result,
                              assessment=assessment.as_dict() if assessment else {})
        node = run.plan.nodes[0]
        if "未通过验证" in (node.error or ""):
            return ActOutcome(request.capability, "unverified",
                              node.result if isinstance(node.result, Mapping) else {},
                              node.error,
                              assessment.as_dict() if assessment else {})
        return ActOutcome(request.capability, "failed",
                          node.result if isinstance(node.result, Mapping) else {},
                          node.error,
                          assessment.as_dict() if assessment else {})


def plan_multi_app(goal: str) -> list[dict]:
    """Small deterministic multi-app plan for explicit, safe goals.

    This is intentionally narrow: it only recognizes an explicit URL plus an
    Android home request.  Everything else stays with the normal planner.
    """
    import re

    text = str(goal or "")
    lower = text.casefold()
    url_match = re.search(r"https?://[^\s，。；;]+", text)
    actions: list[dict] = []
    if url_match and any(word in lower for word in
                         ("打开", "访问", "open", "browse", "浏览器", "网页")):
        actions.append({"app": "desktop", "capability": "open_url",
                        "arguments": {"url": url_match.group(0)}})
    if any(word in lower for word in ("手机", "安卓", "android", "droidloom")) and any(
            word in lower for word in ("桌面", "主页", "home", "回到")):
        actions.append({"app": "android", "capability": "android_keyevent",
                        "arguments": {"key": "home"}})
    return actions if len(actions) >= 2 else []
