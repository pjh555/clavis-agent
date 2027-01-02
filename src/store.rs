//! State transitions use conditional updates. Never hold the database while awaiting I/O.
use crate::domain::*;
use anyhow::{Context, Result, ensure};
use rusqlite::{Connection, OptionalExtension, Params, Transaction, params};
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::{Mutex, MutexGuard},
};
use tokio::sync::watch;

pub(crate) mod goals;
mod history;
mod memory;
mod missions;
pub(crate) mod schedule;
pub(crate) mod teams;
mod threads;

pub struct Store {
    conn: Mutex<Connection>,
    pub changes: watch::Sender<i64>,
}
fn rows(c: &Connection, sql: &str, p: impl Params) -> Result<Vec<Value>> {
    let mut q = c.prepare_cached(sql)?;
    let mut data = q.query(p)?;
    let mut out = vec![];
    while let Some(row) = data.next()? {
        out.push(serde_json::from_str(row.get_ref(0)?.as_str()?)?);
    }
    Ok(out)
}
fn expire_approvals(tx: &Transaction<'_>) -> Result<()> {
    tx.execute(
        "UPDATE tasks SET status='expired',checkpoint=NULL,approval=NULL,expiry=NULL
         WHERE status='waiting_approval' AND (expiry IS NULL OR expiry<=unixepoch())",
        [],
    )?;
    Ok(())
}

impl Store {
    pub fn open(path: &Path) -> Result<Self> {
        let db = Connection::open(path)?;
        let version: i64 = db.query_row("PRAGMA user_version", [], |r| r.get(0))?;
        ensure!(version <= 17, "unsupported database version {version}");
        db.execute_batch(concat!(
            include_str!("schema.sql"),
            "\n",
            include_str!("store/memory/jobs.sql"),
            include_str!("store/memory/vectors.sql"),
            "\nPRAGMA user_version=17; COMMIT;"
        ))?;
        let store = Self {
            conn: Mutex::new(db),
            changes: watch::channel(0).0,
        };
        store.write(|tx| {
            // An interrupted external write may already have happened. Never replay it.
            tx.execute(
                "UPDATE ops SET state='unknown' WHERE state='dispatching'",
                [],
            )?;
            // A repo lease cannot survive loss of its client connection.
            tx.execute(
                "UPDATE tasks SET status=CASE status WHEN 'cancelling' THEN 'cancelled' ELSE 'interrupted' END
                WHERE status IN ('paused','cancelling')
                AND id IN (SELECT task FROM scheduled WHERE route='repo')",
                [],
            )?;
            goals::recover(tx, "", "restart")?;
            tx.execute(
                "UPDATE goal_runs SET phase='approval_restart'
                 WHERE task IN (SELECT id FROM tasks WHERE status='waiting_approval')",
                [],
            )?;
            tx.execute(
                "UPDATE tasks SET status='interrupted',checkpoint=NULL WHERE status='running'",
                [],
            )?;
            expire_approvals(tx)
        })?;
        store.recover_teams()?;
        Ok(store)
    }
    /// SQL triggers append task transitions to the same transaction as their state.
    /// Notify while still holding the connection lock, *after* a successful commit.
    fn write<T>(&self, apply: impl FnOnce(&Transaction<'_>) -> Result<T>) -> Result<T> {
        let mut db = self.db();
        let tx = db.transaction()?;
        let result = apply(&tx)?;
        let cursor: i64 =
            tx.query_row("SELECT coalesce(max(seq),0) FROM events", [], |r| r.get(0))?;
        let changed = *self.changes.borrow() != cursor;
        if changed && cursor > 1024 {
            tx.execute("DELETE FROM events WHERE seq<=?", [cursor - 1024])?;
        }
        tx.commit()?;
        if changed {
            self.changes.send_replace(cursor);
        }
        Ok(result)
    }
    fn db(&self) -> MutexGuard<'_, Connection> {
        self.conn.lock().expect("database lock poisoned")
    }
    pub fn query(&self, sql: &str, p: impl Params) -> Result<Vec<Value>> {
        rows(&self.db(), sql, p)
    }
    pub fn exec(&self, sql: &str, p: impl Params) -> Result<usize> {
        self.write(|tx| Ok(tx.execute(sql, p)?))
    }
    pub fn put(&self, kind: &str, key: &str, v: &Value) -> Result<()> {
        ensure!(valid_key(key), "invalid key");
        self.exec(
            "INSERT OR REPLACE INTO objects(kind,key,body) VALUES(?,?,?)",
            params![kind, key, v.to_string()],
        )?;
        Ok(())
    }
    pub fn get(&self, kind: &str, key: &str) -> Result<Option<Value>> {
        Ok(self
            .query(
                "SELECT body FROM objects WHERE kind=? AND key=?",
                [kind, key],
            )?
            .pop())
    }
    pub fn list(&self, kind: &str, limit: i64) -> Result<Vec<Value>> {
        self.query(
            "SELECT body FROM objects WHERE kind=? ORDER BY rowid DESC LIMIT ?",
            params![kind, limit.clamp(1, 1000)],
        )
    }
    pub fn begin(&self, w: &Work) -> Result<()> {
        self.begin_with(w, None)
    }
    fn begin_with(&self, w: &Work, job: Option<&schedule::Job>) -> Result<()> {
        self.write(|tx| Self::insert_in(tx, w, job))
    }
    fn insert_in(tx: &Transaction<'_>, w: &Work, job: Option<&schedule::Job>) -> Result<()> {
        expire_approvals(tx)?;
        ensure!(
                !tx.prepare_cached(
                    "SELECT 1 FROM tasks WHERE sid=? AND status IN ('running','waiting_approval','paused')",
                )?
                .exists([&w.session])?,
                "session busy"
            );
        tx.execute(
            "INSERT INTO tasks(id,sid,agent,prompt,status) VALUES(?,?,?,?,'running')",
            params![
                w.task,
                w.session,
                w.scope.agent,
                if w.use_model { w.prompt.as_str() } else { "" }
            ],
        )?;
        memory::track(tx, w)?;
        goals::begin(tx, w)?;
        if let Some(job) = job {
            job.insert(tx, w)?;
        }
        Ok(())
    }
    #[cfg(test)]
    fn finish(&self, id: &str, status: &str, reply: &str) -> Result<()> {
        self.finish_turn(
            &Work {
                task: id.to_owned(),
                ..Default::default()
            },
            status,
            reply,
            None,
        )
    }
    pub(crate) fn expire_tickets(&self) -> Result<()> {
        self.write(expire_approvals)
    }
    pub(crate) fn finish_turn(
        &self,
        w: &Work,
        status: &str,
        reply: &str,
        code: Option<&str>,
    ) -> Result<()> {
        self.write(|tx| {
            let count = tx.execute(
                "UPDATE tasks SET status=?,reply=?,checkpoint=NULL,approval=NULL,expiry=NULL
             WHERE id=? AND status='running'",
                [status, reply, &w.task],
            )?;
            ensure!(count == 1, "inactive task");
            if status == "succeeded"
                && let Some(flow) = &w.workflow
                && tx
                    .prepare_cached("SELECT 1 FROM mission_steps WHERE task=?")?
                    .exists([&w.task])?
            {
                tx.execute(
                    "UPDATE mission_steps SET artifacts=? WHERE task=?",
                    params![flow.audit.artifacts()?, w.task],
                )?;
            }
            tx.execute(
                "INSERT INTO task_summary(task,rounds,attempts,error_code) VALUES(?,?,?,?)",
                params![w.task, w.rounds, w.executed, code],
            )?;
            Ok(())
        })
    }
    pub fn cancel(&self, id: &str, status: &str) -> Result<bool> {
        Ok(self.stop(Some(id), None, status)? == 1)
    }
    pub fn revoke_session(&self, sid: &str) -> Result<usize> {
        self.stop(None, Some(sid), "cancelled")
    }
    fn stop(&self, id: Option<&str>, sid: Option<&str>, status: &str) -> Result<usize> {
        // Running CLI jobs still own their slot until the client finishes cleanup
        // or the connection closes. Queued jobs have no local work to drain.
        self.exec(
            "UPDATE tasks SET status=CASE WHEN ?1='cancelled' AND status='running'
                AND EXISTS(SELECT 1 FROM scheduled WHERE task=tasks.id AND route='repo')
                THEN 'cancelling' ELSE ?1 END,checkpoint=NULL,approval=NULL,expiry=NULL
             WHERE (id=?2 OR sid=?3) AND status IN ('running','waiting_approval','paused')",
            params![status, id, sid],
        )
    }
    // Cooperative pause is separate from approval. The checkpoint contains
    // no grant and can never be used as an approval ticket.
    pub(crate) fn pause_goal(&self, w: &Work, workspace: (u64, u64)) -> Result<()> {
        ensure!(
            w.workflow.as_ref().is_some_and(|f| f.autonomous) && w.approval_revision.is_none(),
            "goal cannot pause here"
        );
        let saved = serde_json::to_string(&(workspace, w))?;
        ensure!(saved.len() <= 2_097_152, "checkpoint too large");
        ensure!(self.exec("UPDATE tasks SET status='paused',checkpoint=?1 WHERE id=?2 AND sid=?3 AND status='running' AND approval IS NULL AND NOT EXISTS (SELECT 1 FROM ops WHERE task=?2 AND state='dispatching')",[&saved,&w.task,&w.session])?==1,"could not pause goal");
        Ok(())
    }
    pub(crate) fn resume_goal(
        &self,
        session: &str,
        task: &str,
        workspace: (u64, u64),
        expected: Option<u64>,
    ) -> Result<Work> {
        self.write(|tx|{
            if let Some(generation)=expected {
                ensure!(tx.query_row("SELECT EXISTS(SELECT 1 FROM goal_runs WHERE task=? AND generation=? AND phase IN ('queued','slice','restart','shutdown'))",params![task,generation],|r|r.get::<_,bool>(0))?,"stale recovery candidate");
            }
            schedule::authorize(tx,task,expected.is_some())?;
            let (agent,saved):(String,String)=tx.query_row("SELECT agent,checkpoint FROM tasks WHERE id=? AND sid=? AND status='paused' AND approval IS NULL",[task,session],|r|Ok((r.get(0)?,r.get(1)?))).optional()?.context("paused goal not found")?;
            let (bound,mut w):((u64,u64),Work)=serde_json::from_str(&saved)?;
            if let Some(d)=&mut w.durable && d.fast_prompt.is_some() && tx.execute("UPDATE scheduled SET route='slow',reason='expired' WHERE task=? AND (SELECT ts FROM tasks WHERE id=task)<unixepoch()-30",[task])?>0{d.fast_prompt=None;}
            ensure!(bound==workspace,"workspace changed, cannot resume");
            ensure!(w.session==session && w.task==task && w.scope.agent==agent && w.approval_revision.is_none() && w.workflow.as_ref().is_some_and(|f|f.autonomous),"invalid pause checkpoint");
            ensure!(tx.execute("UPDATE tasks SET status='running',checkpoint=NULL WHERE id=? AND status='paused'",[task])?==1,"stale pause");
            if let Some(durable)=&w.durable {
                ensure!(durable.workspace==workspace,"durable workspace changed");
                let flow=w.workflow.as_mut().context("expected planning goal")?;
                flow.recheck_on_resume();
                missions::handoff(tx,&mut w)?;
                goals::begin_resume(tx,&w)?;
            }
            Ok(w)
        })
    }
    pub fn suspend(&self, w: &Work) -> Result<String> {
        let ticket = id();
        let checkpoint = serde_json::to_string(w)?;
        ensure!(checkpoint.len() <= 2_097_152, "checkpoint too large");
        let count = self.exec(
            "UPDATE tasks SET status='waiting_approval',approval=?,expiry=unixepoch()+120,checkpoint=?
             WHERE id=? AND sid=? AND status='running'",
            [&ticket,&checkpoint,&w.task,&w.session],
        )?;
        ensure!(count == 1, "task cancelled");
        Ok(ticket)
    }
    pub(crate) fn review_work(&self, task: &str, ticket: &str) -> Result<Work> {
        let saved:String=self.db().query_row(
            "SELECT checkpoint FROM tasks WHERE id=? AND approval=? AND status='waiting_approval' AND expiry>unixepoch()",
            [task,ticket],|row|row.get(0)).optional()?.context("approval not available or expired")?;
        let w: Work = serde_json::from_str(&saved)?;
        ensure!(w.task == task, "approval checkpoint mismatch");
        Ok(w)
    }
    pub fn pending_session(&self, task: &str, ticket: &str) -> Result<String> {
        self.write(|tx| {
            expire_approvals(tx)?;
            Ok(tx.query_row(
                "SELECT sid FROM tasks WHERE id=? AND approval=? AND status='waiting_approval' AND expiry>unixepoch()",
                [task,ticket], |r| r.get(0),
            ).optional()?)
        })?.context("approval not available or expired")
    }
    pub fn resolve(&self, task: &str, ticket: &str, allow: bool) -> Result<Work> {
        self.write(|tx| {
            expire_approvals(tx)?;
            let saved = tx
                .query_row(
                    "SELECT sid,agent,checkpoint FROM tasks WHERE id=? AND approval=?
                 AND status='waiting_approval' AND expiry>unixepoch()",
                    [task, ticket],
                    |row| {
                        Ok((
                            row.get::<_, String>(0)?,
                            row.get::<_, String>(1)?,
                            row.get::<_, String>(2)?,
                        ))
                    },
                )
                .optional()?;
            let Some((sid, agent, saved)) = saved else {
                // Commit unrelated expirations even when the caller's ticket is invalid.
                return Ok(None);
            };
            let mut w: Work = serde_json::from_str(&saved)?;
            ensure!(
                w.task == task
                    && w.session == sid
                    && w.scope.agent == agent
                    && !w.actions.is_empty(),
                "approval checkpoint mismatch"
            );
            // Legacy databases may have more than one pending approval for a session.
            if allow {
                ensure!(
                    !tx.prepare_cached("SELECT 1 FROM tasks WHERE sid=? AND status='running'")?
                        .exists([&sid])?,
                    "session busy"
                );
            }
            let next = if allow { "running" } else { "rejected" };
            let changed = tx.execute(
                "UPDATE tasks SET status=?,approval=NULL,checkpoint=NULL,expiry=NULL
                 WHERE id=? AND approval=? AND status='waiting_approval' AND expiry>unixepoch()",
                [next, task, ticket],
            )?;
            if changed == 0 {
                expire_approvals(tx)?;
                return Ok(None);
            }
            if allow {
                goals::approved(tx, &mut w)?;
            }
            Ok(Some(w))
        })?
        .context("approval not available or expired")
    }
    pub fn pending(&self) -> Result<Vec<Value>> {
        self.pending_rows(None)
    }
    pub fn pending_for(&self, sid: &str) -> Result<Vec<Value>> {
        ensure!(valid_key(sid), "invalid session_id");
        self.pending_rows(Some(sid))
    }
    fn pending_rows(&self, sid: Option<&str>) -> Result<Vec<Value>> {
        self.write(expire_approvals)?;
        let mut out = Vec::new();
        let db = self.db();
        let sql = if sid.is_some() {
            "SELECT id,sid,approval,expiry,json_extract(checkpoint,'$.actions[0]')
             FROM tasks WHERE sid=? AND status='waiting_approval' ORDER BY rowid DESC"
        } else {
            "SELECT id,sid,approval,expiry,json_extract(checkpoint,'$.actions[0]')
             FROM tasks WHERE status='waiting_approval' ORDER BY rowid DESC LIMIT 100"
        };
        let mut q = db.prepare_cached(sql)?;
        let mut r = q.query(rusqlite::params_from_iter(sid))?;
        while let Some(row) = r.next()? {
            let a: Action = serde_json::from_str(row.get_ref(4)?.as_str()?)?;
            let mut preview = a.preview();
            preview["task_id"] = json!(row.get::<_, String>(0)?);
            preview["session_id"] = json!(row.get::<_, String>(1)?);
            preview["approval_id"] = json!(row.get::<_, String>(2)?);
            preview["expires_at"] = json!(row.get::<_, i64>(3)?);
            out.push(preview);
        }
        Ok(out)
    }
    pub fn tasks(&self, sid: &str, task: &str) -> Result<Vec<Value>> {
        self.write(expire_approvals)?;
        let mut tasks = self.query(
            "SELECT json_object('task_id',id,'run_id',id,'session_id',sid,'status',status,
                'created_at',ts,'reply',substr(reply,1,4096),
                'error_code',error_code,'usage',CASE WHEN rounds IS NOT NULL THEN json_object('model_rounds',rounds,'tool_attempts',attempts) END)
             FROM tasks LEFT JOIN task_summary ON task_summary.task=tasks.id WHERE (?1='' OR sid=?1) AND (?2='' OR id=?2)
             ORDER BY tasks.rowid DESC LIMIT 100",
            [sid, task],
        )?;
        for task in &mut tasks {
            if let Some(reply) = task["reply"].as_str()
                && threads::visible_text(reply) != reply
            {
                task["reply"] = json!("[redacted]");
            }
        }
        Ok(tasks)
    }
    pub fn ops(&self, task: &str) -> Result<Vec<Value>> {
        self.query("SELECT json_object('id',id,'task_id',task,'tool',tool,'state',state,'ts',ts) FROM ops WHERE ?1='' OR task=?1 ORDER BY rowid DESC LIMIT ?2",params![task,MAX_GOAL_STEPS])
    }
    pub fn dispatch(&self, task: &str, tool: &str, op: &str) -> Result<()> {
        ensure!(self.exec("INSERT INTO ops(id,task,tool,state) SELECT ?,id,?,'dispatching' FROM tasks WHERE id=? AND status='running'",[op,tool,task])?==1,"inactive task");
        Ok(())
    }
    pub fn record(&self, op: &str, state: &str) -> Result<()> {
        ensure!(
            self.exec(
                "UPDATE ops SET state=? WHERE id=? AND state='dispatching'",
                [state, op]
            )? == 1,
            "inactive operation"
        );
        Ok(())
    }
    pub fn publish(&self, kind: &str, payload: &Value) -> Result<i64> {
        let data = payload.to_string();
        ensure!(data.len() <= 32768, "event too large");
        self.write(|tx| {
            tx.execute("INSERT INTO events(kind,body) VALUES(?,?)", [kind, &data])?;
            Ok(tx.last_insert_rowid())
        })
    }
    pub fn after(&self, seq: i64) -> Result<Vec<Value>> {
        self.query("SELECT json_object('cursor',seq,'seq',seq,'turn_id',seq,'type','turn','kind',kind,'data',json(body),'ts',ts) FROM events WHERE seq>? ORDER BY seq LIMIT 64",[seq])
    }
    pub fn snapshot(&self) -> Result<Value> {
        let db = self.db();
        let n = *self.changes.borrow();
        let last = rows(&db, "SELECT body FROM events ORDER BY seq DESC LIMIT 1", [])?
            .pop()
            .unwrap_or(json!({}));
        Ok(json!({"ok":true,"last":last,"cursor":n,"generation":n,"turn_id":n}))
    }
}

#[cfg(test)]
mod tests;
