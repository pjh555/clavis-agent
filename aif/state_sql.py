"""Shared SQL for task, step, plan and event projections.

EventStore, PlanStore and AgentUnitOfWork all used to carry their own copies
of the same INSERT/UPDATE statements.  Keeping the statements here means a
transactional finalizer and the long-lived stores cannot drift apart.
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Iterable, Mapping

from .protocol import ActionPlan, Task, TaskStatus, to_jsonable


def append_event(conn: sqlite3.Connection, kind: str, *, task_id: str = "",
                 plan_id: str = "", node_id: str = "", trace_id: str = "",
                 payload: Mapping[str, Any] | None = None,
                 now: float | None = None) -> dict[str, Any]:
    event_id = "evt_" + uuid.uuid4().hex[:16]
    moment = time.time() if now is None else float(now)
    conn.execute(
        "INSERT INTO agent_events(event_id,ts,kind,task_id,plan_id,node_id,"
        "trace_id,payload) VALUES(?,?,?,?,?,?,?,?)",
        (event_id, moment, str(kind or "event"), str(task_id or ""),
         str(plan_id or ""), str(node_id or ""), str(trace_id or ""),
         json.dumps(dict(payload or {}), ensure_ascii=False, default=str)))
    return {"event_id": event_id, "ts": moment, "kind": str(kind or "event"),
            "task_id": str(task_id or ""), "plan_id": str(plan_id or ""),
            "node_id": str(node_id or ""), "trace_id": str(trace_id or ""),
            "payload": dict(payload or {})}


def create_task(conn: sqlite3.Connection, task: Task, *, replace: bool = True,
                now: float | None = None) -> None:
    moment = time.time() if now is None else float(now)
    status = task.status.value if isinstance(task.status, TaskStatus) else str(task.status)
    mode = "REPLACE" if replace else "IGNORE"
    conn.execute(
        f"INSERT OR {mode} INTO tasks(task_id,session_id,device_id,goal,status,"
        "plan,result,error,created_at,updated_at,meta) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (task.task_id, task.session_id, task.device_id, task.goal, status,
         json.dumps(task.plan.to_dict() if task.plan else {},
                    ensure_ascii=False, default=str),
         json.dumps(to_jsonable(task.result), ensure_ascii=False, default=str),
         task.error, moment, moment,
         json.dumps(task.meta, ensure_ascii=False, default=str)))
    append_event(conn, "task.created", task_id=task.task_id, now=moment,
                 payload={"goal": task.goal[:500], "status": status,
                          "session_id": task.session_id})


def update_task(conn: sqlite3.Connection, task_id: str, *,
                status: TaskStatus | str | None = None,
                result: Mapping[str, Any] | None = None,
                error: str | None = None,
                plan: ActionPlan | None = None,
                meta: Mapping[str, Any] | None = None,
                from_statuses: Iterable[TaskStatus] | None = None,
                expected_updated_at: float | None = None,
                now: float | None = None) -> bool:
    moment = time.time() if now is None else float(now)
    fields = ["updated_at=?"]
    values: list[Any] = [moment]
    if status is not None:
        fields.append("status=?")
        values.append(status.value if isinstance(status, TaskStatus) else str(status))
    if result is not None:
        fields.append("result=?")
        values.append(json.dumps(to_jsonable(result), ensure_ascii=False,
                                 default=str))
    if error is not None:
        fields.append("error=?")
        values.append(error)
    if plan is not None:
        fields.append("plan=?")
        values.append(json.dumps(plan.to_dict(), ensure_ascii=False,
                                 default=str))
    if meta is not None:
        row = conn.execute("SELECT meta FROM tasks WHERE task_id=?",
                           (task_id,)).fetchone()
        merged = json.loads(row[0] or "{}") if row is not None else {}
        merged.update(dict(meta))
        fields.append("meta=?")
        values.append(json.dumps(merged, ensure_ascii=False, default=str))
    values.append(task_id)
    where = "task_id=?"
    if from_statuses is not None:
        statuses = tuple(item.value if hasattr(item, "value") else str(item)
                         for item in from_statuses)
        if not statuses:
            return False
        where += " AND status IN (" + ",".join("?" for _ in statuses) + ")"
        values.extend(statuses)
    if expected_updated_at is not None:
        where += " AND updated_at=?"
        values.append(expected_updated_at)
    updated = conn.execute(
        f"UPDATE tasks SET {','.join(fields)} WHERE {where}", tuple(values))
    if updated.rowcount == 1:
        payload = {"status": status.value if isinstance(status, TaskStatus)
                   else (str(status) if status is not None else "")}
        if error is not None:
            payload["error"] = str(error)[:500]
        append_event(conn, "task.updated", task_id=task_id, payload=payload,
                     now=moment)
    return updated.rowcount == 1


def save_step(conn: sqlite3.Connection, task_id: str, step: Any, *,
              only_running: bool = False,
              now: float | None = None) -> bool:
    moment = time.time() if now is None else float(now)
    predicates = (" WHERE EXISTS (SELECT 1 FROM tasks WHERE task_id=? AND status=?)"
                  if only_running else "")
    guard = (task_id, TaskStatus.RUNNING.value) if only_running else ()
    updated = conn.execute(
        "INSERT OR REPLACE INTO task_steps(task_id,step_id,capability,status,"
        "arguments,result,error,attempts,started_at,finished_at) "
        "SELECT ?,?,?,?,?,?,?,?,?,?" + predicates,
        (task_id, step.step_id, step.capability,
         step.status.value if hasattr(step.status, "value") else str(step.status),
         json.dumps(to_jsonable(step.arguments), ensure_ascii=False, default=str),
         json.dumps(to_jsonable(step.result), ensure_ascii=False, default=str),
         step.error, int(step.attempts), step.started_at, step.finished_at,
         *guard))
    if updated.rowcount == 1:
        append_event(
            conn, "step.updated", task_id=task_id,
            node_id=str(step.step_id), now=moment,
            payload={"capability": str(step.capability),
                     "status": step.status.value if hasattr(step.status, "value")
                     else str(step.status),
                     "error": str(step.error or "")[:500]})
    return updated.rowcount == 1


def save_plan(conn: sqlite3.Connection, run: Any, *,
              now: float | None = None) -> None:
    moment = time.time() if now is None else float(now)
    plan = run.plan
    existing = conn.execute("SELECT task_id FROM plan_runs WHERE plan_id=?",
                            (plan.plan_id,)).fetchone()
    if existing is not None and existing[0] != plan.task_id:
        raise ValueError(
            f"plan id {plan.plan_id!r} already belongs to another task")
    conn.execute(
        "INSERT INTO plan_runs(plan_id,task_id,goal,status,plan_json,"
        "metrics_json,error,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(plan_id) DO UPDATE SET task_id=excluded.task_id,"
        "goal=excluded.goal,status=excluded.status,plan_json=excluded.plan_json,"
        "metrics_json=excluded.metrics_json,error=excluded.error,"
        "updated_at=excluded.updated_at",
        (plan.plan_id, plan.task_id, plan.goal, _value(run.status),
         json.dumps(plan.as_dict(), ensure_ascii=False, default=str),
         json.dumps(getattr(run, "metrics", {}) or {}, ensure_ascii=False,
                    default=str),
         str(getattr(run, "error", "") or ""),
         float(getattr(run, "started_at", 0) or moment), moment))
    for node in plan.nodes:
        conn.execute(
            "INSERT INTO plan_nodes(plan_id,node_id,status,attempts,"
            "result_json,evidence_json,error,started_at,finished_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(plan_id,node_id) DO UPDATE SET "
            "status=excluded.status,attempts=excluded.attempts,"
            "result_json=excluded.result_json,evidence_json=excluded.evidence_json,"
            "error=excluded.error,started_at=excluded.started_at,"
            "finished_at=excluded.finished_at",
            (plan.plan_id, node.id, _value(node.status), int(node.attempts or 0),
             json.dumps(node.result, ensure_ascii=False, default=str),
             json.dumps([item.as_dict() if hasattr(item, "as_dict") else item
                         for item in node.evidence or []],
                        ensure_ascii=False, default=str),
             str(node.error or ""), float(node.started_at or 0),
             float(node.finished_at or 0)))


def link_artifacts(conn: sqlite3.Connection, artifact_ids: Iterable[str], *,
                   owner_type: str, owner_id: str,
                   now: float | None = None) -> int:
    moment = time.time() if now is None else float(now)
    values = tuple(dict.fromkeys(str(item) for item in artifact_ids if str(item)))
    for artifact_id in values:
        conn.execute(
            "INSERT OR IGNORE INTO artifact_refs(artifact_id,owner_type,"
            "owner_id,created_ts) VALUES(?,?,?,?)",
            (artifact_id, str(owner_type), str(owner_id), moment))
    return len(values)


def record_execution_run(conn: sqlite3.Connection, *, run_id: str,
                         task_id: str, plan_id: str, status: str,
                         plan: Any, metrics: Mapping[str, Any],
                         error: str = "", started_at: float = 0.0,
                         finished_at: float = 0.0,
                         now: float | None = None) -> None:
    moment = time.time() if now is None else float(now)
    conn.execute(
        "INSERT OR REPLACE INTO execution_runs(run_id,task_id,plan_id,status,"
        "plan_json,metrics_json,error,started_at,finished_at,created_ts) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (run_id, task_id, plan_id, status,
         json.dumps(plan, ensure_ascii=False, default=str),
         json.dumps(dict(metrics or {}), ensure_ascii=False, default=str),
         str(error or ""), float(started_at or 0), float(finished_at or 0),
         moment))


def _value(value: Any) -> str:
    return value.value if hasattr(value, "value") else str(value)
