//! Durable goals use the same Work as a normal pause. A tool dispatch (even
//! a read) invalidates the recovery point inside the journal transaction.
//! Never infer whether an in-flight side effect happened from file contents.
use super::*;
use crate::{Runtime, workflow::Limits};
use serde::{Deserialize, Serialize};

#[derive(Serialize, Deserialize)]
pub(crate) struct Durable {
    pub(crate) workspace: (u64, u64),
    #[serde(default)]
    pub(crate) fast_prompt: Option<String>,
    #[serde(default)]
    pub(crate) auto_resume_slices: bool,
    pub(crate) yield_after_steps: Option<usize>,
    pub(crate) limits: Limits,
}

impl Durable {
    pub(crate) fn from_request(rt: &Runtime, req: &Value) -> Result<Option<Self>> {
        let enabled = req
            .get("durable")
            .map(|v| v.as_bool().context("durable must be boolean"))
            .transpose()?
            .unwrap_or(false);
        if !enabled {
            ensure!(
                req.get("yield_after_steps").is_none() && req.get("auto_resume_slices").is_none(),
                "yield_after_steps requires durable"
            );
            return Ok(None);
        }
        let limits = Limits::from_config(&rt.config)?;
        let slice = req
            .get("yield_after_steps")
            .map(|x| {
                x.as_u64()
                    .filter(|n| (1..=limits.max_steps as u64).contains(n))
                    .context("invalid yield_after_steps")
            })
            .transpose()?;
        let auto_resume_slices = req
            .get("auto_resume_slices")
            .map(|v| v.as_bool().context("invalid auto_resume_slices"))
            .transpose()?
            .unwrap_or(false);
        ensure!(
            !auto_resume_slices
                || (slice.is_some() && rt.config["recovery"]["auto_resume"] == true),
            "automatic slices require yield_after_steps and host recovery"
        );
        Ok(Some(Self {
            fast_prompt: None,
            auto_resume_slices,
            workspace: rt.local.workspace_id()?,
            yield_after_steps: slice.map(|n| n as usize),
            limits,
        }))
    }

    // Budgets can be tightened by a configuration change but never enlarged
    // by an approval, automatic checkpoint or restart.
    pub(crate) fn constrain(&self, current: &mut Limits) {
        current.max_steps = current.max_steps.min(self.limits.max_steps);
        current.max_rounds = current.max_rounds.min(self.limits.max_rounds);
        current.max_replans = current.max_replans.min(self.limits.max_replans);
        current.parallel_reads = current.parallel_reads.min(self.limits.parallel_reads);
        current.timeout_secs = current.timeout_secs.min(self.limits.timeout_secs);
    }
}

impl Runtime {
    pub(crate) fn checkpoint(&self, w: &mut Work, phase: &str) -> Result<()> {
        if w.durable.is_some() {
            crate::context::compact_checkpoint(w, &self.config)?;
            self.db.write(|tx| save(tx, w, phase, false))?;
        }
        Ok(())
    }
}

pub(super) fn save(tx: &Transaction<'_>, w: &Work, phase: &str, pause: bool) -> Result<()> {
    let meta = w.durable.as_ref().context("missing durable job")?;
    ensure!(
        w.approval_revision.is_none() && w.workflow.as_ref().is_some_and(|f| f.autonomous),
        "checkpoint must not carry an approval"
    );
    let saved = serde_json::to_string(&(meta.workspace, w))?;
    ensure!(saved.len() <= 2_097_152, "checkpoint too large");
    // Also compare the goal text. Never resume a stale pre-steer plan.
    ensure!(
        tx.execute(
            "UPDATE tasks SET checkpoint=?1,status=?2 WHERE id=?3 AND sid=?4 AND agent=?5
         AND status='running' AND approval IS NULL AND prompt=?6
         AND (SELECT count(*) FROM ops WHERE task=?3)=?7
         AND NOT EXISTS(SELECT 1 FROM ops WHERE task=?3 AND state IN ('unknown','dispatching'))",
            params![
                saved,
                if pause { "paused" } else { "running" },
                w.task,
                w.session,
                w.scope.agent,
                w.prompt,
                w.executed
            ]
        )? == 1,
        "unsafe checkpoint, reconcile tool status"
    );
    ensure!(tx.execute("UPDATE goal_runs SET phase=?,generation=generation+1,saved_at=unixepoch(),rounds=?,attempts=? WHERE task=?",
        params![phase,w.rounds,w.executed,w.task])?==1,"missing durable task metadata");
    Ok(())
}

pub(super) fn begin_resume(tx: &Transaction<'_>, w: &Work) -> Result<()> {
    save(tx, w, "resuming", false)
}

pub(super) fn begin(tx: &Transaction<'_>, w: &Work) -> Result<()> {
    if w.durable.is_some() {
        tx.execute("INSERT INTO goal_runs(task) VALUES(?)", [&w.task])?;
        save(tx, w, "admitted", false)?;
    }
    Ok(())
}

// A fresh approval is mandatory if the process stops after consuming the old
// ticket but before dispatch. Only the in-memory Turn may spend the ticket.
pub(super) fn approved(tx: &Transaction<'_>, w: &mut Work) -> Result<()> {
    if w.durable.is_some() {
        // A waiting ticket can outlive the daemon. Old checks then need
        // fresh evidence, even when the ticket's file identity still matches.
        if tx
            .prepare_cached("SELECT 1 FROM goal_runs WHERE task=? AND phase='approval_restart'")?
            .exists([&w.task])?
        {
            w.workflow
                .as_mut()
                .context("expected planning goal")?
                .recheck_on_resume();
        }
        let grant = w.approval_revision.take();
        save(tx, w, "before_approved_tool", false)?;
        w.approval_revision = grant;
    }
    Ok(())
}

pub(super) fn recover(tx: &Transaction<'_>, task: &str, reason: &str) -> Result<usize> {
    // A running goal whose pointer was cleared at dispatch cannot enter this
    // transition. Waiting approvals are deliberately untouched.
    let changed=tx.execute(
        "UPDATE tasks SET status='paused' WHERE status='running'
         AND (?1='' OR id=?1) AND approval IS NULL AND checkpoint IS NOT NULL
         AND EXISTS(SELECT 1 FROM goal_runs g WHERE g.task=tasks.id
             AND g.attempts=(SELECT count(*) FROM ops WHERE task=tasks.id))
         AND NOT EXISTS(SELECT 1 FROM ops WHERE task=tasks.id AND state IN ('dispatching','unknown'))",
        [task])?;
    if changed > 0 {
        // Only goals transitioned by the statement above have a running phase
        // and paused status. Other manually suspended goals retain their reason.
        tx.execute(
            "UPDATE goal_runs SET phase=?1 WHERE (?2='' OR task=?2)
            AND phase NOT IN ('queued','manual','slice','restart','shutdown')
            AND task IN (SELECT id FROM tasks WHERE status='paused')",
            [reason, task],
        )?;
    }
    Ok(changed)
}

impl Store {
    pub(crate) fn yield_goal(&self, w: &Work, phase: &str) -> Result<()> {
        self.write(|tx| save(tx, w, phase, true))
    }
    pub(crate) fn park_shutdown(&self, task: &str) -> Result<()> {
        self.write(|tx|{
            if recover(tx,task,"shutdown")?==0 {
                tx.execute("UPDATE tasks SET status='interrupted',checkpoint=NULL WHERE id=? AND status='running'",[task])?;
            }
            Ok(())
        })
    }
    pub(crate) fn invalidate_steer(&self, task: &str) -> Result<()> {
        ensure!(
            self.exec(
                "UPDATE tasks SET checkpoint=NULL WHERE id=?1 AND status='running'",
                [task]
            )? == 1,
            "stale goal"
        );
        Ok(())
    }

    // The public jobs list also includes interrupted work and deliberate
    // pauses. They must not displace daemon restart candidates from the list.
    pub(crate) fn restart_candidates(&self, after: i64) -> Result<Vec<Value>> {
        self.query("SELECT json_object('task_id',t.id,'session_id',t.sid,'generation',g.generation,'cursor',g.rowid)
            FROM goal_runs g JOIN tasks t ON t.id=g.task
            WHERE g.rowid>? AND NOT EXISTS(SELECT 1 FROM scheduled WHERE task=t.id) AND t.status='paused' AND t.checkpoint IS NOT NULL AND t.approval IS NULL
            AND (g.phase IN ('restart','shutdown') OR (g.phase='slice' AND json_extract(t.checkpoint,'$[1].durable.auto_resume_slices')=1))
            ORDER BY g.rowid LIMIT 16",[after])
    }

    pub(crate) fn goals(&self, id: &str, active: bool) -> Result<Vec<Value>> {
        self.expire_tickets()?;
        self.query("SELECT json_object('task_id',t.id,'session_id',t.sid,'status',t.status,
            'phase',CASE WHEN t.status='waiting_approval' THEN 'approval'
              WHEN t.status NOT IN ('running','paused') THEN t.status
              WHEN t.checkpoint IS NULL THEN 'in_flight' ELSE g.phase END,
            'generation',g.generation,'saved_at',g.saved_at,
            'model_rounds',coalesce(s.rounds,g.rounds),'tool_attempts',coalesce(s.attempts,g.attempts),
            'resumable',json(CASE WHEN t.status='paused' AND t.checkpoint IS NOT NULL THEN 'true' ELSE 'false' END))
            FROM goal_runs g JOIN tasks t ON g.task=t.id LEFT JOIN task_summary s ON s.task=t.id
            WHERE (?1='' OR t.id=?1) AND (?2=0 OR t.status IN ('running','paused','waiting_approval','interrupted'))
            ORDER BY g.saved_at DESC,g.rowid DESC LIMIT 100",params![id,active])
    }
}
