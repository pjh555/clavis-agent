//! Agent-scoped dialogue recall and an operation timeline with no private
//! payloads. The runtime may fetch complete recent pairs, but must run them
//! through context::for_request before calling a model.
use super::{threads::visible_text, *};
use crate::context::{ARCHIVED, HISTORY_LIMIT};

const HISTORY_BYTES: usize = 262_144;

fn validate_scope(sid: &str, agent: &str) -> Result<()> {
    ensure!(
        valid_key(sid) && (agent.is_empty() || valid_key(agent)),
        "invalid dialogue scope"
    );
    Ok(())
}

fn snippet(body: &str, needle: &str) -> String {
    // ASCII folding keeps byte offsets unchanged. Non-ASCII queries use
    // the literal UTF-8 sequence, as in SQLite's built-in lower().
    let location = body.to_ascii_lowercase().find(needle).unwrap_or(0);
    let begin = body.floor_char_boundary(location.saturating_sub(128));
    let end = body.floor_char_boundary((location + needle.len() + 384).min(body.len()));
    format!(
        "{}{}{}",
        if begin > 0 { "…" } else { "" },
        &body[begin..end],
        if end < body.len() { "…" } else { "" }
    )
}

impl Store {
    /// No action-only tasks, incomplete answers, cross-agent turns or raw
    /// tool results. A byte limit also bounds the serialized checkpoint.
    pub fn history(&self, sid: &str, agent: &str) -> Result<Vec<Value>> {
        validate_scope(sid, agent)?;
        let db = self.db();
        let mut q = db.prepare_cached(
            "SELECT prompt,reply FROM tasks
           WHERE sid=? AND agent=? AND status='succeeded' AND prompt<>'' AND reply<>''
           ORDER BY rowid DESC LIMIT ?",
        )?;
        let mut r = q.query(params![sid, agent, HISTORY_LIMIT])?;
        let mut records = Vec::new();
        let mut bytes = 0;
        while let Some(row) = r.next()? {
            let prompt = row.get_ref(0)?.as_str()?;
            let reply = row.get_ref(1)?.as_str()?;
            if visible_text(prompt) != prompt || visible_text(reply) != reply {
                continue;
            }
            let pair = [
                json!({"role":"user","content":prompt,(ARCHIVED):true}),
                json!({"role":"assistant","content":reply,(ARCHIVED):true}),
            ];
            bytes += serde_json::to_vec(&pair)?.len();
            if bytes > HISTORY_BYTES {
                break;
            }
            records.push(pair);
        }
        Ok(records.into_iter().rev().flatten().collect())
    }

    /// Search successful dialogue on demand. Do not make matching text
    /// part of future prompts unless the host deliberately supplies it.
    pub fn recall_history(
        &self,
        sid: &str,
        agent: &str,
        query: &str,
        limit: i64,
    ) -> Result<Vec<Value>> {
        validate_scope(sid, agent)?;
        let needle = query.trim().to_ascii_lowercase();
        ensure!(
            !needle.is_empty() && needle.len() <= 256 && !needle.contains('\0'),
            "invalid dialogue query"
        );
        let db = self.db();
        let mut q = db.prepare_cached(
            "SELECT id,ts,prompt,reply FROM tasks
           WHERE sid=?1 AND agent=?2 AND status='succeeded' AND prompt<>'' AND reply<>''
             AND (instr(lower(prompt),?3)>0 OR instr(lower(reply),?3)>0)
           ORDER BY rowid DESC LIMIT 128",
        )?;
        let mut r = q.query([sid, agent, &needle])?;
        let mut output = Vec::new();
        while let Some(row) = r.next()? {
            let prompt = row.get_ref(2)?.as_str()?;
            let reply = row.get_ref(3)?.as_str()?;
            // Redact the entire pair *before* extracting snippets. A match
            // could otherwise disclose a secret just beyond its label.
            if visible_text(prompt) != prompt || visible_text(reply) != reply {
                continue;
            }
            output.push(json!({
                "task_id":row.get_ref(0)?.as_str()?,
                "session_id":sid,"agent_id":agent,"created_at":row.get::<_,i64>(1)?,
                "prompt":snippet(prompt,&needle),"reply":snippet(reply,&needle)
            }));
            if output.len() >= limit.clamp(1, 32) as usize {
                break;
            }
        }
        Ok(output)
    }

    /// Strict task and thread lookup. A cursor from another task cannot
    /// reveal rows outside this task. Imported rows describe snapshots only.
    pub fn timeline(&self, sid: &str, task: &str, after: i64) -> Result<Vec<Value>> {
        ensure!(
            valid_key(sid) && valid_key(task) && after >= 0,
            "invalid timeline scope or cursor"
        );
        self.write(expire_approvals)?;
        self.query(
            "SELECT json_object(
              'seq',h.seq,'task_id',t.id,'session_id',t.sid,'agent_id',t.agent,
              'kind',CASE WHEN h.op IS NULL THEN 'task' ELSE 'operation' END,
              'operation_id',h.op,'tool',o.tool,'state',h.state,'ts',h.ts,
              'imported',json(iif(h.imported=1,'true','false')))
            FROM timeline h JOIN tasks t ON h.task=t.id LEFT JOIN ops o ON o.id=h.op
            WHERE t.sid=? AND h.task=? AND h.seq>? ORDER BY h.seq LIMIT 64",
            params![sid, task, after],
        )
    }
}
