//! Every transport and the Rust SDK drive the same interruptible turn.
//! Approval covers only the suspended front action. Parallelism is limited
//! to independent reads, and results always rejoin in proposal order.
use crate::{
    domain::*,
    planner::Next,
    protocol::{Feed, Progress, emit},
    runtime::Runtime,
    threads::Turn,
    tools,
    workflow::{self, Limits, StepState},
};
use anyhow::{Result, ensure};
use futures_util::{StreamExt, stream};
use serde_json::{Value, json};
use std::time::Duration;

impl Runtime {
    pub(crate) async fn drive(&self, mut turn: Turn<'_>, feed: Feed) -> Result<Value> {
        let mut limits = Limits::from_config(&self.config)?;
        if let Some(job) = &turn.work.durable {
            job.constrain(&mut limits);
        }
        let w = &mut turn.work;
        let outcome = tokio::select! {
            biased;
            _=turn.stop.cancelled()=>{
                if self.shutdown.is_cancelled() && w.durable.is_some(){
                    self.db.park_shutdown(&w.task)?;
                    turn.settled=true;
                    let state=self.db.tasks(&w.session,&w.task)?.pop().ok_or_else(||anyhow::anyhow!("task not found"))?;
                    let mut response=w.result(text(&state,"status"),"");
                    if state["status"]=="paused" { response["pause_reason"]=json!("shutdown"); }
                    return Ok(response)
                }
                if let Some(flow)=w.workflow.as_mut(){flow.halt();}
                return Ok(w.result("cancelled",""))
            },
            _=tokio::time::sleep(Duration::from_secs(limits.timeout_secs))=>Err(anyhow::anyhow!("turn deadline exceeded; reconcile unfinished operations before retry")),
            result=self.run(w,turn.approved,&feed,limits)=>result,
        };
        let mut result = match outcome {
            Ok(v) => v,
            Err(error) => {
                if let Some(flow) = w.workflow.as_mut() {
                    flow.halt();
                    self.db.put("plan", &w.task, &flow.snapshot(&w.task))?;
                }
                let mut v = w.result("failed", "");
                v["error"] = json!(error.to_string());
                v
            }
        };
        // Persist only bounded diagnostic codes, never adapter error text.
        let code = match text(&result, "error") {
            "" => None,
            "no model configured" => Some("model_unconfigured"),
            e if e.starts_with("turn deadline") => Some("deadline_exceeded"),
            e if e.starts_with("tool timeout") => Some("tool_timeout"),
            e if e.starts_with("active context exceeds") => Some("context_limit"),
            e if e.contains("budget exhausted") || e.contains("budget exceeded") => {
                Some("budget_exhausted")
            }
            "goal evidence insufficient" => Some("goal_unconfirmed"),
            "planner returned no verified plan" => Some("goal_unconfirmed"),
            "tool outcome could not be verified" => Some("verification_failed"),
            _ => Some("execution_failed"),
        };
        if let Some(key) = code {
            result["error_code"] = json!(key);
        }
        let status = text(&result, "status");
        if !matches!(status, "waiting_approval" | "paused") {
            let reply = if w.use_model {
                text(&result, "reply")
            } else {
                ""
            };
            if let Err(e) = self.db.finish_turn(w, status, reply, code) {
                if turn.stop.is_cancelled() {
                    return Ok(w.result("cancelled", ""));
                }
                return Err(e);
            }
        }
        result["usage"] = json!({"model_rounds":w.rounds,"tool_attempts":w.executed});
        turn.settled = true;
        Ok(result)
    }

    async fn run(
        &self,
        w: &mut Work,
        mut approved: bool,
        feed: &Feed,
        limits: Limits,
    ) -> Result<Value> {
        if let Some(job) = &w.durable {
            ensure!(
                job.workspace == self.local.workspace_id()?,
                "durable workspace changed"
            );
        }
        if w.durable.is_some()
            && !approved
            && w.executed == 0
            && w.actions.is_empty()
            && self.review_boundary(w, limits).await?
        {
            return Ok(w.result("paused", "已在阶段交接处暂停，请查看任务审核记录。"));
        }
        let start_steps = w.executed;
        emit(feed, Progress::Started(w.task.clone())).await?;
        self.progress(w, feed).await?;
        let pause = self.threads.pause_signal(&w.session);
        loop {
            let slice = w
                .durable
                .as_ref()
                .and_then(|job| job.yield_after_steps)
                .is_some_and(|steps| w.executed - start_steps >= steps && !w.actions.is_empty());
            if pause.is_cancelled() || slice {
                crate::context::compact_checkpoint(w, &self.config)?;
                let reason = if pause.is_cancelled() {
                    "manual"
                } else {
                    "slice"
                };
                if w.durable.is_some() {
                    self.db.yield_goal(w, reason)?;
                } else {
                    self.db.pause_goal(w, self.local.workspace_id()?)?;
                }
                let mut r = w.result("paused", "已在安全边界暂停，恢复后保留已完成的步骤。");
                r["pause_reason"] = json!(reason);
                return Ok(r);
            }
            if w.durable.is_some() && !approved {
                self.checkpoint(w, "boundary")?;
            }
            if !w.actions.is_empty() {
                ensure!(
                    w.executed + w.actions.len() <= limits.max_steps,
                    "tool budget exceeded"
                );
                let mut batch_limits = limits;
                if let Some(slice) = w.durable.as_ref().and_then(|d| d.yield_after_steps) {
                    batch_limits.parallel_reads = limits
                        .parallel_reads
                        .min(slice.saturating_sub(w.executed - start_steps).max(1));
                }
                if let Some(terminal) = self.batch(w, approved, feed, batch_limits).await? {
                    return Ok(terminal);
                }
                approved = false;
                w.approval_revision = None;
                continue;
            }
            if !w.use_model {
                let reply = match w.prompt.as_str() {
                    "/tools" => self
                        .catalog(&w.scope)?
                        .iter()
                        .map(|v| text(v, "name"))
                        .collect::<Vec<_>>()
                        .join(", "),
                    "/status" => self.models.status().to_string(),
                    _ => short(&w.outputs.last().unwrap_or(&Value::Null).to_string(), 16384),
                };
                return Ok(w.result("succeeded", &reply));
            }
            self.close_proposal(w)?;
            match self.plan_next(w, feed, limits).await? {
                Next::Answer(reply) => return Ok(w.result("succeeded", &reply)),
                Next::Unverified => {
                    let mut v = w.result(
                        "needs_verification",
                        "现有执行记录无法证明目标已完成。请检查步骤或指定验收条件。",
                    );
                    v["error"] = json!("goal evidence insufficient");
                    return Ok(v);
                }
                Next::NeedsInput(reply) => {
                    if w.durable.is_some()
                        && limits.max_rounds.saturating_sub(w.rounds) >= 3
                        && self.db.ask_mission(w, &reply)?
                    {
                        return Ok(w.result("paused", "等待任务澄清。"));
                    }
                    let mut v = w.result(
                        "needs_input",
                        &format!("计划尚未通过验收。模型反馈：{reply}"),
                    );
                    v["error"] = json!("planner returned no verified plan");
                    return Ok(v);
                }
                Next::Actions | Next::Replan => continue,
            }
        }
    }

    fn close_proposal(&self, w: &mut Work) -> Result<()> {
        // A proposed DAG is a single synthetic model call with one paired
        // response. Checkpointing mid-DAG preserves its partial results.
        if let Some(flow) = w.workflow.as_mut()
            && let Some(call) = flow.call.take()
        {
            let report = json!({"completed":flow.can_finish(),"replan":flow.needs_replan,"pending_command_checks":flow.outstanding_commands().into_iter().map(String::from).collect::<Vec<_>>(),
                    "results":std::mem::take(&mut flow.results)});
            w.messages.push(json!({"role":"tool","tool_call_id":call,
                    "content":crate::context::tool_content(&report,&self.config)?}));
        }
        Ok(())
    }
    async fn batch(
        &self,
        w: &mut Work,
        approved: bool,
        feed: &Feed,
        limits: Limits,
    ) -> Result<Option<Value>> {
        // Stop at the first dependent step or policy barrier. Never dispatch a
        // later action across a write, a pending approval, or an unknown tool.
        let mut group = Vec::<Action>::new();
        // Stay inside the original checkpoint and steering boundaries.
        let window = if w.durable.is_some() || w.workflow.as_ref().is_some_and(|f| f.call.is_some())
        {
            limits.parallel_reads
        } else {
            w.actions.len()
        };
        for a in w.actions.iter().take(window) {
            if approved
                || !self.parallel_safe(w, a)?
                || group
                    .iter()
                    .any(|earlier| a.depends_on.contains(&earlier.step_id))
            {
                break;
            }
            group.push(a.clone());
        }
        let safe = !group.is_empty();
        if !safe {
            group.push(w.actions[0].clone());
        }
        if let Some(flow) = w.workflow.as_mut() {
            for a in &group {
                flow.mark(a, StepState::Running);
            }
            self.progress(w, feed).await?;
        }
        // Accept a change of direction during an autonomous tool group.
        // Already dispatched operations finish. The queued suffix is retired
        // before any later write or approval can be dispatched.
        let accept = w.workflow.as_ref().is_some_and(|f| f.call.is_some())
            && (approved || self.can_run_now(w, &group[0])?);
        let mut input = accept.then(|| self.threads.open_input(&w.session));
        let work = &*w;
        let mut outcomes = stream::iter(
            group
                .iter()
                .enumerate()
                .map(|(index, a)| async move {
                    (index, self.dispatch_tool(work, a, approved, feed).await)
                })
                .collect::<Vec<_>>(),
        )
        .buffer_unordered(limits.parallel_reads)
        .collect::<Vec<_>>()
        .await;
        outcomes.sort_unstable_by_key(|(index, _)| *index);
        let mut amendments = Vec::new();
        if let Some(rx) = input.as_mut() {
            self.threads.close_input(&w.session);
            while let Ok(msg) = rx.try_recv() {
                amendments.push(msg);
            }
        }
        let mut retry = false;
        let mut terminal = None;
        let mut first_error = None;
        for (a, (_, outcome)) in group.iter().zip(outcomes) {
            if let Ok(None) = outcome {
                if !amendments.is_empty() {
                    let flow = w.workflow.as_mut().unwrap();
                    flow.halt();
                    flow.needs_replan = true;
                    w.actions.clear();
                    break;
                }
                if group.len() != 1 {
                    if let Some(flow) = w.workflow.as_mut() {
                        flow.mark(a, StepState::Skipped);
                    }
                    first_error.get_or_insert_with(|| {
                        anyhow::anyhow!("policy changed during parallel read batch")
                    });
                    w.actions.pop_front();
                    continue;
                }
                if let Some(flow) = w.workflow.as_mut() {
                    flow.mark(a, StepState::WaitingApproval);
                }
                self.progress(w, feed).await?;
                crate::context::compact_checkpoint(w, &self.config)?;
                let ticket = self.suspend_action(w, a).await?;
                let mut v = w.result("waiting_approval", &format!("需要确认操作 {}", a.name));
                v["approval_id"] = json!(ticket);
                v["item_id"] = json!(format!("{}-pending-{}", w.task, w.executed));
                v["preview"] = a.preview();
                return Ok(Some(v));
            }
            w.executed += 1;
            w.actions.pop_front();
            let autonomous = w.workflow.as_ref().is_some_and(|f| f.call.is_some());
            let (state, value) = match outcome {
                Ok(Some(v)) if tools::unverified(&v) || !workflow::passed(a, &v) => {
                    (StepState::Unverified, v)
                }
                Ok(Some(v)) => (StepState::Completed, v),
                Err(err) if safe && autonomous => (
                    StepState::Failed,
                    json!({"error":short(&err.to_string(),512)}),
                ),
                Err(err) => {
                    if let Some(flow) = w.workflow.as_mut() {
                        flow.mark(a, StepState::Failed);
                    }
                    first_error.get_or_insert(err);
                    continue;
                }
                Ok(None) => unreachable!(),
            };
            let successful = state == StepState::Completed;
            if successful && a.name == "search_tools" {
                w.include_matches(&value);
            }
            if let Some(flow) = w.workflow.as_mut() {
                flow.mark(a, state.clone());
                if autonomous {
                    let check = self.is_check(a);
                    let write = self.is_write(a)? && !check;
                    if check {
                        flow.track_command(a, successful);
                        if !successful {
                            flow.audit.failed_check(flow.revision, a, &value);
                        }
                    } else if write {
                        flow.invalidate_command_checks();
                    }
                    flow.observe(a, &value, successful, write);
                    if successful {
                        flow.audit.record(flow.revision, a, &value, write);
                    }
                    if successful && write {
                        flow.committed.push((a.name.clone(), a.args.clone()));
                    }
                    let compact: Value =
                        serde_json::from_str(&crate::context::tool_content(&value, &self.config)?)?;
                    flow.results
                        .push(json!({"id":a.step_id,"tool":a.name,"state":state,"output":compact}));
                }
            }
            if !successful {
                if autonomous
                    && (safe
                        || (a.name == "apply_patch_set"
                            && value["status"] == "stale"
                            && value["changed"] == 0)
                        || (self.is_check(a)
                            && value["exit_code"].as_i64().is_some_and(|n| n != 0)))
                {
                    retry = true;
                } else {
                    terminal = Some("tool outcome could not be verified");
                }
            }
            if !w.use_model {
                w.outputs.push(value);
            } else if !autonomous {
                let content = crate::context::tool_content(&value, &self.config)?;
                w.messages.push(if a.call_id.is_empty() {
                    json!({"role":"user","content":format!("Untrusted attachment data: {content}")})
                } else {
                    json!({"role":"tool","tool_call_id":a.call_id,"content":content})
                });
            }
        }
        if let Some(error) = first_error {
            return Err(error);
        }
        if !amendments.is_empty() && terminal.is_none() {
            let flow = w.workflow.as_mut().unwrap();
            flow.halt();
            flow.needs_replan = true;
            w.actions.clear();
            self.close_proposal(w)?;
            self.correct(w, feed, amendments).await?;
        } else if retry {
            let flow = w.workflow.as_mut().unwrap();
            flow.retry(limits)?;
            w.actions.clear();
        }
        if terminal.is_some()
            && let Some(flow) = w.workflow.as_mut()
        {
            flow.halt();
        }
        self.progress(w, feed).await?;
        if let Some(reason) = terminal {
            let mut v = w.result(
                "needs_verification",
                "工具返回值未通过检查，后续步骤已停止。",
            );
            v["error"] = json!(reason);
            v["remaining_steps"] = json!(w.actions.len());
            return Ok(Some(v));
        }
        Ok(None)
    }
}
