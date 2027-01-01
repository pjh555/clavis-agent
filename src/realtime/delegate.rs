//! Explicit background work has its own conversation and cannot take the
//! microphone, speak or handle an unrelated approval.
use super::{
    Worker,
    turn::{self, Output, TurnEvent},
};
use crate::{
    domain::{id, text},
    runtime::App,
};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};

#[derive(Default)]
struct Job {
    worker: Worker<TurnEvent>,
    session: String,
    task: String,
}

impl Job {
    pub(super) fn check_target(&self, task: &Value) -> Result<()> {
        ensure!(
            self.worker.active() && task.as_str() == Some(self.task.as_str()),
            "stale task id"
        );
        Ok(())
    }
    pub(super) async fn stop(&mut self, app: &App) -> Result<bool> {
        let active = self.worker.active();
        self.worker.stop().await;
        let revoked = !self.session.is_empty() && app.revoke_session(&self.session)? > 0;
        Ok(active || revoked)
    }
    pub(super) async fn command(&mut self, app: App, c: &Value) -> Result<Value> {
        let name = text(c, "type");
        ensure!(
            !self.task.is_empty() && c.get("task_id").is_none_or(|v| v == &self.task),
            "unknown delegate"
        );
        let op = match name {
            "task.status" => json!({"type":"task.status","task":self.current(&app)?}),
            "task.stop" => json!({"type":"task.stopped","cancelled":self.stop(&app).await?}),
            "task.steer" => {
                self.check_target(&c["task_id"])?;
                app.threads.steer(
                    &app.db,
                    &self.session,
                    &self.task,
                    text(c, "text").to_owned(),
                )?;
                json!({"type":"task.steered"})
            }
            _ => anyhow::bail!("unknown delegation command"),
        };
        Ok(self.envelope(op))
    }
    fn current(&self, app: &App) -> Result<Value> {
        Ok(app
            .db
            .tasks(&self.session, &self.task)?
            .pop()
            .unwrap_or_else(
                || json!({"status":if self.worker.active(){"starting"}else{"not_started"}}),
            ))
    }
    fn envelope(&self, mut event: Value) -> Value {
        event["task_id"] = json!(self.task);
        event["thread_id"] = json!(self.session);
        event
    }
    pub(super) async fn next(&mut self) -> TurnEvent {
        self.worker.next().await
    }
    /// Only await cleanup once the select branch has won. Otherwise an
    /// incoming message could discard task.done while we join the worker.
    pub(super) async fn project(&mut self, event: TurnEvent) -> Option<Value> {
        let packet = match event {
            TurnEvent::Wire(body) => json!({"type":"task.event","event":body}),
            TurnEvent::Done => {
                self.worker.stop().await;
                json!({"type":"task.done"})
            }
            _ => return None,
        };
        Some(self.envelope(packet))
    }
}

use crate::domain::Work;
use std::collections::VecDeque;

/// Each prepared request owns its immutable scope. Queuing does not admit a
/// turn, reserve a runtime thread or create a journal entry.
#[derive(Default)]
pub(super) struct Delegate {
    jobs: Vec<Job>,
    waiting: VecDeque<(App, Work)>,
    cursor: usize,
}
impl Delegate {
    pub(super) fn busy(&self) -> bool {
        self.jobs.iter().any(|j| j.worker.active())
    }
    pub(super) fn active_id(&self) -> Option<&str> {
        let mut active = self.jobs.iter().filter(|j| j.worker.active());
        let first = active.next()?;
        active.next().is_none().then_some(&first.task)
    }
    pub(super) fn check_target(&self, task: &Value) -> Result<()> {
        self.jobs
            .iter()
            .find(|j| task == &j.task)
            .context("stale task id")?
            .check_target(task)
    }
    pub(super) async fn stop(&mut self, app: &App) -> Result<bool> {
        let mut changed = !self.waiting.is_empty();
        self.waiting.clear();
        for j in &mut self.jobs {
            changed |= j.stop(app).await?;
        }
        Ok(changed)
    }
    fn launch(&mut self, app: App, w: Work) {
        let mut job = Job {
            task: w.task.clone(),
            session: w.session.clone(),
            ..Default::default()
        };
        job.worker
            .start(move |tx| turn::run(app, w, tx, Output::None, Default::default()));
        self.jobs.push(job);
    }
    fn promote(&mut self) {
        if let Some((app, w)) = self.waiting.pop_front() {
            self.launch(app, w)
        }
    }
    pub(super) async fn command(
        &mut self,
        app: App,
        c: &Value,
        context: Option<Value>,
    ) -> Result<Value> {
        let name = text(c, "type");
        if name == "task.list" {
            let mut jobs = Vec::new();
            for j in &self.jobs {
                jobs.push(j.envelope(json!({"status":j.current(&app)?["status"]})))
            }
            jobs.extend(
                self.waiting.iter().map(
                    |(_, w)| json!({"task_id":w.task,"thread_id":w.session,"status":"queued"}),
                ),
            );
            return Ok(json!({"type":"task.list","tasks":jobs}));
        }
        if name == "task.delegate" {
            let cfg = &app.config["realtime"];
            let cap = cfg["max_delegates"].as_u64().unwrap_or(1) as usize;
            let queue = cfg["delegate_queue"].as_u64().unwrap_or(0) as usize;
            let busy = self.jobs.iter().filter(|j| j.worker.active()).count() >= cap;
            ensure!(!busy || self.waiting.len() < queue, "delegate busy");
            // Keep unresolved approvals reachable for revocation on close.
            let mut retain = Vec::new();
            for j in &self.jobs {
                retain.push(
                    j.worker.active()
                        || matches!(
                            j.current(&app)?["status"].as_str(),
                            Some("waiting_approval" | "running" | "paused")
                        ),
                );
            }
            ensure!(
                retain.iter().filter(|v| **v).count() + self.waiting.len() < cap + queue,
                "previous delegate is still pending"
            );
            let sid = id();
            let mut request = turn::request(c, &sid, context);
            if request.get("planning").is_none() {
                request["planning"] = json!(true)
            }
            let w = app.prepare(&request, Default::default())?;
            let mut flags = retain.into_iter();
            self.jobs.retain(|_| flags.next().unwrap());
            let ack = json!({"type":if busy{"task.queued"}else{"task.delegated"},"task_id":w.task,"thread_id":sid});
            if busy {
                self.waiting.push_back((app, w))
            } else {
                self.launch(app, w)
            }
            return Ok(ack);
        }
        ensure!(
            c.get("task_id").is_some() || self.jobs.len() + self.waiting.len() == 1,
            "task_id required"
        );
        if let Some(i) = self
            .waiting
            .iter()
            .position(|(_, w)| c["task_id"] == w.task)
        {
            let w = &self.waiting[i].1;
            let mut result = json!({"type":"task.status","task_id":w.task,"thread_id":w.session,"task":{"status":"queued"}});
            if name == "task.stop" {
                self.waiting.remove(i);
                result["type"] = json!("task.stopped");
                result["cancelled"] = json!(true);
                result["task"]["status"] = json!("cancelled");
            } else {
                ensure!(name == "task.status", "queued task cannot be steered")
            }
            return Ok(result);
        }
        let j = self
            .jobs
            .iter_mut()
            .find(|j| c.get("task_id").is_none_or(|v| v == &j.task))
            .context("unknown delegate")?;
        let active = j.worker.active();
        let result = j.command(app, c).await?;
        if active && !j.worker.active() {
            self.promote()
        }
        Ok(result)
    }
    pub(super) async fn next(&mut self) -> (usize, TurnEvent) {
        if !self.busy() {
            return std::future::pending().await;
        }
        let n = self.jobs.len();
        let offset = self.cursor % n;
        let (right, left) = self.jobs.split_at_mut(offset);
        let (event, i, _) = futures_util::future::select_all(
            left.iter_mut().chain(right).map(|j| Box::pin(j.next())),
        )
        .await;
        ((offset + i) % n, event)
    }
    pub(super) async fn project(&mut self, (i, event): (usize, TurnEvent)) -> Option<Value> {
        self.cursor = i + 1;
        let done = matches!(event, TurnEvent::Done);
        let result = self.jobs[i].project(event).await;
        if done {
            self.promote()
        }
        result
    }
}
