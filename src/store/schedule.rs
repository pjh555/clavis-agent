//! One queue per daemon. Local goals own checkpoints. Repository jobs own a client connection.
use super::*;
use crate::runtime::Runtime;
use serde::Deserialize;

#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub(crate) struct Job {
    priority: u8,
    delay_secs: u32,
    depends_on: Vec<String>,
    notify: bool,
    #[serde(skip)]
    reason: &'static str,
}
fn check_queue(tx: &Transaction<'_>) -> Result<()> {
    let depth: usize = tx.query_row(
        "SELECT count(*) FROM scheduled s JOIN tasks t ON t.id=s.task
         WHERE t.status IN ('paused','running','cancelling','waiting_approval')",
        [],
        |r| r.get(0),
    )?;
    ensure!(depth < 256, "scheduler full");
    Ok(())
}

impl Job {
    pub(super) fn insert(&self, tx: &Transaction<'_>, w: &Work) -> Result<()> {
        check_queue(tx)?;
        for dep in &self.depends_on {
            ensure!(
                tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM scheduled WHERE task=?)",
                    [dep],
                    |r| r.get::<_, bool>(0)
                )?,
                "unknown dependency"
            );
        }
        tx.execute("INSERT INTO scheduled(task,priority,due,deps,notify,route,reason) VALUES(?,?,unixepoch()+?,?,?,?,?)",
            params![w.task,self.priority,self.delay_secs,serde_json::to_string(&self.depends_on)?,self.notify,if self.reason=="exact_read"{"fast"}else{"slow"},self.reason])?;
        goals::save(tx, w, "queued", true)
    }
}
pub(crate) fn capacity(cfg: &Value) -> Result<usize> {
    let Some(spec) = cfg.get("scheduler") else {
        return Ok(0);
    };
    ensure!(
        spec.is_object() && spec["enabled"].is_boolean(),
        "invalid scheduler"
    );
    let n = spec
        .get("parallel")
        .map_or(Some(2), Value::as_u64)
        .filter(|n| (1..=8).contains(n))
        .context("invalid scheduler.parallel")?;
    if spec["enabled"] != true {
        return Ok(0);
    }
    ensure!(
        cfg["recovery"]["auto_resume"] == true,
        "scheduler requires recovery.auto_resume"
    );
    Ok(n as usize)
}
impl Runtime {
    pub(crate) fn prepare_scheduled(&self, request: &Value) -> Result<(Work, Job)> {
        ensure!(
            capacity(&self.config)? > 0 && !self.shutdown.is_cancelled(),
            "scheduler disabled"
        );
        ensure!(
            request.get("plan").is_none()
                && request.get("name").is_none()
                && request.get("planning").is_none_or(|v| v == true)
                && request.get("durable").is_none_or(|v| v == true),
            "schedule requires a planning goal"
        );
        let mut job: Job =
            serde_json::from_value(request.get("schedule").cloned().unwrap_or(json!({})))?;
        ensure!(
            job.priority <= 9
                && job.delay_secs <= 604800
                && job.depends_on.len() <= 16
                && job.depends_on.iter().all(|s| valid_key(s)),
            "invalid schedule"
        );
        let mut b = request.clone();
        b["planning"] = json!(true);
        b["durable"] = json!(true);
        let mut w = self.prepare(&b, Default::default())?;
        let history = self.db.history(&w.session, &w.scope.agent)?;
        job.reason = if b["force_model"] == true
            || [
                "attachments",
                "context",
                "required_checks",
                "required_commands",
                "required_changes",
            ]
            .iter()
            .any(|k| b.get(k).is_some())
        {
            "explicit_context"
        } else if !history.is_empty() || !job.depends_on.is_empty() {
            "prior_context"
        } else if job.delay_secs > 30 {
            "stale_intent"
        } else if crate::planner::direct_action(&w.prompt).is_some() {
            "exact_read"
        } else {
            "planning"
        };
        if job.reason == "exact_read" {
            w.durable.as_mut().unwrap().fast_prompt = Some(w.prompt.clone());
        }
        w.messages.splice(1..1, history);
        Ok((w, job))
    }
    pub(crate) fn schedule(&self, request: &Value) -> Result<Value> {
        let (w, job) = self.prepare_scheduled(request)?;
        self.db.begin_with(&w, Some(&job))?;
        Ok(
            json!({"ok":true,"task_id":w.task,"session_id":w.session,"status":"queued","route":if job.reason=="exact_read"{"fast"}else{"slow"},"reason":job.reason}),
        )
    }
}

// Manual resume may continue a user pause, never skip the queue or a dependency.
pub(super) fn authorize(tx: &Transaction<'_>, task: &str, automatic: bool) -> Result<()> {
    let phase: Option<String> = tx
        .query_row(
            "SELECT phase FROM goal_runs JOIN scheduled USING(task) WHERE task=?",
            [task],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(phase) = phase {
        ensure!(
            automatic || phase == "manual" || phase == "slice",
            "use the scheduler for queued goals"
        );
        ensure!(tx.query_row("SELECT due<=unixepoch() AND NOT EXISTS(SELECT 1 FROM json_each(s.deps) d LEFT JOIN tasks p ON p.id=d.value WHERE p.status IS NOT 'succeeded') FROM scheduled s WHERE task=?",[task],|r|r.get::<_,bool>(0))?,"waiting for dependencies or delay");
        tx.execute(
            "UPDATE scheduled SET last_run=unixepoch() WHERE task=?",
            [task],
        )?;
    }
    Ok(())
}
impl Store {
    // The daemon owns admission, the connected CLI owns execution. There is
    // deliberately no goal checkpoint: only the client can recreate its checkout.
    pub(crate) fn queue_repo(&self, task: &str, sid: &str) -> Result<()> {
        self.write(|tx| {
            check_queue(tx)?;
            tx.execute("INSERT INTO tasks(id,sid,prompt,status) VALUES(?,?,'','paused')",[task,sid])?;
            tx.execute("INSERT INTO scheduled(task,priority,due,deps,notify,route,reason) VALUES(?,0,unixepoch(),'[]',0,'repo','worktree')",[task])?;
            Ok(())
        })
    }

    // Only the owner of the socket can acknowledge an active job. A concurrent
    // interrupt invalidates success, even if the client has finished its checks.
    pub(crate) fn finish_repo(&self, task: &str, status: &str) -> Result<()> {
        ensure!(
            matches!(status, "succeeded" | "failed" | "cancelled"),
            "invalid outcome"
        );
        let updated = self.exec(
            "UPDATE tasks SET status=?1 WHERE id=?2 AND
             (status='running' OR (status='cancelling' AND ?1='cancelled'))",
            [status, task],
        )?;
        ensure!(updated == 1, "stale repository lease");
        Ok(())
    }

    pub(crate) fn disconnect_repo(&self, task: &str) -> Result<usize> {
        self.exec(
            "UPDATE tasks SET status=CASE status WHEN 'cancelling' THEN 'cancelled' ELSE 'interrupted' END
             WHERE id=? AND status IN ('paused','running','cancelling')",
            [task],
        )
    }

    pub(crate) fn repo_status(&self, task: &str) -> Result<String> {
        Ok(self
            .db()
            .query_row("SELECT status FROM tasks WHERE id=?", [task], |r| r.get(0))?)
    }

    // Called under ThreadManager's admission mutex, including manual resume
    // and ticket redemption. Neither may exceed the scheduler's active cap.
    pub(crate) fn check_slot(&self, task: &str, limit: usize) -> Result<()> {
        ensure!(!self.db().query_row("SELECT EXISTS(SELECT 1 FROM mission_steps ms JOIN missions m ON m.id=ms.mission WHERE ms.task=? AND m.paused=1)",[task],|r|r.get::<_,bool>(0))?,"mission paused");
        let full:bool=self.db().query_row("SELECT EXISTS(SELECT 1 FROM scheduled WHERE task=?1) AND (SELECT count(*) FROM scheduled s JOIN tasks t ON t.id=s.task WHERE t.status IN ('running','cancelling'))>=?2",params![task,limit],|r|r.get(0))?;
        ensure!(!full, "scheduler capacity exhausted");
        Ok(())
    }
    pub(crate) fn scheduled(&self) -> Result<Vec<Value>> {
        self.query(
            "SELECT json_object('task_id',t.id,'session_id',t.sid,'priority',s.priority,'due',s.due,
                'depends_on',json(s.deps),'route',s.route,'reason',s.reason,
                'status',CASE WHEN t.status='paused' AND (s.route='repo' OR g.phase='queued')
                THEN 'queued' ELSE t.status END,'phase',g.phase)
             FROM scheduled s JOIN tasks t ON t.id=s.task LEFT JOIN goal_runs g ON g.task=t.id
             ORDER BY (t.status IN ('paused','running','cancelling','waiting_approval')) DESC,s.rowid DESC LIMIT 256",
            [],
        )
    }
    pub(crate) fn ready_jobs(&self, limit: usize) -> Result<Vec<Value>> {
        self.write(|tx|{
            expire_approvals(tx)?;
            tx.execute("UPDATE tasks SET status='cancelled',checkpoint=NULL,reply='dependency did not succeed'
              WHERE status='paused' AND id IN (SELECT s.task FROM scheduled s, json_each(s.deps) d JOIN tasks p ON p.id=d.value WHERE p.status NOT IN ('running','cancelling','paused','waiting_approval','succeeded'))",[])?;
            let running:usize=tx.query_row("SELECT count(*) FROM scheduled s JOIN tasks t ON t.id=s.task WHERE t.status IN ('running','cancelling')",[],|r|r.get(0))?;
            rows(tx,"SELECT json_object('task_id',t.id,'session_id',t.sid,'generation',g.generation,'route',s.route)
              FROM scheduled s JOIN tasks t ON t.id=s.task LEFT JOIN goal_runs g ON g.task=t.id
              WHERE t.status='paused' AND (s.route='repo' OR t.checkpoint IS NOT NULL) AND t.approval IS NULL AND s.due<=unixepoch()
              AND NOT EXISTS(SELECT 1 FROM mission_steps ms JOIN missions m ON m.id=ms.mission WHERE ms.task=s.task AND m.paused=1)
              AND (s.route='repo' OR g.phase IN ('queued','restart','shutdown') OR (g.phase='slice' AND json_extract(t.checkpoint,'$[1].durable.auto_resume_slices')=1))
              AND NOT EXISTS(SELECT 1 FROM json_each(s.deps) d LEFT JOIN tasks p ON p.id=d.value WHERE p.status IS NOT 'succeeded')
              ORDER BY s.priority+(unixepoch()-max(s.due,s.last_run))/30 DESC,s.last_run,s.rowid LIMIT ?",[limit.saturating_sub(running)])
        })
    }
    pub(crate) fn notification(&self) -> Result<Option<Value>> {
        Ok(self.query("SELECT json_object('seq',seq,'task_id',task,'status',outcome) FROM speech_inbox ORDER BY seq LIMIT 1",[])?.pop())
    }
    pub(crate) fn acknowledge(&self, seq: i64, task: &str) -> Result<()> {
        ensure!(
            self.exec(
                "DELETE FROM speech_inbox WHERE seq=? AND task=?",
                params![seq, task]
            )? == 1,
            "stale feedback"
        );
        Ok(())
    }
}
