//! Versioned, exact cosine search. The store never awaits an encoder while locked.
use super::*;

fn eligible(item: &Value, agent: &str, ns: &str, key: &str) -> bool {
    valid_key(key)
        && key == text(item, "key")
        && ns == text(item, "namespace")
        && agent == text(item, "agent_id")
        && valid_key(text(item, "version"))
        && (1..=32768).contains(&text(item, "value").len())
        && clean(item)
}

fn epoch(db: &Connection, ns: &str) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT epoch FROM memory_vector_epochs WHERE ns=?",
            [ns],
            |row| row.get(0),
        )
        .optional()?)
}

impl Store {
    pub(crate) fn missing_vectors(
        &self,
        owner: &str,
        ns: &str,
        space: &str,
        limit: usize,
    ) -> Result<(Vec<Value>, bool, Option<String>)> {
        let physical = storage_namespace(owner, ns)?;
        let db = self.db();
        let generation = epoch(&db, &physical)?;
        let mut stmt=db.prepare_cached(
            "SELECT m.key,m.body FROM memory m LEFT JOIN memory_vectors v
             ON v.ns=m.ns AND v.key=m.key AND v.space=? AND v.version=coalesce(json_extract(m.body,'$.version'),'legacy')
             WHERE m.ns=? AND (m.expires=0 OR m.expires>unixepoch()) AND v.key IS NULL ORDER BY m.key")?;
        let mut rows = stmt.query(params![space, physical])?;
        let mut docs = Vec::new();
        let mut left = 96 * 1024;
        while let Some(row) = rows.next()? {
            let mut item: Value = serde_json::from_str(row.get_ref(1)?.as_str()?)?;
            upgrade(&mut item);
            if !eligible(&item, owner, ns, row.get_ref(0)?.as_str()?) {
                continue;
            }
            let len = text(&item, "key").len() + text(&item, "value").len() + 1;
            if docs.len() == limit || len > left {
                return Ok((docs, true, generation));
            }
            left -= len;
            docs.push(item);
        }
        Ok((docs, false, generation))
    }

    pub(crate) fn save_vectors(
        &self,
        owner: &str,
        ns: &str,
        space: &str,
        generation: Option<String>,
        docs: &[Value],
        vectors: &[Vec<f32>],
    ) -> Result<()> {
        let physical = storage_namespace(owner, ns)?;
        ensure!(
            docs.len() == vectors.len() && !vectors.is_empty(),
            "incorrect vector count"
        );
        self.write(|tx| {
            ensure!(generation==epoch(tx,&physical)?,"vector index cleared during encoding");
            let prior:Option<usize>=tx.query_row(
                "SELECT length(embedding) FROM memory_vectors WHERE ns=? AND space=? LIMIT 1",
                params![physical,space], |r|r.get(0)).optional()?;
            let len=prior.unwrap_or(4*vectors[0].len());
            for (item,v) in docs.iter().zip(vectors) {
                ensure!(v.len()*4==len,"embedding dimension changed, clear index first");
                let key=text(item,"key");
                let mut current=rows(tx, "SELECT body FROM memory WHERE ns=? AND key=? AND (expires=0 OR expires>unixepoch())",
                    params![physical,key])?.pop().context("memory expired or removed during indexing")?;
                upgrade(&mut current);
                ensure!(&current==item,"memory changed during indexing");
                let bytes:Vec<_>=v.iter().flat_map(|x| x.to_le_bytes()).collect();
                tx.execute("INSERT OR REPLACE INTO memory_vectors(ns,key,version,space,embedding) VALUES(?,?,?,?,?)",
                    params![physical,key,text(item,"version"),space,bytes])?;
            }
            Ok(())
        })
    }

    pub(crate) fn clear_vectors(&self, owner: &str, ns: &str) -> Result<usize> {
        let physical = storage_namespace(owner, ns)?;
        self.write(|tx| {
            tx.execute(
                "INSERT OR REPLACE INTO memory_vector_epochs(ns,epoch) VALUES(?,?)",
                params![physical, id()],
            )?;
            Ok(tx.execute("DELETE FROM memory_vectors WHERE ns=?", [physical])?)
        })
    }

    pub(crate) fn has_vectors(&self, owner: &str, ns: &str, space: &str) -> Result<bool> {
        let physical = storage_namespace(owner, ns)?;
        Ok(self.db().query_row(
            "SELECT EXISTS(SELECT 1 FROM memory_vectors v JOIN memory m USING(ns,key)
             WHERE v.ns=? AND v.space=? AND (m.expires=0 OR m.expires>unixepoch()))",
            params![physical, space],
            |r| r.get(0),
        )?)
    }

    pub(crate) fn nearest(
        &self,
        owner: &str,
        ns: &str,
        space: &str,
        query: &[f32],
        threshold: f32,
        limit: usize,
    ) -> Result<Vec<Value>> {
        Self::neighbors(&self.db(), owner, ns, space, query, threshold, limit)
    }

    pub(crate) fn recall_pair(
        &self,
        owner: &str,
        ns: &str,
        prompt: &str,
        space: &str,
        vector: &[f32],
        threshold: f32,
    ) -> Result<(Vec<Value>, Vec<Value>)> {
        // Keep a single snapshot under the same connection lock. Mutations
        // and an explicit clear cannot interleave between the two rankings.
        let db = self.db();
        let lexical = Self::search_memory(
            &db,
            prompt,
            32,
            "SELECT rowid,body FROM memory WHERE ns=? AND (expires=0 OR expires>unixepoch())",
            [storage_namespace(owner, ns)?],
            &[],
        )?;
        let semantic =
            Self::neighbors(&db, owner, ns, space, vector, threshold, 32).unwrap_or_default();
        Ok((lexical, semantic))
    }

    fn neighbors(
        db: &Connection,
        owner: &str,
        ns: &str,
        space: &str,
        query: &[f32],
        threshold: f32,
        limit: usize,
    ) -> Result<Vec<Value>> {
        let physical = storage_namespace(owner, ns)?;
        let mut stmt = db.prepare_cached(
            "SELECT v.embedding,m.body,m.key FROM memory_vectors v JOIN memory m USING(ns,key)
             WHERE v.ns=? AND v.space=? AND (m.expires=0 OR m.expires>unixepoch())
             AND v.version=coalesce(json_extract(m.body,'$.version'),'legacy') ORDER BY m.key",
        )?;
        let mut rows = stmt.query(params![physical, space])?;
        let mut best = Vec::<(f32, Value)>::with_capacity(limit);
        while let Some(row) = rows.next()? {
            let blob = row.get_ref(0)?.as_blob()?;
            ensure!(
                blob.len() == query.len() * 4,
                "embedding dimension mismatch"
            );
            let dot: f32 = blob
                .as_chunks::<4>()
                .0
                .iter()
                .zip(query)
                .map(|(x, y)| f32::from_le_bytes(*x) * y)
                .sum();
            ensure!(dot.is_finite(), "invalid stored embedding");
            let score = dot.clamp(-1., 1.);
            if score < threshold {
                continue;
            }
            let pos = best.partition_point(|(s, _)| *s >= score);
            if pos >= limit {
                continue;
            }
            let mut item: Value = serde_json::from_str(row.get_ref(1)?.as_str()?)?;
            upgrade(&mut item);
            if !eligible(&item, owner, ns, row.get_ref(2)?.as_str()?) {
                continue;
            }
            item["cosine"] = json!(score);
            if best.len() == limit {
                best.pop();
            }
            best.insert(pos, (score, item));
        }
        Ok(best.into_iter().map(|(_, item)| item).collect())
    }
}
