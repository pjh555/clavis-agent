//! Mutations read, check and replace within one transaction. Version tokens
//! change on every update, including delete + recreate and expiry + recreate.
use super::*;
mod jobs;
mod vectors;
use crate::memory::search::Query;
pub(super) use jobs::track;

// A control character is outside valid_key. Old unscoped namespaces therefore
// cannot collide with an agent, even if names contain slashes or punctuation.
fn storage_namespace(owner: &str, ns: &str) -> Result<String> {
    ensure!(valid_key(ns), "invalid namespace");
    if owner.is_empty() {
        return Ok(ns.to_owned());
    }
    ensure!(valid_key(owner), "invalid agent_id");
    Ok(format!("\u{1f}{owner}\u{1f}{ns}"))
}

fn clean(item: &Value) -> bool {
    ["key", "namespace", "value", "kind", "source", "agent_id"]
        .iter()
        .all(|k| {
            let s = text(item, k);
            let lower = s.to_ascii_lowercase();
            !matches!(
                lower.as_str(),
                "token" | "secret" | "bearer" | "authorization" | "cookie"
            ) && threads::visible_text(s) == s
                && ![
                    "ghp_",
                    "github_pat_",
                    "glpat-",
                    "xoxb-",
                    "token:",
                    "token\":",
                    "secret:",
                    "secret\":",
                    "token =",
                    "secret =",
                    "令牌",
                    "口令",
                ]
                .iter()
                .any(|key| lower.contains(key))
                && !lower.split_whitespace().any(|word| {
                    word.split_once("://").is_some_and(|(_, s)| {
                        s.split('/')
                            .next()
                            .is_some_and(|authority| authority.contains('@'))
                    })
                })
        })
}

fn upgrade(item: &mut Value) {
    // Legacy rows are immutable once upgraded. "legacy" cannot match a new version.
    if item["version"].is_null() {
        item["version"] = json!("legacy");
    }
    if item["pinned"].is_null() {
        item["pinned"] = json!(false);
    }
}

fn new_record(b: &Value, owner: &str, ns: &str, key: &str, old: Option<&Value>) -> Result<Value> {
    let value = text(b, "value");
    ensure!(
        !value.is_empty() && value.len() <= 32768,
        "invalid memory value"
    );
    let old = old.unwrap_or(&Value::Null);
    ensure!(
        b.get("ttl_days").is_none() || b.get("expires_at").is_none(),
        "specify only one expiry"
    );
    let expires = if let Some(ttl) = b.get("ttl_days") {
        let days = ttl.as_f64().context("invalid ttl")?;
        ensure!((0.0..=36500.).contains(&days), "invalid ttl");
        now() + (days * 86400.) as i64
    } else if let Some(ts) = b.get("expires_at") {
        ts.as_i64().filter(|v| *v >= 0).context("invalid expiry")?
    } else {
        old["expires_at"].as_i64().unwrap_or(0)
    };
    let field = |name: &str| b.get(name).or_else(|| old.get(name));
    let confidence = field("confidence")
        .map_or(Some(0.7), Value::as_f64)
        .filter(|v| (0.0..=1.0).contains(v))
        .context("invalid confidence")?;
    let pinned = field("pinned")
        .map_or(Some(false), Value::as_bool)
        .context("invalid pinned")?;
    let kind = field("kind")
        .map_or(Some("fact"), Value::as_str)
        .filter(|s| valid_key(s))
        .context("invalid kind")?;
    let source = field("source")
        .map_or(Some("api"), Value::as_str)
        .filter(|s| valid_key(s))
        .context("invalid source")?;
    let item = json!({"namespace":ns,"agent_id":owner,"key":key,"value":value,"kind":kind,
        "confidence":confidence,"source":source,"expires_at":expires,"pinned":pinned});
    ensure!(clean(&item), "credential-like memory rejected");
    Ok(item)
}

impl Store {
    pub(crate) fn validate_memory_input(item: &Value) -> Result<()> {
        ensure!(clean(item), "credential-like memory rejected");
        Ok(())
    }

    pub(crate) fn change_memory(
        &self,
        action: &str,
        owner: &str,
        ns: &str,
        b: &Value,
    ) -> Result<Value> {
        let ns_db = storage_namespace(owner, ns)?;
        let key = if action == "write" && b.get("key").is_none() {
            id()
        } else {
            text(b, "key").to_owned()
        };
        ensure!(valid_key(&key), "invalid memory key");
        let expected = b
            .get("expected_version")
            .map(|v| {
                v.as_str()
                    .filter(|s| valid_key(s))
                    .context("invalid expected_version")
            })
            .transpose()?;
        let overwrite = b
            .get("overwrite")
            .map_or(Some(false), Value::as_bool)
            .context("invalid overwrite")?;
        self.write(|tx| {
            let mut current = rows(
                tx,
                "SELECT body FROM memory WHERE ns=? AND key=?
                 AND (expires=0 OR expires>unixepoch())",
                params![ns_db, key],
            )?
            .pop();
            if let Some(item) = current.as_mut() {
                upgrade(item);
            }
            let version = current
                .as_ref()
                .map(|v| text(v, "version"))
                .unwrap_or("absent");
            let conflict = json!({"ok":false,"conflict":true,"current_version":version});
            if expected.is_some_and(|v| v != version) {
                return Ok(conflict);
            }
            if action == "forget" {
                let removed = tx.execute(
                    "DELETE FROM memory WHERE ns=? AND key=?",
                    params![ns_db, key],
                )?;
                tx.execute(
                    "DELETE FROM objects WHERE kind='conflict'
                     AND coalesce(json_extract(body,'$.agent_id'),'')=?
                     AND json_extract(body,'$.namespace')=? AND json_extract(body,'$.key')=?",
                    params![owner, ns, key],
                )?;
                return Ok(json!({"ok":true,"removed":removed}));
            }
            let mut item = match action {
                "write" => {
                    let mut item = new_record(b, owner, ns, &key, current.as_ref())?;
                    if let Some(old) = &current
                        && !overwrite
                        && expected.is_none()
                    {
                        let fields = [
                            "value",
                            "kind",
                            "confidence",
                            "source",
                            "expires_at",
                            "pinned",
                        ];
                        if fields.iter().all(|k| item[*k] == old[*k]) {
                            return Ok(
                                json!({"ok":true,"conflict":false,"unchanged":true,"record":old}),
                            );
                        }
                        item["updated_at"] = json!(now());
                        tx.execute(
                            "INSERT INTO objects(kind,key,body) VALUES('conflict',?,?)",
                            params![id(), item.to_string()],
                        )?;
                        return Ok(conflict);
                    }
                    item
                }
                "pin" | "unpin" => {
                    let mut item = current.context("memory not found or expired")?;
                    Self::validate_memory_input(&item)?;
                    item["pinned"] = json!(action == "pin");
                    item
                }
                _ => anyhow::bail!("invalid memory mutation"),
            };
            item["updated_at"] = json!(now());
            item["version"] = json!(id());
            let expires = item["expires_at"].as_i64().context("invalid expiry")?;
            tx.execute(
                "INSERT OR REPLACE INTO memory(ns,key,body,expires) VALUES(?,?,?,?)",
                params![ns_db, key, item.to_string(), expires],
            )?;
            Ok(json!({"ok":true,"conflict":false,"record":item}))
        })
    }

    pub(crate) fn recall(
        &self,
        query: &str,
        owner: &str,
        ns: &str,
        limit: i64,
    ) -> Result<Vec<Value>> {
        let physical = storage_namespace(owner, ns)?;
        Self::search_memory(
            &self.db(),
            query,
            limit,
            "SELECT rowid,body FROM memory WHERE ns=? AND (expires=0 OR expires>unixepoch())",
            [physical],
            &[],
        )
    }

    /// Only trusted host export can span namespaces. Apply its filter before the limit.
    pub(crate) fn export_memory(
        &self,
        owner: &str,
        namespaces: &[&str],
        limit: i64,
    ) -> Result<Vec<Value>> {
        Self::search_memory(
            &self.db(),
            "",
            limit,
            "SELECT rowid,body FROM memory WHERE coalesce(json_extract(body,'$.agent_id'),'')=?
             AND (expires=0 OR expires>unixepoch())",
            [owner],
            namespaces,
        )
    }

    fn search_memory(
        db: &Connection,
        query: &str,
        limit: i64,
        sql: &str,
        args: impl Params,
        namespaces: &[&str],
    ) -> Result<Vec<Value>> {
        ensure!(query.len() <= 65536, "memory query too long");
        let query = Query::new(query);
        let limit = limit.clamp(1, 1000) as usize;
        let mut statement = db.prepare_cached(sql)?;
        let mut data = statement.query(args)?;
        // Materialize only the best k records. A newer rowid breaks ties even
        // when two writes share a wall-clock second.
        let mut top = Vec::<((u32, i64), Value)>::with_capacity(limit);
        while let Some(row) = data.next()? {
            let mut item: Value = serde_json::from_str(row.get_ref(1)?.as_str()?)?;
            if !namespaces.is_empty() && !namespaces.contains(&text(&item, "namespace")) {
                continue;
            }
            let Some(score) = query.rank(&item) else {
                continue;
            };
            let sort = (score, row.get::<_, i64>(0)?);
            let pos = top.partition_point(|(r, _)| *r > sort);
            if pos >= limit || !clean(&item) {
                continue;
            }
            upgrade(&mut item);
            if top.len() == limit {
                top.pop();
            }
            top.insert(pos, (sort, item));
        }
        Ok(top.into_iter().map(|(_, v)| v).collect())
    }

    pub(crate) fn memory_conflicts(&self, owner: &str, limit: i64) -> Result<Vec<Value>> {
        let candidates = self.query(
            "SELECT body FROM objects WHERE kind='conflict'
             AND coalesce(json_extract(body,'$.agent_id'),'')=?
             AND (json_extract(body,'$.expires_at')=0 OR json_extract(body,'$.expires_at')>unixepoch())
             ORDER BY rowid DESC LIMIT ?",
            params![owner, limit.clamp(1, 1000)],
        )?;
        Ok(candidates.into_iter().filter(clean).collect())
    }

    pub(crate) fn expire_memory(&self, owner: &str, cutoff: i64) -> Result<usize> {
        self.write(|tx| {
            tx.execute(
                "DELETE FROM objects WHERE kind='conflict'
                 AND coalesce(json_extract(body,'$.agent_id'),'')=?
                 AND ((json_extract(body,'$.expires_at')>0 AND json_extract(body,'$.expires_at')<=unixepoch())
                      OR json_extract(body,'$.updated_at')<?)",
                params![owner, cutoff],
            )?;
            Ok(tx.execute(
                "DELETE FROM memory WHERE coalesce(json_extract(body,'$.agent_id'),'')=?
                 AND ((expires>0 AND expires<=unixepoch())
                  OR (expires=0 AND coalesce(json_extract(body,'$.pinned'),0)=0
                   AND json_extract(body,'$.updated_at')<?))",
                params![owner, cutoff],
            )?)
        })
    }
}

impl Store {
    pub(crate) fn experience(
        &self,
        owner: &str,
        namespace: &str,
        key: &str,
        version: &str,
    ) -> Result<Value> {
        ensure!(
            valid_key(key) && valid_key(version),
            "missing experience reference"
        );
        let physical = storage_namespace(owner, namespace)?;
        let item=self.query("SELECT body FROM memory WHERE ns=? AND key=? AND json_extract(body,'$.version')=? AND (expires=0 OR expires>unixepoch())",params![physical,key,version])?.pop().context("stale or missing experience")?;
        Self::validate_memory_input(&item)?;
        Ok(item)
    }
}
