//! A thread can exist before its first turn. This projection never serializes
//! a checkpoint, tool input/output, approval ticket or provider configuration.
use super::*;

// Hide messages containing common credential markers. Ordinary conversation
// text is still private user data and the host must authenticate thread reads.
pub(super) fn visible_text(text: &str) -> &str {
    let lower = text.to_ascii_lowercase();
    if [
        "authorization:",
        "bearer ",
        "password",
        "passwd",
        "api_key",
        "apikey",
        "api-key",
        "access_token",
        "refresh_token",
        "token=",
        "secret=",
        "client_secret",
        "api token",
        "x-clavis-token",
        "session_token",
        "api key",
        "private key-----",
        "cookie:",
        "密码",
        "密钥",
    ]
    .iter()
    .any(|key| lower.contains(key))
        || lower.match_indices("sk-").any(|(pos, _)| {
            lower[..pos]
                .chars()
                .next_back()
                .is_none_or(|ch| !ch.is_ascii_alphanumeric())
        })
    {
        "[redacted]"
    } else {
        text
    }
}

impl Store {
    pub fn create_thread(&self) -> Result<String> {
        let sid = id();
        self.exec("INSERT INTO threads(id) VALUES(?)", [&sid])?;
        Ok(sid)
    }

    /// Extend only the still-running turn. Use a byte budget like the chat endpoint.
    pub fn append_input(&self, task: &str, input: &str) -> Result<()> {
        ensure!(
            !input.trim().is_empty() && input.len() <= 65_536,
            "missing or oversized message"
        );
        let count = self.exec(
            "UPDATE tasks SET prompt=CASE WHEN prompt='' THEN ?1 ELSE prompt||char(10)||?1 END
             WHERE id=?2 AND status='running' AND
             length(CAST(prompt AS BLOB))+length(CAST(?1 AS BLOB))+(prompt<>'')<=65536",
            [input, task],
        )?;
        ensure!(count == 1, "inactive task or oversized message");
        Ok(())
    }

    /// Return the most recent 50 turns in conversation order. Operation rows
    /// and the pending tool name suffice to reconstruct visible tool progress.
    pub fn thread(&self, sid: &str) -> Result<Value> {
        ensure!(valid_key(sid), "invalid session_id");
        self.write(expire_approvals)?;
        let db = self.db();
        let created: i64 = db
            .query_row("SELECT created_at FROM threads WHERE id=?", [sid], |row| {
                row.get(0)
            })
            .optional()?
            .context("thread not found")?;
        let mut turns = Vec::new();
        let mut query = db.prepare_cached(
            "SELECT id,status,ts,substr(prompt,1,4096),substr(reply,1,8192),
                CASE WHEN status='waiting_approval' AND json_valid(checkpoint)
                     THEN substr(json_extract(checkpoint,'$.actions[0].name'),1,128) END
             FROM tasks WHERE sid=? ORDER BY rowid DESC LIMIT 50",
        )?;
        let mut tasks = query.query([sid])?;
        let mut operations = db.prepare_cached(
            "SELECT id,substr(tool,1,128),state,ts FROM ops WHERE task=? ORDER BY rowid LIMIT ?",
        )?;
        while let Some(task) = tasks.next()? {
            let turn = task.get_ref(0)?.as_str()?;
            let status = task.get_ref(1)?.as_str()?;
            let prompt = task.get_ref(3)?.as_str()?;
            let reply = task.get_ref(4)?.as_str()?;
            let mut items = Vec::new();
            if !prompt.is_empty() {
                items.push(json!({"id":format!("{turn}-user"),"type":"userMessage","text":visible_text(prompt)}));
            }
            let mut ops = operations.query(params![turn, MAX_GOAL_STEPS])?;
            let mut count = 0;
            while let Some(op) = ops.next()? {
                items.push(json!({
                    "type":"toolCall", "id":op.get_ref(0)?.as_str()?,
                    "name":op.get_ref(1)?.as_str()?, "status":op.get_ref(2)?.as_str()?,
                    "created_at":op.get::<_,i64>(3)?
                }));
                count += 1;
            }
            if let Some(name) = task.get::<_, Option<String>>(5)? {
                items.push(json!({
                    "type":"toolCall", "id":format!("{turn}-pending-{count}"),
                    "name":name, "status":"waiting_approval"
                }));
            }
            if !reply.is_empty() {
                items.push(json!({"id":format!("{turn}-answer"),"type":"agentMessage","text":visible_text(reply)}));
            }
            turns.push(json!({
                "id":turn,"status":status,"created_at":task.get::<_,i64>(2)?,"items":items
            }));
        }
        turns.reverse();
        Ok(json!({"id":sid,"created_at":created,"turns":turns}))
    }
}
