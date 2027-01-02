//! Admission is synchronous and short. A turn owns its slot until its future
//! drops. Control messages never have to queue behind a model or a device.
use crate::{domain::Work, protocol::ToolItem, store::Store};
use anyhow::{Context, Result, ensure};
use std::{collections::HashMap, sync::Mutex};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

pub enum Submission<'a> {
    Start(Box<Work>),
    Resume {
        session: &'a str,
        task: &'a str,
        workspace: (u64, u64),
        expected: Option<u64>,
    },
    Approve {
        task: &'a str,
        ticket: &'a str,
    },
}
pub enum Interrupt {
    Running,
    Pending,
    Inactive,
}
struct Handle {
    task: String,
    stop: CancellationToken,
    input: Option<mpsc::Sender<String>>,
    remaining: usize,
    pause: CancellationToken,
    autonomous: bool,
    durable: bool,
}
#[derive(Default)]
pub struct ThreadManager {
    tools: Mutex<HashMap<String, RunningTool>>,
    slots: usize,
    active: Mutex<HashMap<String, Handle>>,
}

pub struct Turn<'a> {
    owner: &'a ThreadManager,
    db: &'a Store,
    pub work: Work,
    pub stop: CancellationToken,
    shutdown: CancellationToken,
    pub approved: bool,
    pub settled: bool,
}

struct RunningTool {
    session: String,
    item: ToolItem,
    stop: CancellationToken,
}
pub(crate) struct ToolGuard<'a> {
    owner: &'a ThreadManager,
    op: &'a str,
    pub stop: CancellationToken,
}
impl Drop for ToolGuard<'_> {
    fn drop(&mut self) {
        self.owner.tools.lock().unwrap().remove(self.op);
    }
}

impl ThreadManager {
    pub(crate) fn register_tool<'a>(&'a self, w: &Work, item: &'a ToolItem) -> ToolGuard<'a> {
        let stop = CancellationToken::new();
        self.tools.lock().unwrap().insert(
            item.item_id.clone(),
            RunningTool {
                session: w.session.clone(),
                item: item.clone(),
                stop: stop.clone(),
            },
        );
        ToolGuard {
            owner: self,
            op: &item.item_id,
            stop,
        }
    }
    pub(crate) fn active_tools(&self, task: &str) -> Vec<ToolItem> {
        self.tools
            .lock()
            .unwrap()
            .values()
            .filter(|tool| tool.item.task_id == task && !tool.stop.is_cancelled())
            .map(|tool| tool.item.clone())
            .collect()
    }
    pub fn cancel_tool(&self, session: &str, task: &str, op: &str) -> bool {
        let tools = self.tools.lock().unwrap();
        let Some(tool) = tools.get(op) else {
            return false;
        };
        if tool.session != session || tool.item.task_id != task || tool.stop.is_cancelled() {
            return false;
        }
        tool.stop.cancel();
        true
    }

    pub(crate) fn with_slots(slots: usize) -> Self {
        Self {
            slots,
            ..Default::default()
        }
    }
    pub(crate) fn admit_repo(&self, db: &Store, task: &str) -> Result<bool> {
        let _admission = self.active.lock().unwrap();
        db.check_slot(task, self.slots)?;
        Ok(db.exec(
            "UPDATE tasks SET status='running' WHERE id=? AND status='paused'
            AND EXISTS(SELECT 1 FROM scheduled WHERE task=tasks.id AND route='repo')",
            [task],
        )? == 1)
    }

    pub fn submit<'a>(
        &'a self,
        db: &'a Store,
        shutdown: &CancellationToken,
        request: Submission<'_>,
    ) -> Result<Turn<'a>> {
        let mut map = self.active.lock().unwrap();
        ensure!(!shutdown.is_cancelled(), "agent stopping");
        ensure!(map.len() < 16, "agent busy");
        if let Submission::Resume { task, .. } | Submission::Approve { task, .. } = &request {
            db.check_slot(task, self.slots)?;
        }
        let new = matches!(&request, Submission::Start(_));
        let (mut work, approved) = match request {
            Submission::Resume {
                session,
                task,
                workspace,
                expected,
            } => {
                ensure!(!map.contains_key(session), "session busy");
                (db.resume_goal(session, task, workspace, expected)?, false)
            }
            Submission::Start(w) => (*w, false),
            Submission::Approve { task, ticket } => {
                let sid = db.pending_session(task, ticket)?;
                ensure!(!map.contains_key(&sid), "session busy");
                (db.resolve(task, ticket, true)?, true)
            }
        };
        if new {
            ensure!(!map.contains_key(&work.session), "session busy");
            if work.use_model {
                let history = db.history(&work.session, &work.scope.agent)?;
                work.messages.splice(1..1, history);
            }
            db.begin(&work)?;
        }
        let stop = shutdown.child_token();
        map.insert(
            work.session.clone(),
            Handle {
                task: work.task.clone(),
                stop: stop.clone(),
                input: None,
                pause: CancellationToken::new(),
                durable: work.durable.is_some(),
                autonomous: work.workflow.as_ref().is_some_and(|f| f.autonomous),
                remaining: 65536usize.saturating_sub(work.prompt.len()),
            },
        );
        Ok(Turn {
            owner: self,
            db,
            shutdown: shutdown.clone(),
            work,
            stop,
            approved,
            settled: false,
        })
    }

    /// A steer is user input. It cannot replace a permission or answer a prompt.
    pub fn steer(&self, db: &Store, sid: &str, expected: &str, input: String) -> Result<()> {
        ensure!(
            !input.trim().is_empty() && input.len() <= 8192,
            "invalid steer input"
        );
        let mut map = self.active.lock().unwrap();
        let h = map.get_mut(sid).context("no active turn")?;
        ensure!(
            h.task == expected && !h.stop.is_cancelled(),
            "stale turn id"
        );
        let bytes = input.len() + 1;
        ensure!(h.remaining >= bytes, "turn text budget exceeded");
        let slot = h
            .input
            .as_ref()
            .context("turn is not accepting input")?
            .try_reserve()
            .map_err(|_| anyhow::anyhow!("steer queue busy"))?;
        // A newly accepted amendment must never leave the old plan resumable.
        if h.durable {
            db.invalidate_steer(expected)?;
        }
        slot.send(input);
        h.remaining -= bytes;
        Ok(())
    }
    // A turn persists its ticket before it releases the session. Publishing
    // during that gap lets an immediate approval race the previous turn.
    pub(crate) fn pending(
        &self,
        db: &Store,
        session: Option<&str>,
    ) -> Result<Vec<serde_json::Value>> {
        let active = self.active.lock().unwrap();
        let mut tickets = match session {
            Some(sid) => db.pending_for(sid)?,
            None => db.pending()?,
        };
        tickets.retain(|row| !active.contains_key(crate::domain::text(row, "session_id")));
        Ok(tickets)
    }
    pub(crate) fn control_mission(
        &self,
        db: &Store,
        mission: &str,
        op: &str,
        input: &serde_json::Value,
    ) -> Result<()> {
        let map = self.active.lock().unwrap();
        let cancelled = db.change_mission(mission, op, input)?;
        for h in map.values().filter(|h| cancelled.contains(&h.task)) {
            h.stop.cancel();
        }
        Ok(())
    }
    pub fn interrupt(&self, db: &Store, sid: Option<&str>, task: &str) -> Result<Interrupt> {
        let map = self.active.lock().unwrap();
        if let Some((thread, h)) = map.iter().find(|(_, h)| h.task == task) {
            ensure!(sid.is_none_or(|s| s == thread), "stale turn id");
            h.stop.cancel();
        } else if let Some(sid) = sid {
            ensure!(
                !db.tasks(sid, task)?.is_empty() && !task.is_empty(),
                "stale turn id"
            );
        }
        Ok(if !db.cancel(task, "cancelled")? {
            Interrupt::Inactive
        } else if map.values().any(|h| h.task == task) {
            Interrupt::Running
        } else {
            Interrupt::Pending
        })
    }
    pub fn revoke(&self, db: &Store, sid: &str) -> Result<usize> {
        let map = self.active.lock().unwrap();
        if let Some(h) = map.get(sid) {
            h.stop.cancel();
        }
        db.revoke_session(sid)
    }
    pub fn request_pause(&self, sid: &str, task: &str) -> Result<()> {
        let map = self.active.lock().unwrap();
        let h = map.get(sid).context("no active turn")?;
        ensure!(h.task == task && !h.stop.is_cancelled(), "stale turn id");
        ensure!(
            h.autonomous && h.input.is_some(),
            "goal is not at an interruptible stage"
        );
        h.pause.cancel();
        Ok(())
    }
    pub fn pause_signal(&self, sid: &str) -> CancellationToken {
        self.active.lock().unwrap().get(sid).unwrap().pause.clone()
    }
    /// Sampling and autonomous tool groups accept corrections. Closing the sender under
    /// the same lock as steer makes it possible to drain all accepted input.
    pub fn open_input(&self, sid: &str) -> mpsc::Receiver<String> {
        let (tx, rx) = mpsc::channel(8);
        self.active.lock().unwrap().get_mut(sid).unwrap().input = Some(tx);
        rx
    }
    pub fn close_input(&self, sid: &str) {
        self.active.lock().unwrap().get_mut(sid).unwrap().input = None;
    }
}
impl Drop for Turn<'_> {
    fn drop(&mut self) {
        let mut map = self.owner.active.lock().unwrap();
        self.stop.cancel();
        if !self.settled {
            if self.shutdown.is_cancelled() && self.work.durable.is_some() {
                let _ = self.db.park_shutdown(&self.work.task);
            } else {
                let _ = self.db.cancel(&self.work.task, "cancelled");
            }
        }
        map.remove(&self.work.session);
    }
}
