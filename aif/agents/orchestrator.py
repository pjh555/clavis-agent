"""HostAgent-style orchestration across per-app agents (UFO pattern).

A single app profile is not enough: a goal can need the current app's agent plus
a specialist (e.g. asking about a song while a game is focused).  This module
selects and coordinates agents through an explicit graph instead of hardcoding
one agent in the loop.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..interaction.graph import END, NodeResult, StateGraph
from .base import AppAgent
from .dag import Subtask, SubtaskGraph
from .registry import agent_for, all_agents, runner_for

_HINTS = {
    "gaming": ("游戏", "王者", "飞车", "原神", "对局", "攻略", "game"),
    "music": ("音乐", "歌", "播放", "听歌", "歌词", "music", "song"),
    "video": ("视频", "电影", "番剧", "看片", "video"),
    "docs": ("文档", "总结", "划重点", "编辑", "word", "pdf"),
    "coding": ("代码", "运行", "调试", "项目", "code"),
    "browsing": ("搜索", "网页", "查找", "search"),
    "messaging": ("消息", "回复", "聊天", "微信"),
}


@dataclass
class AgentAssignment:
    agent_key: str
    role: str
    rationale: str
    confidence: float


@dataclass
class AgentPlan:
    primary: str
    goal: str = ""
    assignments: list[AgentAssignment] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    runners: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"primary": self.primary, "goal": self.goal,
                "assignments": [item.__dict__ for item in self.assignments],
                "runners": list(self.runners),
                "trace": self.trace}


class AgentOrchestrator:
    def __init__(self):
        self.graph = self._build_graph()

    def _build_graph(self) -> StateGraph:
        nodes = {"select": self._select, "delegate": self._delegate,
                 "merge": self._merge}
        for agent in all_agents():
            nodes[f"{agent.key}:specialist"] = (
                lambda state, key=agent.key: NodeResult(END, data={"delegated": key}))
        return StateGraph(nodes, "select")

    def _select(self, state: dict) -> NodeResult:
        identity = state["identity"]
        primary = agent_for(identity)
        state["primary"] = primary
        return NodeResult("delegate")

    def _delegate(self, state: dict) -> NodeResult:
        primary: AppAgent = state["primary"]
        goal = str(state.get("goal") or "")
        assignments = [AgentAssignment(primary.key, "primary",
                                       "当前应用代理", 0.9)]
        for agent in all_agents():
            if agent.key == primary.key:
                continue
            hits = [hint for hint in _HINTS.get(agent.key, ())
                    if hint and hint.casefold() in goal.casefold()]
            if hits:
                assignments.append(AgentAssignment(agent.key, "specialist",
                                                   "命中意图：" + "/".join(hits[:2]), 0.8))
        state["assignments"] = assignments
        return NodeResult("merge", fork=tuple(f"{item.agent_key}:specialist"
                                              for item in assignments[1:]))

    def _merge(self, state: dict) -> NodeResult:
        runners = []
        for item in state["assignments"]:
            runner = runner_for({"key": item.agent_key})
            if state.get("blackboard") is not None:
                runner.bind_blackboard(state["blackboard"])
            runners.append({"key": item.agent_key, "namespace": runner.namespace})
        return NodeResult(END, data={"plan": AgentPlan(
            primary=state["primary"].key, goal=str(state.get("goal") or ""),
            assignments=state["assignments"], runners=runners,
            trace=list(state.get("trace") or [])).as_dict()})

    def execute(self, plan: dict, execute,
                *, max_attempts: int = 1, timeout_seconds: float = 120.0) -> dict:
        """Execute a plan as a dependency-ordered subtask graph.

        The primary application runs first; specialists depend on it and can
        run only after the primary result is available. ``execute`` is injected
        so this layer stays independent from the concrete AppAgent runtime.
        """
        primary = str(plan.get("primary") or "primary")
        tasks = [Subtask("primary", primary, str(plan.get("goal") or ""))]
        for index, item in enumerate(plan.get("assignments") or []):
            key = str(item.get("agent_key") if isinstance(item, dict) else item)
            if not key or key == primary:
                continue
            tasks.append(Subtask(f"specialist:{key}:{index}", key,
                                 str(plan.get("goal") or ""),
                                 depends_on=("primary",)))
        return SubtaskGraph(tasks, max_attempts=max_attempts,
                            timeout_seconds=timeout_seconds).run(execute).as_dict()

    def plan(self, identity, goal: str = "", perception: dict | None = None,
             blackboard=None) -> dict:
        self.graph = self._build_graph()  # pick up hot-loaded plugins
        state: dict[str, Any] = {"identity": identity.as_dict() if hasattr(identity, "as_dict")
                                 else identity, "goal": goal,
                                 "perception": perception or {}, "trace": [],
                                 "blackboard": blackboard}
        result = self.graph.run(state, trace=state["trace"])
        if result.get("status") != "done":
            return {"primary": agent_for(state["identity"]).key, "assignments": [], "trace": []}
        return result["state"]["plan"]
