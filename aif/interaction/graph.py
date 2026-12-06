"""Explicit state graph for turn execution (LangGraph-style nodes/edges).

Linear function chains cannot express conditional routing, interrupts or
resume.  A graph gives every execution step a stable id, an explicit edge and
a checkpoint — which is what durable execution needs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

END = "__end__"
WAIT = "__wait__"


@dataclass
class NodeResult:
    next: str = END
    status: str = "ok"          # ok | waiting | error
    data: dict[str, Any] = field(default_factory=dict)
    fork: tuple[str, ...] = ()  # run these nodes before `next`, merge their data


class StateGraph:
    def __init__(self, nodes: Mapping[str, Callable[[dict], NodeResult]], start: str):
        self.nodes = dict(nodes)
        self.start = start
        if start not in self.nodes:
            raise ValueError(f"unknown start node: {start}")

    def run(self, state: dict[str, Any], *, checkpointer=None, turn_id: int = 0,
            checkpoint_state: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
            trace: list[dict] | None = None,
            resume_from: str | None = None,
            should_cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
        if resume_from is not None and resume_from not in (*self.nodes, END, WAIT):
            return {"status": "error", "error": f"unknown resume node: {resume_from}",
                    "state": state, "trace": trace or [], "node": resume_from}
        current = resume_from if resume_from is not None else self.start
        checkpoint_turn_id = int(turn_id or state.get("turn_id") or 0)
        visits = 0
        history = trace if trace is not None else []

        def cancelled() -> dict[str, Any] | None:
            if should_cancel is not None and should_cancel():
                return {"status": "cancelled", "state": state,
                        "trace": history, "node": current}
            return None

        def save_checkpoint(node_name: str, status: str,
                            next_node: str = "") -> None:
            if not checkpointer or checkpoint_turn_id <= 0:
                return
            payload = (checkpoint_state(node_name, state)
                       if checkpoint_state else {"at": node_name})
            payload = dict(payload or {})
            payload["graph_progress"] = {
                "node": node_name, "status": status, "next": next_node}
            accepted = checkpointer.save(
                checkpoint_turn_id, "graph:" + node_name, payload)
            if accepted is False:
                raise RuntimeError(
                    f"checkpoint rejected for turn {checkpoint_turn_id}: {node_name}")

        while current not in (END, WAIT) and visits < 64:
            visits += 1
            node = self.nodes.get(current)
            if node is None:
                return {"status": "error", "error": f"unknown node: {current}",
                        "state": state, "trace": history, "node": current}
            save_checkpoint(current, "entered")
            if stopped := cancelled():
                return stopped
            try:
                result = node(state)
            except Exception as error:
                try:
                    save_checkpoint(current, "error")
                except Exception:
                    pass
                return {"status": "error", "error": str(error), "state": state,
                        "trace": history, "node": current}
            history.append({"node": current, "next": result.next,
                            "status": result.status, "data": result.data,
                            "fork": list(result.fork)})
            state.update(result.data)
            if result.status != "ok":
                save_checkpoint(current, result.status, result.next)
                return {"status": result.status, "state": state,
                        "trace": history, "node": current,
                        "error": str(result.data.get("error") or "")}
            for branch in result.fork:
                branch_node = self.nodes.get(branch)
                if branch_node is None:
                    return {"status": "error", "error": f"unknown branch node: {branch}",
                            "state": state, "trace": history, "node": branch}
                save_checkpoint(branch, "entered")
                if stopped := cancelled():
                    return stopped
                try:
                    branch_result = branch_node(state)
                except Exception as error:
                    save_checkpoint(branch, "error")
                    return {"status": "error", "error": str(error),
                            "state": state, "trace": history, "node": branch}
                history.append({"node": branch, "next": branch_result.next,
                                "status": branch_result.status,
                                "data": branch_result.data, "fork": []})
                state.update(branch_result.data)
                save_checkpoint(
                    branch, "completed" if branch_result.status == "ok"
                    else branch_result.status, branch_result.next)
                if branch_result.status != "ok":
                    return {"status": branch_result.status, "state": state,
                            "trace": history, "node": branch,
                            "error": str(branch_result.data.get("error") or "")}
            save_checkpoint(current, "completed", result.next)
            current = result.next
        if visits >= 64 and current not in (END, WAIT):
            try:
                save_checkpoint(current, "error")
            except Exception:
                pass
            return {"status": "error", "error": "graph visit limit exceeded",
                    "state": state, "trace": history, "node": current}
        return {"status": "waiting" if current == WAIT else "done",
                "state": state, "trace": history, "node": current}
