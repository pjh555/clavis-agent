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
use anyhow::{Result, ensure};
use serde_json::{Value, json};

#[derive(Default)]
pub(super) struct Delegate {
    worker: Worker<TurnEvent>,
    session: String,
    task: String,
}

impl Delegate {
    pub(super) fn active_id(&self) -> Option<&str> {
        self.worker.active().then_some(&self.task)
    }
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
    pub(super) async fn command(
        &mut self,
        app: App,
        c: &Value,
        context: Option<Value>,
    ) -> Result<Value> {
        let name = text(c, "type");
        if name == "task.delegate" {
            ensure!(!self.worker.active(), "delegate busy");
            if !self.session.is_empty() {
                ensure!(
                    !matches!(
                        self.current(&app)?["status"].as_str(),
                        Some("waiting_approval" | "running" | "paused")
                    ),
                    "previous delegate is still pending"
                );
            }
            let sid = id();
            let mut request = turn::request(c, &sid, context);
            if request.get("planning").is_none() {
                request["planning"] = json!(true);
            }
            let w = app.prepare(&request, Default::default())?;
            self.session = sid;
            self.task = w.task.clone();
            self.worker
                .start(move |tx| turn::run(app, w, tx, Output::None, Default::default()));
            return Ok(
                json!({"type":"task.delegated","task_id":self.task,"thread_id":self.session}),
            );
        }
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
