use super::*;

pub(crate) fn track(tx: &Transaction<'_>, w: &Work) -> Result<()> {
    if w.use_model
        && w.scope.recall_requested
        && w.scope.permits("recall_memory")
        && w.scope.parent_agent.is_empty()
        && let Some(ns) = w.scope.memory_namespace.as_deref()
    {
        tx.execute(
            "INSERT INTO memory_inputs(task,ns,sid) VALUES(?,?,?)",
            params![w.task, storage_namespace(&w.scope.agent, ns)?, w.session],
        )?;
    }
    Ok(())
}

fn expire(tx: &Transaction<'_>) -> Result<()> {
    tx.execute(
        "UPDATE memory_jobs SET status='expired',review=NULL,proposal=NULL
        WHERE status IN ('extracting','merging','pending_review') AND expires<=unixepoch()",
        [],
    )?;
    Ok(())
}

fn accept(tx: &Transaction<'_>, owner: &str, ns: &str, job: &str, ticket: &str) -> Result<()> {
    let physical = storage_namespace(owner, ns)?;
    let payload: String = tx
        .query_row(
            "SELECT proposal FROM memory_jobs
        WHERE id=? AND ns=? AND status='pending_review' AND review=? AND expires>unixepoch()",
            params![job, physical, ticket],
            |r| r.get(0),
        )
        .optional()?
        .context("review unavailable")?;
    // Remove the pending state in the same transaction before triggering
    // normal memory invalidation. Any subsequent error rolls everything back.
    tx.execute(
        "UPDATE memory_jobs SET status='accepted',proposal=NULL,review=NULL WHERE id=?",
        [job],
    )?;
    let proposals: Vec<Value> = serde_json::from_str(&payload)?;
    for change in proposals {
        let key = text(&change, "key");
        ensure!(valid_key(key), "invalid proposal");
        let mut prior = rows(
            tx,
            "SELECT body FROM memory WHERE ns=? AND key=? AND
            (expires=0 OR expires>unixepoch())",
            params![physical, key],
        )?
        .pop();
        if let Some(old) = prior.as_mut() {
            upgrade(old);
            ensure!(old["pinned"] == false && clean(old), "protected memory");
        }
        let version = prior
            .as_ref()
            .map(|v| text(v, "version"))
            .unwrap_or("absent");
        ensure!(
            change["expected_version"] == version,
            "stale memory proposal"
        );
        let input = json!({"value":change["value"],"source":"consolidation"});
        let mut item = new_record(&input, owner, ns, key, prior.as_ref())?;
        item["version"] = json!(id());
        item["updated_at"] = json!(now());
        let expires = item["expires_at"].as_i64().context("invalid expiry")?;
        tx.execute(
            "INSERT OR REPLACE INTO memory(ns,key,body,expires) VALUES(?,?,?,?)",
            params![physical, key, item.to_string(), expires],
        )?;
    }
    Ok(())
}

const SUMMARY: &str = "json_object('job_id',id,'session_id',sid,'status',status,
    'created_at',created,'expires_at',expires,'sources',sources,
    'model_rounds',rounds,'changes',changes)";

impl Store {
    /// Return only scoped user prompts. Never read model messages, tool
    /// results, attachment data, summaries or approval payloads.
    pub(crate) fn begin_memory_job(
        &self,
        owner: &str,
        ns: &str,
        sid: &str,
        job: &str,
    ) -> Result<Vec<Value>> {
        let physical = storage_namespace(owner, ns)?;
        self.write(|tx| {
            expire(tx)?;
            let source = rows(
                tx,
                "SELECT json_object('task',t.id,'prompt',t.prompt)
                FROM tasks t JOIN memory_inputs m ON t.id=m.task
                WHERE t.sid=? AND t.agent=? AND m.ns=? AND t.status='succeeded'
                    AND t.prompt<>'' AND t.reply<>'' AND length(CAST(t.prompt AS BLOB))<=4096
                    AND NOT EXISTS(SELECT 1 FROM team_nodes n WHERE n.task_id=t.id)
                ORDER BY t.rowid DESC LIMIT 32",
                params![sid, owner, physical],
            )?;
            let mut sources = vec![];
            let mut total = 0;
            for row in source {
                let prompt = text(&row, "prompt");
                if prompt.is_empty() || prompt.starts_with('/') || !clean(&json!({"value":prompt}))
                {
                    continue;
                }
                total += prompt.len();
                if total > 16384 || sources.len() == 16 {
                    break;
                }
                sources.push(row);
            }
            ensure!(!sources.is_empty(), "no eligible scoped prompts");
            sources.reverse();
            ensure!(
                tx.execute(
                    "INSERT OR IGNORE INTO memory_jobs(id,ns,sid,status,sources,expires)
                VALUES(?,?,?,'extracting',?,unixepoch()+86400)",
                    params![job, physical, sid, sources.len()]
                )? == 1,
                "memory job already active in namespace"
            );
            tx.execute(
                "DELETE FROM memory_jobs WHERE id IN
                (SELECT id FROM memory_jobs WHERE ns=? AND status NOT IN
                ('extracting','merging','pending_review') ORDER BY rowid DESC LIMIT -1 OFFSET 99)",
                [physical],
            )?;
            Ok(sources)
        })
    }

    pub(crate) fn memory_job_control(
        &self,
        owner: &str,
        ns: &str,
        action: &str,
        job: &str,
        ticket: &str,
    ) -> Result<Value> {
        let physical = storage_namespace(owner, ns)?;
        self.write(|tx|{
            expire(tx)?;
            match action {
                "list"=>{
                    let items=rows(tx,&format!("SELECT {SUMMARY} FROM memory_jobs WHERE ns=? ORDER BY rowid DESC LIMIT 100"),[physical])?;
                    return Ok(json!({"ok":true,"jobs":items}));
                }
                "accept"=>accept(tx,owner,ns,job,ticket)?,
                "reject"|"cancel"=>{
                    let status=if action=="reject" {"rejected"} else {"cancelled"};
                    ensure!(tx.execute("UPDATE memory_jobs SET status=?1,review=NULL,proposal=NULL
                        WHERE ns=?2 AND id=?3 AND ((?1='cancelled' AND status IN ('extracting','merging'))
                        OR (?1='rejected' AND status='pending_review'))",
                        params![status,physical,job])?==1,"memory job unavailable");
                }
                "status"=>(),
                _=>anyhow::bail!("unknown job action")
            }
            let mut v=rows(tx,&format!("SELECT {SUMMARY} FROM memory_jobs WHERE ns=? AND id=?"),
                params![physical,job])?.pop().context("unknown memory job")?;
            if v["status"]=="pending_review" {
                let (review,proposal):(String,String)=tx.query_row("SELECT review,proposal FROM memory_jobs WHERE id=?",
                    [job],|r|Ok((r.get(0)?,r.get(1)?)))?;
                v["review_id"]=json!(review);
                v["proposals"]=serde_json::from_str(&proposal)?;
            }
            v["ok"]=json!(true);
            Ok(v)
        })
    }

    pub(crate) fn memory_review(&self, job: &str, changes: &[Value]) -> Result<()> {
        let earliest = changes
            .iter()
            .filter_map(|v| v["expires_at"].as_i64().filter(|n| *n > 0))
            .min()
            .unwrap_or(i64::MAX);
        let (state, review, body) = if changes.is_empty() {
            ("no_change", None, None)
        } else {
            (
                "pending_review",
                Some(id()),
                Some(serde_json::to_string(changes)?),
            )
        };
        ensure!(self.exec("UPDATE memory_jobs SET status=?,review=?,proposal=?,changes=?,expires=min(expires,?)
            WHERE id=? AND status IN ('extracting','merging') AND expires>unixepoch()",
            params![state,review,body,changes.len(),earliest,job])?==1,"job no longer active");
        Ok(())
    }
}

impl Store {
    pub(crate) fn memory_duplicate(&self, owner: &str, ns: &str, value: &str) -> Result<bool> {
        let db = self.db();
        let mut statement = db.prepare_cached(
            "SELECT json_extract(body,'$.value') FROM memory
            WHERE ns=? AND (expires=0 OR expires>unixepoch())",
        )?;
        let mut data = statement.query([storage_namespace(owner, ns)?])?;
        while let Some(row) = data.next()? {
            let raw = row.get_ref(0)?.as_str()?;
            if raw
                .lines()
                .any(|line| crate::memory::search::normalized(line) == value)
            {
                return Ok(true);
            }
        }
        Ok(false)
    }
}
