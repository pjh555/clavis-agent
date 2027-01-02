//! A worker owns all child futures and lives independently of the submitting
//! HTTP request. SQLite is authoritative for the team state and every restart.
use super::*;
use crate::{domain::Work, store::teams::now_ms, threads::Submission};
use std::sync::Mutex;
use tokio_util::sync::CancellationToken;

mod wake;
pub(crate) use wake::{ActiveTeams, start_scheduler};

#[derive(Clone, Default)]
struct Control {
    stop: CancellationToken,
    pause: CancellationToken,
}

pub(super) struct Run {
    rt: App,
    team: String,
    epoch: i64,
    parent: Scope,
    control: Control,
    terminal: &'static str,
    learn: bool,
}

impl Run {
    pub(super) async fn paused(&self) {
        self.control.pause.cancelled().await;
    }

    pub(super) fn pausing(&self) -> bool {
        self.control.pause.is_cancelled()
    }

    // Reserve a planning round under the same admission gate as children.
    // A round reserved before pause is allowed to finish and save its result.
    pub(super) fn reserve_revision(&self, graph: &Graph) -> Result<bool> {
        let _live = self.rt.teams.live.lock().unwrap();
        if self.pausing() {
            return Ok(false);
        }
        self.checkpoint(graph, None)?;
        Ok(true)
    }

    pub(super) async fn child(
        &self,
        index: usize,
        work: Work,
        slot: Option<usize>,
    ) -> Result<Value> {
        let db = &self.rt.db;
        // Serialize admission with cancel_team. A cancellation must either
        // prevent enrollment or see the active task and its stop signal.
        let turn = {
            let _live = self.rt.teams.live.lock().unwrap();
            if self.pausing() {
                // Queued but not yet enrolled. No task or grant was created.
                return Ok(Value::Null);
            }
            db.begin_team_child(&self.team, self.epoch, index, &work, slot)?;
            let task = work.task.clone();
            let submission = self.rt.submit(Submission::Start(Box::new(work)));
            if slot.is_some() && submission.is_err() {
                db.fail_team_admission(&task)?;
            }
            submission?
        };
        let result = self.rt.drive(turn, None).await?;
        if !matches!(text(&result, "status"), "waiting_approval" | "paused") {
            return Ok(result);
        }
        // Approval and pause are resolved by the regular task APIs. Do not
        // copy capabilities to a graph edge, infer approval or run dependents.
        // A separate task may be driving an approved continuation when
        // this team expires. Cancel that continuation if our wait is dropped.
        let mut pending = Suspended {
            rt: &self.rt,
            ids: vec![(index, text(&result, "task_id").to_owned())],
        };
        let mut changes = db.changes.subscribe();
        loop {
            let mut snapshot = db.team_snapshot(&self.team)?;
            let node = &mut snapshot.results[index];
            let current = if let Some(slot) = slot {
                &mut node["attempts"][slot - 1]
            } else {
                node
            };
            if !matches!(
                text(current, "status"),
                "waiting_approval" | "paused" | "running"
            ) {
                pending.ids.clear();
                return Ok(current.take());
            }
            tokio::select! {
                r=changes.changed()=>{ r?; },
                _=tokio::time::sleep(Duration::from_secs(1))=>{},
            }
        }
    }

    pub(super) async fn reviewed(
        &self,
        index: usize,
        request: &Value,
        policy: &review::Policy,
    ) -> Result<Value> {
        policy
            .run(&self.rt, self, &self.team, &self.parent, index, request)
            .await
    }

    pub(super) fn reserve_review(&self, task: &str) -> Result<bool> {
        let _live = self.rt.teams.live.lock().unwrap();
        if self.pausing() {
            return Ok(false);
        }
        self.rt
            .db
            .record_team_review(&self.team, self.epoch, task, None)?;
        Ok(true)
    }

    pub(super) fn epoch(&self) -> i64 {
        self.epoch
    }

    pub(super) fn checkpoint(
        &self,
        graph: &Graph,
        mapping: Option<&[Option<usize>]>,
    ) -> Result<()> {
        ensure!(
            !self.rt.shutdown.is_cancelled() && !self.control.stop.is_cancelled(),
            "team stopping"
        );
        self.rt.db.revise_team(
            &self.team,
            self.epoch,
            &serde_json::to_value(graph)?,
            mapping,
        )
    }

    pub(super) fn settle(&self, index: usize, result: &Value) -> Result<()> {
        // A shutdown can race the scheduler's poll. Preserve the interrupted
        // attempt even if Turn observed its cancellation signal first.
        ensure!(!self.rt.shutdown.is_cancelled(), "team scheduler stopping");
        self.rt
            .db
            .save_team_result(&self.team, self.epoch, index, result)
    }

    async fn run(mut self, graph: Graph, results: Vec<Value>, deadline: Option<i64>) -> Result<()> {
        let timer = async {
            if let Some(end) = deadline {
                let remaining = end - now_ms();
                if remaining > 0 {
                    tokio::time::sleep(Duration::from_millis(remaining as u64)).await;
                }
            } else {
                std::future::pending::<()>().await;
            }
        };
        self.terminal = tokio::select! {
            biased;
            _=self.control.stop.cancelled()=>return Ok(()),
            _=self.rt.shutdown.cancelled()=>"interrupted",
            _=timer=>"expired",
            answer=schedule(&self.rt,graph,results,Some(&self))=>{
                let answer = answer?;
                if answer["status"]=="paused" {"paused"}
                else if answer["ok"]==true {"succeeded"}else{"incomplete"}
            }
        };
        Ok(())
    }
}

impl Drop for Run {
    fn drop(&mut self) {
        let mut registry = self.rt.teams.live.lock().unwrap();
        // Publish the result and retire the worker under one lock so an
        // immediate resume cannot race a stale registry entry. Dropped or
        // failed workers default to interrupted, even before their first poll.
        if let Err(error) = self
            .rt
            .db
            .finish_team(&self.team, self.epoch, self.terminal)
        {
            tracing::warn!(%error, team = %self.team, "failed to settle team");
        }
        registry.remove(&self.team);
        drop(registry);
        self.rt.teams.changed.notify_one();
        if self.learn
            && self.terminal == "succeeded"
            && experience::remember(&self.rt, &self.team, &json!({"action":"distill"})).is_err()
        {
            tracing::warn!(team=%self.team,"lesson not persisted");
        }
    }
}

pub(super) fn launch(
    rt: &App,
    team: String,
    graph: Graph,
    saved: Option<crate::store::teams::Snapshot>,
) -> Result<Value> {
    let automatic = saved.as_ref().is_some_and(|s| s.status == "scheduled");
    if let Some(options) = &graph.auto_continue {
        options.validate(&graph.jobs)?;
        start_scheduler(rt);
    }
    let mut live = rt.teams.live.lock().unwrap();
    if automatic && live.len() >= 16 {
        return Ok(json!({"status":"busy"}));
    }
    ensure!(
        !rt.shutdown.is_cancelled() && live.len() < 16,
        "team scheduler unavailable"
    );
    ensure!(!live.contains_key(&team), "team already active");
    let workspace = serde_json::to_string(&rt.local.workspace_id()?)?;
    let (epoch, deadline, results) = if let Some(mut saved) = saved {
        ensure!(saved.workspace == workspace, "team workspace changed");
        ensure!(
            matches!(saved.status.as_str(), "interrupted" | "paused")
                || (automatic && graph.auto_continue.is_some()),
            "team cannot be resumed"
        );
        ensure!(
            graph.jobs.len() == saved.results.len(),
            "invalid team snapshot"
        );
        for (job, old) in graph.jobs.iter().zip(&mut saved.results) {
            if matches!(text(old, "status"), "interrupted" | "pending") {
                *old = Value::Null;
                if let Some(review) = &job.review {
                    review.validate(rt, &graph.parent, &job.request)?;
                }
                // Keep the snapshot's exact allowed names. A replaced native
                // handler could have a different risk level after restart.
                let mut work = rt.prepare(&job.request, Default::default())?;
                work.scope.parent_agent = graph.parent.agent.clone();
                let scope = rt.scope(&work)?;
                if let Some(names) = job.request.get("allowed_tools") {
                    let names: Vec<String> = serde_json::from_value(names.clone())?;
                    let paths: Option<Vec<String>> = job
                        .request
                        .get("allowed_write_paths")
                        .cloned()
                        .map(serde_json::from_value)
                        .transpose()?;
                    check_delegation(rt, &graph.parent, &scope, &names, paths.as_deref())?;
                }
            }
        }
        rt.db.restart_team(&team, saved.generation, automatic)?;
        (saved.generation + 1, saved.deadline, saved.results)
    } else {
        let deadline = graph.timeout.map(|d| now_ms() + d.as_millis() as i64);
        rt.db.create_team(
            &team,
            &serde_json::to_value(&graph)?,
            &workspace,
            graph.jobs.len(),
            deadline,
        )?;
        (1, deadline, vec![Value::Null; graph.jobs.len()])
    };
    let control = Control::default();
    live.insert(team.clone(), control.clone());
    let worker = Run {
        rt: rt.clone(),
        team: team.clone(),
        epoch,
        parent: graph.parent.clone(),
        control,
        terminal: "interrupted",
        learn: !graph.learn_fields.is_empty(),
    };
    drop(live);
    tokio::spawn(async move {
        if let Err(error) = worker.run(graph, results, deadline).await {
            tracing::warn!(%error,"team worker interrupted");
        }
    });
    Ok(json!({"ok":true,"status":"accepted","team_id":team,"generation":epoch}))
}

pub(crate) async fn submit_team(rt: &App, body: &Value) -> Result<Value> {
    let mut graph = compile(rt, body)?;
    if let Some(q) = body.get("lesson_query") {
        experience::recall(rt, &mut graph, q).await?;
    }
    launch(rt, id(), graph, None)
}
pub(crate) async fn resume_team(rt: &App, team: &str) -> Result<Value> {
    let saved = rt.db.team_snapshot(team)?;
    ensure!(
        matches!(saved.status.as_str(), "paused" | "interrupted"),
        "team cannot be resumed"
    );
    resume_saved(rt, team, saved)
}

fn resume_saved(rt: &App, team: &str, mut saved: crate::store::teams::Snapshot) -> Result<Value> {
    let mut graph: Graph = serde_json::from_value(saved.request.take())?;
    for job in &mut graph.jobs {
        // New session on every retry. Old history and grants are not imported.
        job.request["session_id"] = json!(id());
    }
    launch(rt, team.to_owned(), graph, Some(saved))
}

pub(crate) fn team_status(rt: &App, team: &str) -> Result<Value> {
    let snapshot = rt.db.team_snapshot(team)?;
    let graph: Graph = serde_json::from_value(snapshot.request)?;
    let mut value = report(&graph.jobs, graph.selected, snapshot.results);
    if graph.recall_rounds > 0 {
        value["usage"]["recall_rounds"] = json!(graph.recall_rounds);
        value["usage"]["model_rounds"] = json!(
            value["usage"]["model_rounds"].as_u64().unwrap_or_default()
                + u64::from(graph.recall_rounds)
        );
    }
    if let Some(plan) = &graph.decomposition {
        let rounds = value["usage"]["model_rounds"].as_u64().unwrap_or_default();
        value["usage"]["model_rounds"] = json!(rounds + u64::from(plan.attempts));
        value["usage"]["planning_rounds"] = json!(plan.attempts);
        value["decomposition"] = json!(plan);
    }
    if let Some(phases) = graph.phases {
        phases.project(&mut value);
    }
    value["status"] = json!(snapshot.status);
    if let Some(wake) = snapshot.wake {
        value["auto_continue"] = json!(graph.auto_continue);
        value["next_resume_ms"] = wake["next_resume_ms"].clone();
        value["auto_resumes"] = wake["auto_resumes"].clone();
        value["resume_blocked"] = wake["resume_blocked"].clone();
    }
    if let Some(limit) = graph.yield_after_waves {
        value["yield_after_waves"] = json!(limit);
    }
    if let Some(adapt) = graph.adaptive {
        adapt.project(&mut value, snapshot.generation);
    }
    value["team_id"] = json!(team);
    value["generation"] = json!(snapshot.generation);
    value["created_at"] = json!(snapshot.created_at);
    value["deadline_ms"] = json!(snapshot.deadline);
    value["ok"] = json!(true);
    Ok(value)
}

pub(crate) fn pause_team(rt: &App, team: &str) -> Result<Value> {
    let registry = rt.teams.live.lock().unwrap();
    let snapshot = rt.db.team_snapshot(team)?;
    let mut status = snapshot.status;
    let mut changed = false;
    if status == "scheduled" && rt.db.disarm_team(team, snapshot.generation, false)? {
        changed = true;
        status = "paused".to_owned();
        rt.teams.changed.notify_one();
    } else if let Some(control) = registry.get(team)
        && rt.db.request_team_pause(team, snapshot.generation)?
    {
        control.pause.cancel();
        status = "pausing".to_owned();
        changed = true;
    }
    Ok(json!({"ok":true,"team_id":team,"pause_requested":changed,"status":status}))
}

pub(crate) fn cancel_team(rt: &App, team: &str) -> Result<Value> {
    let registry = rt.teams.live.lock().unwrap();
    let snapshot = rt.db.team_snapshot(team)?;
    let changed = rt.db.finish_team(team, snapshot.generation, "cancelled")?;
    if changed {
        rt.teams.changed.notify_one();
        if let Some(control) = registry.get(team) {
            control.stop.cancel()
        }
        for node in &snapshot.results {
            let task = text(node, "task_id");
            if !task.is_empty()
                && matches!(
                    text(node, "status"),
                    "running" | "waiting_approval" | "paused"
                )
            {
                rt.cancel(task)?;
            }
        }
    }
    Ok(json!({"ok":true,"team_id":team,"cancelled":changed}))
}

/// Recover lost team IDs without exposing the private request or answer bodies.
pub(crate) fn list_teams(rt: &App) -> Result<Value> {
    let teams = rt.db.list_team_runs()?;
    Ok(json!({"ok":true,"teams":teams}))
}
