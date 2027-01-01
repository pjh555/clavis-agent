//! Explicit indexing and search. Never rebuild a corpus as a side effect of chat.
use super::*;
use crate::store::Store;
use std::time::Duration;

fn query_ok(q: &str) -> bool {
    (1..=4096).contains(&q.len()) && Store::validate_memory_input(&json!({"value":q})).is_ok()
}

fn allowed(rt: &Runtime, w: &Work, ns: &str, q: &str) -> bool {
    let read = Action {
        name: "recall_memory".into(),
        args: json!({"query":q,"namespace":ns}),
        ..Default::default()
    };
    matches!(rt.can_run_now(w, &read), Ok(true))
}

pub(crate) async fn vector_memory(rt: &Runtime, action: &str, b: &Value) -> Result<Value> {
    let config = Config::read(&rt.config)?;
    ensure!(config.enabled, "memory disabled");
    let agent = name(b, "agent_id", "")?;
    let ns = name(b, "namespace", "")?;
    ensure!(valid_key(ns), "explicit namespace required");
    let fields = b.as_object().context("expected vector request")?;
    ensure!(
        fields
            .keys()
            .all(|k| matches!(k.as_str(), "agent_id" | "namespace")
                || (action == "index" && k == "batch_size")
                || (action == "vector" && matches!(k.as_str(), "limit" | "query"))),
        "unsupported vector request field"
    );
    let q = text(b, "query");
    let check = || -> Result<()> {
        let scope = rt.request_scope(
            &json!({"agent_id":agent,"memory_namespace":ns,"allowed_tools":["recall_memory"]}),
        )?;
        ensure!(
            allowed(
                rt,
                &Work {
                    scope,
                    use_model: true,
                    ..Default::default()
                },
                ns,
                q
            ),
            "vector memory requires scoped read permission"
        );
        Ok(())
    };
    check()?;
    let encoder = rt.encoder.as_ref().context("vector memory disabled")?;
    let _permit = rt
        .memory_searches
        .try_acquire()
        .context("memory search busy")?;
    let space = &encoder.space;
    let number = |key: &str, default: usize, cap: usize| -> Result<usize> {
        Ok(b.get(key)
            .map_or(Some(default as u64), Value::as_u64)
            .filter(|v| (1..=cap as u64).contains(v))
            .context("invalid vector request size")? as usize)
    };
    let (docs, more, inputs, limit, generation) = match action {
        "index" => {
            let batch = number("batch_size", 16, 32)?;
            let (docs, more, generation) = rt.db.missing_vectors(agent, ns, space, batch)?;
            if docs.is_empty() {
                return Ok(json!({"ok":true,"indexed":0,"more":false}));
            }
            let inputs = docs
                .iter()
                .map(|v| format!("{}\n{}", text(v, "key"), text(v, "value")))
                .collect::<Vec<_>>();
            (docs, more, inputs, 0, generation)
        }
        "vector" => {
            let limit = number("limit", config.max_items, config.max_items)?;
            ensure!(query_ok(q), "invalid vector query");
            if !rt.db.has_vectors(agent, ns, space)? {
                return Ok(json!({"ok":true,"items":[],"encoded":false}));
            }
            (Vec::new(), false, vec![q.to_owned()], limit, None)
        }
        _ => bail!("unknown vector action"),
    };
    let vectors = tokio::select! {
        biased;
        _=rt.shutdown.cancelled()=>bail!("vector request cancelled"),
        v=encoder.encode(&inputs)=>v?,
    };
    check()?;
    if action == "index" {
        rt.db
            .save_vectors(agent, ns, space, generation, &docs, &vectors)?;
        Ok(json!({"ok":true,"indexed":docs.len(),"more":more,"dimensions":vectors[0].len()}))
    } else {
        let hits = rt
            .db
            .nearest(agent, ns, space, &vectors[0], encoder.threshold, limit)?;
        Ok(json!({"ok":true,"items":hits,"encoded":true}))
    }
}

impl Runtime {
    /// A live turn may reuse the query vector only, never a memory value.
    /// Do not persist it, and do not send a prompt when the index is empty.
    pub(crate) async fn prepare_memory_query(
        &self,
        w: &mut Work,
        feed: &crate::protocol::Feed,
        messages: &[Value],
        tools: &[Value],
    ) -> Result<bool> {
        let Some(encoder) = self.encoder.as_ref().filter(|e| e.auto) else {
            return Ok(true);
        };
        let Some(ns) = w.scope.memory_namespace.as_deref() else {
            return Ok(true);
        };
        if !w.scope.recall_requested
            || !query_ok(&w.prompt)
            || !allowed(self, w, ns, &w.prompt)
            || w.memory_query.as_ref().is_some_and(|(q, _)| q == &w.prompt)
            || self.memory_room(messages, tools)? <= PREAMBLE.len()
            || !matches!(
                self.db.has_vectors(&w.scope.agent, ns, &encoder.space),
                Ok(true)
            )
        {
            return Ok(true);
        }
        let Ok(_permit) = self.memory_searches.try_acquire() else {
            return Ok(true);
        };
        let prompt = w.prompt.clone();
        let lookup = async {
            tokio::time::timeout(
                Duration::from_secs(3),
                encoder.encode(std::slice::from_ref(&prompt)),
            )
            .await
        };
        // Keep the input channel available during a slow remote embedding.
        let Some(result) = self.interruptible(w, feed, lookup).await? else {
            return Ok(false);
        };
        // Empty marks a failed attempt, so a provider outage can't add a
        // timeout on every subsequent tool round of the same turn.
        let vector = result
            .ok()
            .and_then(Result::ok)
            .and_then(|mut v| v.pop())
            .unwrap_or_default();
        w.memory_query = Some((prompt, vector));
        Ok(true)
    }

    pub(super) fn hybrid_recall(&self, w: &Work, ns: &str) -> Result<Vec<Value>> {
        let fallback = || self.db.recall(&w.prompt, &w.scope.agent, ns, 32);
        let Some(encoder) = self.encoder.as_ref().filter(|e| e.auto) else {
            return fallback();
        };
        let Some((q, v)) = w
            .memory_query
            .as_ref()
            .filter(|(q, v)| &w.prompt == q && !v.is_empty())
        else {
            return fallback();
        };
        let (lexical, semantic) =
            self.db
                .recall_pair(&w.scope.agent, ns, q, &encoder.space, v, encoder.threshold)?;
        if semantic.is_empty() {
            return Ok(lexical);
        }
        // Reciprocal rank fusion. An exact key match stays first.
        let mut scores = std::collections::BTreeMap::new();
        for ranking in [lexical, semantic] {
            for (rank, item) in ranking.into_iter().enumerate() {
                let key = text(&item, "key").to_owned();
                let exact = key.eq_ignore_ascii_case(q);
                let pair = scores
                    .entry(key)
                    .or_insert((if exact { 1. } else { 0. }, item));
                pair.0 += 1. / (60. + rank as f64);
            }
        }
        let mut hits: Vec<(f64, Value)> = scores.into_values().collect();
        hits.sort_by(|a, b| b.0.total_cmp(&a.0));
        Ok(hits.into_iter().map(|(_, v)| v).collect())
    }
}
