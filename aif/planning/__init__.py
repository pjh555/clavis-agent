"""Typed task planning and execution framework.

This package is platform-neutral.  Android/Linux/QML details belong in
``aif.adapters`` or ``aif.platform`` and are injected as callables.

Public surface:
    TaskPlan / PlanNode / Budget / Postcondition / Evidence
    PlanRuntime / PlanRun / NodeResult
    PlanStore
    PlanPlanner
    CapabilityPlanExecutor
    PlanService
    SubplanExecutor
"""
from .executor import CapabilityPlanExecutor, PlanNodeExecutor
from .evaluation import (
    PlanRecorder, PlanScenario, PlanScenarioResult, compare, evaluate,
    evaluate_many, summarize,
)
from .memory import MemoryHit, PlanMemory
from .value import ValueModel
from .attribution import Attribution, FailureKind, attribute_run, classify_error
from .learning import LearningLoop
from .search import PlanCandidate, PlanCritic, PlanScore, PlanSearch
from .models import (
    Budget, Evidence, NodeKind, NodeStatus, PlanNode, PlanStatus,
    Postcondition, TaskGraph, GraphNode, TaskPlan, MAX_PLAN_NODES,
)
from .planner import PlanPlanner, PlanUnavailable, capability_names
from .runtime import NodeContext, NodeResult, PlanRun, PlanRuntime
from .service import PlanService
from .store import PlanStore
from .subplan import SubplanExecutor

__all__ = [
    "Budget", "Evidence", "NodeKind", "NodeStatus", "PlanNode", "PlanStatus",
    "Postcondition", "TaskPlan", "MAX_PLAN_NODES",
    "PlanPlanner", "PlanUnavailable", "capability_names",
    "NodeContext", "NodeResult", "PlanRun", "PlanRuntime",
    "PlanStore", "PlanService", "CapabilityPlanExecutor", "SubplanExecutor",
    "ValueModel", "LearningLoop", "Attribution", "FailureKind",
    "attribute_run", "classify_error", "TaskGraph", "GraphNode",
    "PlanNodeExecutor",
    "PlanMemory", "MemoryHit", "PlanSearch", "PlanCandidate", "PlanCritic",
    "PlanScore", "PlanScenario", "PlanScenarioResult", "PlanRecorder",
    "evaluate", "evaluate_many", "summarize", "compare",
]
