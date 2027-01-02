//! The team owns no tool credentials. Each child is an ordinary task. The
//! completion triggers save replies and usage in the task transaction. For
//! reviewed nodes only an accepted verdict can publish a dependency.
use super::*;

pub(crate) struct Snapshot {
    pub request: Value,
    pub workspace: String,
    pub status: String,
    pub generation: i64,
    pub created_at: i64,
    pub deadline: Option<i64>,
    pub results: Vec<Value>,
    pub wake: Option<Value>,
}

pub(crate) fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}

fn revoke_children(tx: &Transaction<'_>, team: &str, state: &str) -> Result<()> {
    tx.execute(
        "UPDATE tasks SET status='cancelled', checkpoint=NULL, approval=NULL, expiry=NULL
       WHERE status IN ('running','waiting_approval','paused')
       AND id IN (SELECT task_id FROM team_nodes WHERE team_id=?1 AND status='running')",
        [team],
    )?;
    tx.execute(
        "UPDATE team_attempts SET review=json_object('decision',?2)
        WHERE team_id=?1 AND json_extract(review,'$.decision')='pending'",
        [team, state],
    )?;
    tx.execute("UPDATE team_nodes SET status=?2 WHERE team_id=?1 AND status IN ('running','pending','interrupted')",
       [team,state])?;
    Ok(())
}

// An interrupted writer has no resumable proof of where in its model
// loop it stopped. Once dispatch began, even a completed write followed
// by a crash before the answer must never be repeated as a fresh job.
// The task/ops retention trigger protects this evidence until settlement.
fn reconcile_writers(tx: &Transaction<'_>, team: Option<&str>) -> Result<()> {
    let blocked = tx.execute(
        "UPDATE team_nodes SET status='needs_reconciliation'
         WHERE status='interrupted' AND (?1 IS NULL OR team_id=?1)
           AND EXISTS(SELECT 1 FROM ops WHERE tool='apply_patch_set'
             AND (task=team_nodes.task_id OR task IN
               (SELECT task_id FROM team_attempts a WHERE a.team_id=team_nodes.team_id AND a.idx=team_nodes.idx)))",
        [team],
    )?;
    if blocked > 0 {
        tx.execute("UPDATE team_runs SET status='needs_reconciliation'
            WHERE status IN ('interrupted','paused') AND (?1 IS NULL OR id=?1)
            AND EXISTS(SELECT 1 FROM team_nodes WHERE team_id=team_runs.id AND status='needs_reconciliation')",
            [team])?;
        tx.execute(
            "UPDATE team_nodes SET status='cancelled'
            WHERE status IN ('interrupted','pending') AND (?1 IS NULL OR team_id=?1)
            AND team_id IN (SELECT id FROM team_runs WHERE status='needs_reconciliation')",
            [team],
        )?;
    }
    Ok(())
}

// The wake and its owning graph are committed together. At startup only
// interrupted work qualifies. An explicit pause cannot become a timer.
fn arm(tx: &Transaction<'_>, team: Option<&str>) -> Result<()> {
    let now = now_ms();
    tx.execute(
        "UPDATE team_wakes SET next_ms=min(?1+delay_ms,
            (SELECT deadline_ms FROM team_runs WHERE id=team_id))
         WHERE auto_resumes<max_resumes AND blocked=0 AND (?2 IS NULL OR team_id=?2)
         AND team_id IN (SELECT id FROM team_runs WHERE status='interrupted'
            OR (?2 IS NOT NULL AND status='paused'))",
        params![now, team],
    )?;
    tx.execute(
        "UPDATE team_runs SET status='scheduled'
         WHERE status IN ('interrupted','paused') AND (?1 IS NULL OR id=?1)
         AND id IN (SELECT team_id FROM team_wakes WHERE next_ms IS NOT NULL)",
        [team],
    )?;
    Ok(())
}

// Each row is an admitted attempt, even if the process died before task
// creation. A consumed worker or review slot is never reused on restart.
fn attempts(db: &Connection, team: &str, index: usize) -> Result<Vec<Value>> {
    rows(db, "SELECT json_object('slot',slot,'task_id',task_id,'session_id',sid,'agent_id',agent,
        'status',status,'reply',reply,'error_code',error_code,'suspended',json(iif(suspended,'true','false')),
        'usage',json_object('model_rounds',rounds,'tool_attempts',tools),
        'review',json(review))
        FROM team_attempts WHERE team_id=? AND idx=? ORDER BY slot", params![team,index])
}

fn project_attempts(value: &mut Value, history: Vec<Value>) {
    if history.is_empty() {
        return;
    }
    let mut rounds = 0;
    let mut tools = 0;
    let mut reviews = 0;
    for a in &history {
        rounds += a["usage"]["model_rounds"].as_u64().unwrap_or_default();
        tools += a["usage"]["tool_attempts"].as_u64().unwrap_or_default();
        reviews += u64::from(!a["review"].is_null() && a["review"]["backend"] != "contract");
    }
    value["usage"] =
        json!({"model_rounds":rounds+reviews,"tool_attempts":tools,"review_rounds":reviews});
    value["attempts"] = Value::Array(history);
}

enum Revision<'a> {
    Worker(Option<&'a [Option<usize>]>),
    Replace(&'a [Option<usize>]),
    Rollback(&'a std::collections::HashSet<usize>),
}

impl Store {
    pub(crate) fn next_team_wake(&self) -> Result<Option<(String, i64)>> {
        Ok(self
            .db()
            .query_row(
                "SELECT team_id,next_ms FROM team_wakes WHERE next_ms IS NOT NULL
             ORDER BY next_ms,team_id LIMIT 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .optional()?)
    }

    pub(crate) fn disarm_team(&self, team: &str, epoch: i64, blocked: bool) -> Result<bool> {
        self.write(|tx| {
            let changed = tx.execute(
                "UPDATE team_runs SET status='paused'
                WHERE id=?1 AND generation=?2 AND status='scheduled'",
                params![team, epoch],
            )? == 1;
            if changed && blocked {
                tx.execute("UPDATE team_wakes SET blocked=1 WHERE team_id=?", [team])?;
            }
            Ok(changed)
        })
    }

    pub(crate) fn recover_teams(&self) -> Result<()> {
        self.write(|tx|{
            tx.execute("UPDATE team_attempts SET status='interrupted' WHERE status='running'
                 AND NOT EXISTS (SELECT 1 FROM tasks WHERE id=team_attempts.task_id)",[])?;
            tx.execute("UPDATE team_attempts SET review=json_object('decision','interrupted')
                WHERE json_extract(review,'$.decision')='pending'",[])?;
            // A rejection or cancellation may have committed just before the
            // scheduler crashed. Never turn it into a retryable attempt.
            tx.execute("UPDATE team_nodes SET status=(SELECT status FROM tasks WHERE id=team_nodes.task_id)
                WHERE status='running' AND NOT EXISTS(SELECT 1 FROM team_attempts WHERE task_id=team_nodes.task_id)
                AND task_id IN (SELECT id FROM tasks WHERE status IN
                ('cancelled','rejected','expired','failed','needs_input','needs_verification'))",[])?;
            // A pending human decision always outranks automatic recovery.
            tx.execute("UPDATE team_runs SET status='pausing' WHERE status='running'
                AND id IN (SELECT team_id FROM team_wakes)
                AND id IN (SELECT n.team_id FROM team_nodes n JOIN tasks t ON n.task_id=t.id
                    WHERE n.status='running' AND t.status IN ('waiting_approval','paused'))",[])?;
            // Never transfer an approval or suspended child across a team
            // restart. Unspent patch tickets require a new preview and approval.
            tx.execute("UPDATE tasks SET status='cancelled',checkpoint=NULL,approval=NULL,expiry=NULL
                WHERE status IN ('waiting_approval','paused') AND id IN
                (SELECT task_id FROM team_nodes WHERE status='running')",[])?;
            tx.execute("UPDATE team_nodes SET status='interrupted' WHERE status='running'",[])?;
            tx.execute("UPDATE team_runs SET status=CASE
                WHEN NOT EXISTS (SELECT 1 FROM team_nodes WHERE team_id=team_runs.id AND status!='succeeded') THEN 'succeeded'
                WHEN status='pausing' THEN 'paused' ELSE 'interrupted' END WHERE status IN ('running','pausing')",[])?;
            reconcile_writers(tx, None)?;
            arm(tx,None)
        })
    }

    pub(crate) fn list_team_runs(&self) -> Result<Vec<Value>> {
        self.query("SELECT json_object(
            'team_id',id,'created_at',created_at,'generation',generation,'deadline_ms',deadline_ms,
            'next_resume_ms',(SELECT next_ms FROM team_wakes WHERE team_id=t.id AND t.deadline_ms>?1),
            'status',CASE WHEN status IN ('interrupted','paused','scheduled') AND deadline_ms<=?1 THEN 'expired' ELSE status END,
            'total',(SELECT count(*) FROM team_nodes WHERE team_id=t.id),
            'succeeded',(SELECT count(*) FROM team_nodes WHERE team_id=t.id AND status='succeeded'))
            FROM team_runs t ORDER BY t.rowid DESC LIMIT 100",[now_ms()])
    }

    pub(crate) fn create_team(
        &self,
        team: &str,
        request: &Value,
        workspace: &str,
        count: usize,
        deadline: Option<i64>,
    ) -> Result<()> {
        let raw = request.to_string();
        ensure!(raw.len() <= 512 * 1024, "team request exceeds 512 KiB");
        self.write(|tx| {
            tx.execute(
                "INSERT INTO team_runs(id,request,workspace,status,deadline_ms)
                VALUES(?,?,?,'running',?)",
                params![team, raw, workspace, deadline],
            )?;
            if let Some(policy) = request.get("auto_continue") {
                ensure!(
                    deadline.is_some(),
                    "automatic continuation needs a deadline"
                );
                tx.execute(
                    "INSERT INTO team_wakes(team_id,delay_ms,max_resumes) VALUES(?,?,?)",
                    params![
                        team,
                        policy["delay_ms"].as_i64(),
                        policy["max_resumes"].as_i64()
                    ],
                )?;
            }
            for index in 0..count {
                tx.execute(
                    "INSERT INTO team_nodes(team_id,idx,status) VALUES(?,?,'pending')",
                    params![team, index],
                )?;
            }
            Ok(())
        })
    }
    /// Both controller and worker revisions move each
    /// completed node exactly once, retaining its task, session and evidence.
    /// Readers observe the old or the new graph, never a partial relabeling.
    pub(crate) fn revise_team(
        &self,
        team: &str,
        epoch: i64,
        request: &Value,
        mapping: Option<&[Option<usize>]>,
    ) -> Result<()> {
        self.remap_team(team, epoch, request, Revision::Worker(mapping))
    }
    pub(crate) fn rollback_branch(
        &self,
        team: &str,
        epoch: i64,
        graph: &Value,
        reset: &std::collections::HashSet<usize>,
    ) -> Result<()> {
        self.remap_team(team, epoch, graph, Revision::Rollback(reset))
    }
    pub(crate) fn replace_paused(
        &self,
        team: &str,
        epoch: i64,
        request: &Value,
        mapping: &[Option<usize>],
    ) -> Result<()> {
        self.remap_team(team, epoch, request, Revision::Replace(mapping))
    }
    fn remap_team(
        &self,
        team: &str,
        epoch: i64,
        request: &Value,
        revision: Revision<'_>,
    ) -> Result<()> {
        let paused = !matches!(revision, Revision::Worker(_));
        let raw = request.to_string();
        ensure!(raw.len() <= 512 * 1024, "team request exceeds 512 KiB");
        self.write(|tx| {
            ensure!(
                tx.execute(
                    "UPDATE team_runs SET request=?1,generation=generation+?5
                WHERE id=?2 AND generation=?3 AND ((?5=0 AND status IN ('running','pausing')) OR (?5=1 AND status='paused'))
                AND (deadline_ms IS NULL OR deadline_ms>?4)",
                    params![raw, team, epoch, now_ms(),paused]
                )? == 1,
                "inactive team revision"
            );
            let mapping=match revision {
                Revision::Worker(None)=>return Ok(()),
                Revision::Worker(Some(map))|Revision::Replace(map)=>map,
                Revision::Rollback(reset)=>{
                    for i in reset {
                        ensure!(tx.execute("UPDATE team_nodes SET status='pending',task_id=NULL,sid=NULL,result=NULL
                            WHERE team_id=? AND idx=? AND status IN ('pending','succeeded')
                            AND NOT EXISTS (SELECT 1 FROM ops WHERE task=team_nodes.task_id)",
                            params![team,i])?==1,"cannot roll back active or effectful node");
                    }
                    return Ok(());
                }
            };
            ensure!(
                request["jobs"]
                    .as_array()
                    .is_some_and(|j| j.len() == mapping.len())
                    && (1..=crate::agent::MAX_NODES).contains(&mapping.len()),
                "invalid team remapping"
            );
            ensure!(
                !tx.prepare(
                    "SELECT 1 FROM team_nodes WHERE team_id=?1 AND
                (status NOT IN ('pending','succeeded','failed','needs_verification') OR
                (status!='succeeded' AND EXISTS (SELECT 1 FROM ops WHERE task=team_nodes.task_id
                 AND tool='apply_patch_set')))"
                )?
                .exists([team])?,
                "unsafe revision boundary"
            );
            tx.execute(
                "DELETE FROM team_nodes WHERE team_id=? AND status!='succeeded'",
                [team],
            )?;
            tx.execute("UPDATE team_nodes SET idx=-1-idx WHERE team_id=?", [team])?;
            for (idx, old) in mapping.iter().enumerate() {
                if let Some(old) = old {
                    ensure!(
                        tx.execute(
                            "UPDATE team_nodes SET idx=? WHERE team_id=? AND idx=-1-?",
                            params![idx, team, old]
                        )? == 1,
                        "invalid prior node"
                    );
                } else {
                    tx.execute(
                        "INSERT INTO team_nodes(team_id,idx,status) VALUES(?,?,'pending')",
                        params![team, idx],
                    )?;
                }
            }
            ensure!(
                !tx.prepare("SELECT 1 FROM team_nodes WHERE team_id=? AND idx<0")?
                    .exists([team])?,
                "cannot discard completed node"
            );
            Ok(())
        })
    }

    pub(crate) fn request_team_pause(&self, team: &str, epoch: i64) -> Result<bool> {
        Ok(self.exec(
            "UPDATE team_runs SET status='pausing'
             WHERE id=?1 AND generation=?2 AND status='running'
             AND (deadline_ms IS NULL OR deadline_ms>?3)",
            params![team, epoch, now_ms()],
        )? == 1)
    }

    pub(crate) fn restart_team(&self, team: &str, epoch: i64, automatic: bool) -> Result<()> {
        self.write(|tx|{
            let now=now_ms();
            if automatic {
                ensure!(tx.execute("UPDATE team_wakes SET auto_resumes=auto_resumes+1
                    WHERE team_id=? AND next_ms<=? AND auto_resumes<max_resumes AND blocked=0",
                    params![team,now])?==1,"automatic continuation unavailable");
            } else {
                tx.execute("UPDATE team_wakes SET blocked=0 WHERE team_id=?",[team])?;
            }
            // The state predicate prevents a stale timer from resuming a
            // manually paused team. The generation protects later wake-ups.
            ensure!(tx.execute("UPDATE team_runs SET generation=generation+1,status='running'
              WHERE id=?1 AND generation=?2 AND (deadline_ms IS NULL OR deadline_ms>?3)
                AND ((?4 AND status='scheduled') OR (NOT ?4 AND status IN ('interrupted','paused')))",
              params![team,epoch,now,automatic])?==1,"team cannot be resumed");
            tx.execute("UPDATE team_nodes SET task_id=NULL,sid=NULL,status='pending',result=NULL
                WHERE team_id=? AND status='interrupted'",[team])?;
            Ok(())
        })
    }
    pub(crate) fn begin_team_child(
        &self,
        team: &str,
        epoch: i64,
        index: usize,
        w: &Work,
        slot: Option<usize>,
    ) -> Result<()> {
        self.write(|tx| {
            if slot == Some(2) {
                ensure!(tx.prepare("SELECT 1 FROM team_attempts WHERE team_id=? AND idx=? AND slot=1 AND
                    ((status='succeeded' AND json_extract(review,'$.decision')='retry')
                    OR (status='failed' AND error_code='execution_failed' AND tools=0 AND suspended=0))")?
                    .exists(params![team, index])?, "alternate not eligible");
            }
            ensure!(tx.execute(
                "UPDATE team_nodes SET status='running',task_id=?1,sid=?2
                WHERE team_id=?3 AND idx=?4 AND (status='pending' OR (?6=2 AND status='running')) AND EXISTS
                (SELECT 1 FROM team_runs WHERE id=?3 AND status='running' AND generation=?5
                AND (deadline_ms IS NULL OR deadline_ms>?7)
                AND (?6 IS NOT NULL)=(json_type(request,'$.jobs['||?4||'].review') IS NOT NULL)
                AND (?6 IS NOT 2 OR json_type(request,'$.jobs['||?4||'].review.alternate')='object'))",
                params![w.task, w.session, team, index, epoch, slot, now_ms()]
            )? == 1,"inactive team");
            if let Some(slot) = slot {
                tx.execute("INSERT INTO team_attempts(team_id,idx,slot,task_id,sid,agent)
                    VALUES(?,?,?,?,?,?)",params![team, index, slot, w.task, w.session, w.scope.agent])?;
            }
            Ok(())
        })
    }

    pub(crate) fn fail_team_admission(&self, task: &str) -> Result<()> {
        self.exec(
            "UPDATE team_attempts SET status='failed',error_code='admission_failed'
            WHERE task_id=? AND status='running'",
            [task],
        )?;
        Ok(())
    }

    pub(crate) fn team_attempts(&self, team: &str, index: usize) -> Result<Vec<Value>> {
        attempts(&self.db(), team, index)
    }

    // A reservation counts against the review budget before the provider
    // request starts. Only that generation may replace the pending verdict.
    pub(crate) fn record_team_review(
        &self,
        team: &str,
        epoch: i64,
        task: &str,
        verdict: Option<&Value>,
    ) -> Result<()> {
        let reviewing = verdict.is_none();
        let body = verdict
            .cloned()
            .unwrap_or_else(|| json!({"decision":"pending"}));
        ensure!(self.exec("UPDATE team_attempts SET review=?1
             WHERE team_id=?2 AND task_id=?3 AND status='succeeded'
             AND ((?4 AND review IS NULL) OR (NOT ?4 AND json_extract(review,'$.decision')='pending'))
             AND EXISTS(SELECT 1 FROM team_runs WHERE id=?2 AND generation=?5
                AND (status='running' OR (NOT ?4 AND status='pausing'))
                AND (deadline_ms IS NULL OR deadline_ms>?6))",
             params![body.to_string(), team, task, reviewing, epoch, now_ms()])?==1,"inactive team review");
        Ok(())
    }

    pub(crate) fn save_team_result(
        &self,
        team: &str,
        epoch: i64,
        index: usize,
        result: &Value,
    ) -> Result<()> {
        // Persist no approvals, tool previews, raw model errors, or model input.
        let mut safe = json!({});
        for key in [
            "ok",
            "status",
            "session_id",
            "task_id",
            "reply",
            "usage",
            "error_code",
            "blocked_by",
        ] {
            if let Some(v) = result.get(key) {
                safe[key] = v.clone();
            }
        }
        let status = text(result, "status");
        ensure!(
            self.exec(
                "UPDATE team_nodes SET status=?1,result=?2
            WHERE team_id=?3 AND idx=?4 AND status IN ('pending','running','succeeded')
            AND (?1!='succeeded' OR NOT EXISTS (SELECT 1 FROM team_attempts WHERE team_id=?3 AND idx=?4)
                 OR EXISTS(SELECT 1 FROM team_attempts WHERE team_id=?3 AND idx=?4
                  AND task_id=json_extract(?2,'$.task_id') AND reply=json_extract(?2,'$.reply')
                  AND status='succeeded' AND json_extract(review,'$.decision')='accept'))
            AND EXISTS(SELECT 1 FROM team_runs WHERE id=?3 AND status IN ('running','pausing')
                AND generation=?5 AND (deadline_ms IS NULL OR deadline_ms>?6))",
                params![status, safe.to_string(), team, index, epoch,now_ms()]
            )? == 1,
            "inactive team"
        );
        Ok(())
    }

    pub(crate) fn finish_team(&self, team: &str, epoch: i64, status: &str) -> Result<bool> {
        self.write(|tx| {
            // A shutdown must not forget an acknowledged pause. Cancellation
            // remains available for teams without an active worker.
            let should_arm = matches!(status, "paused" | "interrupted")
                && tx
                    .prepare(
                        "SELECT 1 FROM team_runs JOIN team_wakes ON id=team_id
                 WHERE id=? AND status='running'",
                    )?
                    .exists([team])?;
            let changed = tx.execute(
                "UPDATE team_runs SET status=CASE
                WHEN status='pausing' AND ?1='interrupted' THEN 'paused' ELSE ?1 END
                WHERE id=?2 AND generation=?3 AND (status IN ('running','pausing')
                    OR (?1='cancelled' AND status IN ('interrupted','paused','scheduled')))",
                params![status, team, epoch],
            )? == 1;
            if changed && matches!(status, "expired" | "cancelled" | "interrupted") {
                revoke_children(
                    tx,
                    team,
                    if status == "interrupted" {
                        "interrupted"
                    } else {
                        "cancelled"
                    },
                )?;
            }
            if changed && status == "paused" {
                // A pause may have arrived between the worker and the reviewer.
                tx.execute(
                    "UPDATE team_nodes SET status='pending',task_id=NULL,sid=NULL
                    WHERE team_id=? AND status='running' AND EXISTS(SELECT 1 FROM team_attempts
                    WHERE task_id=team_nodes.task_id)",
                    [team],
                )?;
            }
            if changed && status == "interrupted" {
                reconcile_writers(tx, Some(team))?;
            }
            if changed && should_arm {
                arm(tx, Some(team))?;
            }
            Ok(changed)
        })
    }

    pub(crate) fn team_snapshot(&self, team: &str) -> Result<Snapshot> {
        ensure!(valid_key(team), "invalid team id");
        self.write(|tx|{
            expire_approvals(tx)?;
            if tx.execute("UPDATE team_runs SET status='expired' WHERE id=?1 AND status IN ('interrupted','paused','scheduled') AND deadline_ms<=?2",
                params![team,now_ms()])?==1 {
                revoke_children(tx,team,"cancelled")?;
            }
            let (raw,mut snapshot)=tx.query_row("SELECT request,workspace,status,generation,created_at,deadline_ms FROM team_runs WHERE id=?",[team],|r|{
                Ok((r.get::<_,String>(0)?,Snapshot{wake:None,request:Value::Null,workspace:r.get(1)?,status:r.get(2)?,generation:r.get(3)?,created_at:r.get(4)?,deadline:r.get(5)?,results:Vec::new()}))
            }).optional()?.context("unknown team")?;
            snapshot.request=serde_json::from_str(&raw)?;
            snapshot.wake=tx.query_row(
                "SELECT next_ms,auto_resumes,blocked FROM team_wakes WHERE team_id=?",
                [team],|r|Ok(json!({"next_resume_ms":r.get::<_,Option<i64>>(0)?,
                    "auto_resumes":r.get::<_,i64>(1)?,"resume_blocked":r.get::<_,bool>(2)?}))).optional()?;
            let mut q=tx.prepare("SELECT n.status,n.task_id,n.sid,n.result,t.status,s.rounds,s.attempts,s.error_code
                FROM team_nodes n LEFT JOIN tasks t ON n.task_id=t.id LEFT JOIN task_summary s ON n.task_id=s.task
                WHERE n.team_id=? ORDER BY n.idx")?;
            let mut rows=q.query([team])?;
            while let Some(r)=rows.next()? {
                let state:String=r.get(0)?;
                let index=snapshot.results.len();
                let reviewed=snapshot.request["jobs"][index].get("review").is_some();
                let mut value=if let Some(body)=r.get::<_,Option<String>>(3)? {
                    serde_json::from_str(&body)?
                } else {
                    let mut status=if state=="running"{r.get::<_,Option<String>>(4)?.unwrap_or(state)}else{state};
                    if reviewed && status=="succeeded" {
                        status="reviewing".to_owned();
                    }
                    json!({"status":status, "task_id":r.get::<_,Option<String>>(1)?,"session_id":r.get::<_,Option<String>>(2)?})
                };
                if let Some(rounds)=r.get::<_,Option<u64>>(5)? {
                    value["usage"]=json!({"model_rounds":rounds,"tool_attempts":r.get::<_,u64>(6)?});
                }
                if let Some(code)=r.get::<_,Option<String>>(7)? {value["error_code"]=json!(code)}
                if value["status"]=="needs_reconciliation" {
                    value["error_code"]=json!("team_write_needs_review");
                }
                if reviewed {
                    project_attempts(&mut value,attempts(tx,team,index)?);
                }
                snapshot.results.push(value);
            }
            Ok(snapshot)
        })
    }
}
/// Chronological changes for one logical editor across both attempts. Only
/// exact assigned files may appear in the verifier's input.
#[derive(Default)]
pub(crate) struct EditTrail {
    pub patches: Vec<Value>,
    pub versions: std::collections::BTreeMap<String, String>,
    read: std::collections::BTreeSet<String>,
    second: bool,
    previews: std::collections::BTreeSet<String>,
}

impl EditTrail {
    /// Private previews and commits both use this guard. The fallback must
    /// read the current contents before constructing its first correction.
    pub(crate) fn permit(&self, args: &Value) -> Result<()> {
        ensure!(
            !self.second || self.versions.keys().all(|path| self.read.contains(path)),
            "read every assigned file before preparing a correction"
        );
        if let Some(base) = args["base"].as_str() {
            ensure!(
                self.previews.contains(base),
                "preview the current edits in this attempt before applying"
            );
        }
        let used: usize = self
            .patches
            .iter()
            .map(|p| p["edits"].to_string().len())
            .sum();
        ensure!(
            self.patches.len() < 16 && used + args["edits"].to_string().len() <= 32768,
            "reviewed edits exceed the node's receipt budget"
        );
        Ok(())
    }
}

impl Store {
    pub(crate) fn team_edits(&self, task: &str) -> Result<Option<EditTrail>> {
        let db = self.db();
        let Some((team,index,slot))=db.query_row(
          "SELECT a.team_id,a.idx,a.slot FROM team_attempts a JOIN team_runs r ON r.id=a.team_id
           WHERE a.task_id=? AND json_type(r.request,'$.jobs['||a.idx||'].request.allowed_write_paths')='array'",
          [task],|r|Ok((r.get::<_,String>(0)?,r.get::<_,usize>(1)?,r.get::<_,usize>(2)?))).optional()? else{return Ok(None)};
        let mut trail = EditTrail {
            second: slot == 2,
            ..Default::default()
        };
        let records = rows(
            &db,
            "SELECT json_object('op',o.id,'slot',a.slot,'body',json(e.body))
            FROM team_attempts a JOIN ops o ON o.task=a.task_id
            LEFT JOIN team_edit_receipts e ON e.op=o.id
            WHERE a.team_id=?1 AND a.idx=?2 AND a.slot<=?3 AND
            ((o.tool='apply_patch_set' AND o.state IN ('succeeded','unknown')) OR e.op IS NOT NULL)
            ORDER BY o.rowid",
            params![team, index, slot],
        )?;
        for mut r in records {
            let body = r["body"].take();
            ensure!(!body.is_null(), "missing patch receipt");
            if let Some(path) = body["read"].as_str() {
                if r["slot"] == slot {
                    trail.read.insert(path.to_owned());
                }
                continue;
            }
            if let Some(base) = body["base"].as_str() {
                if r["slot"] == slot {
                    trail.previews.insert(base.to_owned());
                }
                continue;
            }
            trail.previews.clear();
            let versions = serde_json::from_value::<std::collections::BTreeMap<String, String>>(
                body["versions"].clone(),
            )?;
            trail.versions.extend(versions);
            trail.patches.push(json!({"operation_id":r["op"],"slot":r["slot"],"files":body["files"],"edits":body["edits"]}));
        }
        Ok(Some(trail))
    }

    /// Write effect and evidence together under the same dispatcher resource
    /// lock. Never save read contents, tickets, workspace paths or raw prompts.
    pub(crate) fn record_team_tool(&self, op: &str, state: &str, body: &Value) -> Result<()> {
        self.write(|tx|{
            ensure!(tx.execute("UPDATE ops SET state=? WHERE id=? AND state='dispatching'",params![state,op])?==1,"inactive operation");
            tx.execute("INSERT INTO team_edit_receipts(op,task,body)
               SELECT o.id,o.task,?2 FROM ops o
                JOIN team_attempts a ON a.task_id=o.task
                JOIN team_runs r ON r.id=a.team_id
                WHERE o.id=?1 AND r.status IN ('running','pausing')
                 AND json_type(r.request,'$.jobs['||a.idx||'].request.allowed_write_paths')='array'
                 AND (o.tool IN ('apply_patch_set','preview_patch_set') OR (o.tool='read_file' AND a.slot=2
                      AND json_extract(?2,'$.read') IN (SELECT value FROM json_each(r.request,'$.jobs['||a.idx||'].request.allowed_write_paths'))))",
                params![op,body.to_string()])?;
            Ok(())
        })
    }
}
