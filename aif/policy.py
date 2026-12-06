"""Unified policy decision for capability dispatch.

Permission flags, command rules, extension allowlists, and optional flow/taint
labels are evaluated together so callers get one explainable decision.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .capability import PermissionDecision, PermissionPolicy, RiskLevel
from .exec_policy import ExecPolicy
from .ifc import FlowDecision, FlowTracker
from .taint import TaintDecision, TaintTracker
from .tool_permissions import (
    ALWAYS_ALLOW, ASK_EVERY_TIME, ASK_FIRST_TIME, ToolPermissionStore,
)


@dataclass(frozen=True)
class PolicyRequest:
    capability: str
    arguments: Mapping[str, Any] = field(default_factory=dict)
    risk: RiskLevel = RiskLevel.LOW
    permission: str = ""
    flow: FlowTracker | None = None
    taint: TaintTracker | None = None


@dataclass(frozen=True)
class PolicyDecision:
    allowed: bool
    requires_confirmation: bool = False
    reason: str = ""
    risk: RiskLevel = RiskLevel.LOW
    permission: str = ""
    sources: tuple[str, ...] = ()
    labels: dict[str, Any] = field(default_factory=dict)
    permission_mode: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed,
                "requires_confirmation": self.requires_confirmation,
                "reason": self.reason, "risk": self.risk.value,
                "permission": self.permission,
                "sources": list(self.sources),
                "labels": dict(self.labels)}


class PolicyEngine:
    def __init__(self, permission: PermissionPolicy,
                 exec_policy: ExecPolicy | None = None,
                 *, mcp_allowed: Any | None = None,
                 tool_permissions: ToolPermissionStore | None = None):
        self.permission = permission
        self.exec_policy = exec_policy or ExecPolicy(
            permission.config_provider)
        self.mcp_allowed = mcp_allowed
        self.tool_permissions = tool_permissions

    def decide(self, request: PolicyRequest) -> PolicyDecision:
        permission = self.permission.check(
            request.capability, request.risk, request.permission,
            arguments=request.arguments)
        reasons = [permission.reason] if permission.reason else []
        allowed = permission.allowed
        requires = permission.requires_confirmation
        sources = []
        labels: dict[str, Any] = {}
        mode = ""
        if self.tool_permissions is not None:
            mode = self.tool_permissions.mode_for(
                request.capability, permission.risk.value)
            if mode == ALWAYS_ALLOW:
                if permission.risk == RiskLevel.HIGH:
                    # Safety floor: per-tool mode cannot silently waive
                    # approval for a high-risk capability.
                    requires = True
                    reasons.append("高风险工具必须确认")
                else:
                    requires = False
            elif mode == ASK_EVERY_TIME:
                requires = True
            elif mode == ASK_FIRST_TIME:
                requires = not self.tool_permissions.is_granted(
                    request.capability)

        execution = self.exec_policy.evaluate(
            request.capability, request.arguments)
        if not execution.allowed:
            allowed = False
        requires = requires or execution.requires_confirmation
        if execution.reason:
            reasons.append(execution.reason)

        if (request.capability.startswith("mcp__") and
                callable(self.mcp_allowed)):
            if not self.mcp_allowed(request.capability):
                allowed = False
                reasons.append("MCP 工具未授权")

        if request.flow is not None:
            flow = request.flow.check(request.capability, request.arguments)
            allowed = allowed and flow.allowed
            requires = requires or flow.requires_confirmation
            sources.extend(sorted(flow.label.sources))
            labels["flow"] = flow.label.as_dict()
            if flow.reason:
                reasons.append(flow.reason)

        if request.taint is not None:
            taint = request.taint.evaluate(
                request.capability, request.arguments)
            allowed = allowed and taint.allowed
            requires = requires or taint.requires_confirmation
            labels["taint"] = request.taint.as_dict()
            if taint.reason:
                reasons.append(taint.reason)

        return PolicyDecision(
            allowed, requires, "；".join(dict.fromkeys(
                item for item in reasons if item)),
            permission.risk, permission.permission,
            tuple(dict.fromkeys(sources)), labels, mode)

    def check(self, capability: str, risk: RiskLevel = RiskLevel.LOW,
              permission: str = "", arguments: Mapping[str, Any] | None = None
              ) -> PermissionDecision:
        decision = self.decide(PolicyRequest(
            capability, dict(arguments or {}), risk, permission))
        return PermissionDecision(
            decision.allowed, decision.reason, decision.risk,
            decision.requires_confirmation, decision.permission,
            decision.permission_mode)

    def grant_tool(self, capability: str) -> None:
        if self.tool_permissions is not None:
            self.tool_permissions.grant(str(capability))
