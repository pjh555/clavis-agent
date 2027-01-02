//! A trusted host selects one already-scoped session. Both model calls are
//! pure proposals, and no memory is written until an exact review is accepted.
pub(super) mod inference;
use super::*;
use crate::{domain::id, runtime::App, workflow::Limits};
use std::{collections::HashMap, sync::Mutex, time::Duration};
use tokio_util::sync::CancellationToken;

#[derive(Default)]
pub(crate) struct ActiveJobs(Mutex<HashMap<String, CancellationToken>>);

struct Worker {
    rt: App,
    agent: String,
    ns: String,
    job: String,
    stop: CancellationToken,
}

fn check(rt: &App, agent: &str, ns: &str) -> Result<()> {
    let config = Config::read(&rt.config)?;
    ensure!(
        config.enabled && config.consolidation,
        "memory consolidation disabled"
    );
    let scope = rt.request_scope(&json!({"agent_id":agent,"memory_namespace":ns}))?;
    let w = Work {
        scope,
        use_model: true,
        ..Default::default()
    };
    let read =
        Action::parse(&json!({"name":"recall_memory","args":{"query":"review","namespace":ns}}))?;
    ensure!(
        rt.can_run_now(&w, &read)?,
        "memory job requires immediate scoped reads"
    );
    let write = Action::parse(
        &json!({"name":"remember","args":{"key":"review","value":"fact","namespace":ns}}),
    )?;
    rt.checked(&w, &write)
}

pub(crate) async fn consolidate(rt: &App, action: &str, b: &Value) -> Result<Value> {
    let fields = b.as_object().context("expected memory job request")?;
    ensure!(
        fields.keys().all(|f| match f.as_str() {
            "agent_id" | "namespace" => true,
            "session_id" => action == "start",
            "job_id" => !matches!(action, "start" | "list"),
            "review_id" => action == "accept",
            _ => false,
        }),
        "invalid job field"
    );
    let agent = name(b, "agent_id", "")?;
    let ns = name(b, "namespace", "")?;
    ensure!(valid_key(ns), "explicit namespace required");
    let _guard = rt.tools.policy_guard();
    check(rt, agent, ns)?;
    if action != "start" {
        let job = name(b, "job_id", "")?;
        let ticket = name(b, "review_id", "")?;
        ensure!(action == "list" || valid_key(job), "job_id required");
        ensure!(
            action != "accept" || valid_key(ticket),
            "review_id required"
        );
        let result = rt.db.memory_job_control(agent, ns, action, job, ticket)?;
        if action == "cancel"
            && let Some(stop) = rt.memory_jobs.0.lock().unwrap().get(job)
        {
            stop.cancel();
        }
        return Ok(result);
    }

    let sid = name(b, "session_id", "")?;
    ensure!(valid_key(sid), "session_id required");
    let limits = Limits::from_config(&rt.config)?;
    ensure!(
        limits.max_rounds >= 2,
        "consolidation requires two inference rounds"
    );
    let mut live = rt.memory_jobs.0.lock().unwrap();
    ensure!(
        !rt.shutdown.is_cancelled() && live.len() < 4,
        "memory workers unavailable"
    );
    let job = id();
    let sources = rt.db.begin_memory_job(agent, ns, sid, &job)?;
    let stop = CancellationToken::new();
    live.insert(job.clone(), stop.clone());
    let worker = Worker {
        rt: rt.clone(),
        agent: agent.into(),
        ns: ns.into(),
        job: job.clone(),
        stop,
    };
    drop(live);
    tokio::spawn(worker.run(sources, Duration::from_secs(limits.timeout_secs.min(120))));
    Ok(json!({"ok":true,"job_id":job,"status":"extracting"}))
}

impl Worker {
    fn finish(&self, status: &str) {
        let _ = self.rt.db.exec(
            "UPDATE memory_jobs SET status=? WHERE id=? AND status IN ('extracting','merging')",
            [status, &self.job],
        );
    }
    async fn run(self, sources: Vec<Value>, timeout: Duration) {
        tokio::select! {
            biased;
            _=self.stop.cancelled()=>(),
            _=self.rt.shutdown.cancelled()=>self.finish("interrupted"),
            _=tokio::time::sleep(timeout)=>self.finish("expired"),
            result=self.propose(sources)=>if result.is_err(){self.finish("failed")},
        }
    }
    async fn propose(&self, sources: Vec<Value>) -> Result<()> {
        let db = &self.rt.db;
        check(&self.rt, &self.agent, &self.ns)?;
        let facts = inference::extract(&self.rt, &sources).await?;
        check(&self.rt, &self.agent, &self.ns)?;
        let mut candidates = Vec::new();
        let mut seen = std::collections::HashSet::new();
        for fact in facts {
            let normalized = search::normalized(&fact.quote);
            if !normalized.is_empty()
                && seen.insert(normalized.clone())
                && !db.memory_duplicate(&self.agent, &self.ns, &normalized)?
            {
                candidates.push(fact);
            }
        }
        if candidates.is_empty() {
            return db.memory_review(&self.job, &[]);
        }
        let mut prior = std::collections::BTreeMap::new();
        let mut budget = 8192;
        // Exact keys get first claim on the merge budget. When semantic
        // search is enabled, include differently named, scoped prior facts
        // in the same model call rather than using a second merge pipeline.
        let semantic = Config::read(&self.rt.config)?.semantic_search;
        let mut ranked = Vec::new();
        for fact in &candidates {
            ranked.extend(db.recall(&fact.key, &self.agent, &self.ns, 4)?);
        }
        if semantic {
            ranked.extend(db.recall("", &self.agent, &self.ns, 24)?);
        }
        for old in ranked {
            let key = text(&old, "key").to_owned();
            let len = old.to_string().len();
            if prior.contains_key(&key) || len > budget {
                continue;
            }
            budget -= len;
            prior.insert(key, old);
        }
        ensure!(db.exec("UPDATE memory_jobs SET status='merging',rounds=2 WHERE id=? AND status='extracting'",
            [&self.job])?==1,"job no longer active");
        check(&self.rt, &self.agent, &self.ns)?;
        let changes = inference::merge(&self.rt, candidates, prior, &sources).await?;
        check(&self.rt, &self.agent, &self.ns)?;
        db.memory_review(&self.job, &changes)
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        self.finish("interrupted");
        self.rt.memory_jobs.0.lock().unwrap().remove(&self.job);
    }
}
