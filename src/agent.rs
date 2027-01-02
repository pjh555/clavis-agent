//! Shared DAG validation and scheduling for foreground and durable teams. The only edges between sessions carry bounded
//! text, never a tool call, a system message, a transcript or an approval.
use crate::{
    domain::{Scope, id, text, valid_key},
    runtime::App,
};
use anyhow::{Context, Result, ensure};
use futures_util::{StreamExt, stream::FuturesUnordered};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    time::Duration,
};
use tokio::time::{Instant, timeout_at};

#[derive(serde::Serialize, serde::Deserialize)]
struct Job {
    id: String,
    name: Value,
    request: Value,
    dependencies: Vec<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    review: Option<review::Policy>,
}

// A writer is opt-in at both levels. A read-only child may use the parent's
// explicitly allowed read tools, including trusted registered callbacks. An
// editor receives a smaller catalog of built-in local file operations.
fn check_delegation(
    rt: &App,
    parent: &Scope,
    child: &Scope,
    names: &[String],
    paths: Option<&[String]>,
) -> Result<()> {
    ensure!(
        (1..=32).contains(&names.len()) && parent.allowed.is_some(),
        "parent and child require explicit tool limits"
    );
    if let Some(paths) = paths {
        ensure!(
            (1..=8).contains(&paths.len())
                && [parent, child].iter().all(|s| s
                    .allowed_write_paths
                    .as_ref()
                    .is_some_and(|allowed| paths.iter().all(|path| allowed.contains(path)))),
            "edit paths outside parent or child scope"
        );
        ensure!(
            ["preview_patch_set", "apply_patch_set"]
                .iter()
                .all(|tool| names.iter().any(|n| n == tool)),
            "edit requires preview_patch_set and apply_patch_set"
        );
    }
    let visible = rt.catalog(child)?;
    for name in names {
        ensure!(name != "recall_memory", "memory is not delegated");
        if paths.is_some() {
            ensure!(
                matches!(
                    name.as_str(),
                    "list_files"
                        | "read_file"
                        | "search_files"
                        | "search_text"
                        | "preview_patch_set"
                        | "apply_patch_set"
                ),
                "edit only permits file inspection and patch sets"
            );
        }
        let risk = if paths.is_some() && name == "apply_patch_set" {
            "write"
        } else {
            "read"
        };
        ensure!(
            parent.permits(name)
                && visible
                    .iter()
                    .any(|entry| entry["name"] == *name && entry["risk"] == risk),
            "outside scope or unsafe subagent tool"
        );
    }
    Ok(())
}

fn prepare(rt: &App, agent: &Value, parent: &Scope, goal: &str) -> Result<Value> {
    ensure!(
        agent.is_object() && agent.get("durable").is_none_or(|v| v == false),
        "invalid subagent"
    );
    ensure!(
        agent.get("required_commands").is_none() && agent.get("allowed_commands").is_none(),
        "subagents cannot run commands"
    );
    for field in ["agent_id", "task", "instructions", "mode"] {
        ensure!(
            agent.get(field).is_none_or(Value::is_string),
            "invalid subagent {field}"
        );
    }
    let mode = text(agent, "mode");
    ensure!(
        matches!(mode, "" | "discussion" | "read_only" | "edit"),
        "unknown subagent mode"
    );
    ensure!(
        agent.get("planning").is_none_or(Value::is_boolean),
        "invalid planning flag"
    );
    let editing = mode == "edit";
    ensure!(
        editing
            || (agent.get("allowed_write_paths").is_none()
                && agent.get("required_changes").is_none()),
        "only edit subagents can declare writes"
    );
    let task = agent["task"]
        .as_str()
        .unwrap_or_else(|| text(agent, "instructions"));
    let prompt = format!("{task}\n{goal}");
    ensure!(prompt.len() <= 65_536, "oversized subagent task");
    let child = rt.request_scope(agent)?;
    let mut request = json!({"agent_id":child.agent,"session_id":id(),"message":prompt,
        "force_model":true,"discussion_only":!editing && mode!="read_only"});
    if mode == "read_only" || editing {
        let names: Vec<String> = serde_json::from_value(agent["allowed_tools"].clone())
            .context("delegation requires explicit tools")?;
        let paths = if editing {
            ensure!(agent["planning"] != false, "edit requires planning");
            let files: Vec<String> = serde_json::from_value(agent["allowed_write_paths"].clone())
                .context("edit requires explicitly assigned paths")?;
            ensure!(
                agent
                    .get("required_changes")
                    .is_none_or(|v| *v == agent["allowed_write_paths"]),
                "all assigned paths are required changes"
            );
            request["allowed_write_paths"] = json!(files);
            request["required_changes"] = json!(files);
            Some(files)
        } else {
            None
        };
        check_delegation(rt, parent, &child, &names, paths.as_deref())?;
        request["allowed_tools"] = json!(names);
        request["planning"] = json!(editing || agent["planning"] == true);
    }
    if let Some(checks) = agent.get("required_checks") {
        ensure!(
            request["planning"] == true,
            "subagent checks require planning"
        );
        request["required_checks"] = checks.clone();
    }
    // Validate every host condition before any sibling can start.
    if editing || request.get("required_checks").is_some() {
        rt.prepare(&request, Default::default())?;
    }
    experience::bind(rt, agent, parent, &mut request)?;
    request.as_object_mut().unwrap().remove("context");
    Ok(request)
}

pub(crate) const MAX_NODES: usize = 256;

fn jobs(rt: &App, request: &Value, parent: &Scope) -> Result<Vec<Job>> {
    let goal = text(request, "goal");
    let list = request["subagents"]
        .as_array()
        .context("subagents required")?;
    ensure!(
        !goal.is_empty() && (1..=MAX_NODES).contains(&list.len()),
        "invalid subagent request"
    );
    let mut jobs = Vec::with_capacity(list.len());
    let mut assigned = HashSet::new();
    let mut writers = 0;
    let mut steps = Vec::new();
    for (index, agent) in list.iter().enumerate() {
        // A unique, short display name can double as a dependency key.
        // Existing callers may still use repeated or missing display names.
        let name = text(agent, "name");
        let key = match agent.get("id") {
            Some(v) => v.as_str().context("subagent id must be text")?.to_owned(),
            None if valid_key(name)
                && !name.chars().any(char::is_whitespace)
                && list.iter().filter(|s| text(s, "name") == name).count() == 1 =>
            {
                name.to_owned()
            }
            None => format!("agent-{}", index + 1),
        };
        steps.push(json!({"name":"subagent","id":key,
            "depends_on":agent.get("depends_on").cloned().unwrap_or(json!([]))}));
        let child = prepare(rt, agent, parent, goal)?;
        if let Some(paths) = child["allowed_write_paths"].as_array() {
            writers += 1;
            ensure!(writers <= 8, "too many edit nodes");
            ensure!(
                request["allowed_write_paths"].is_array() && request["allowed_tools"].is_array(),
                "team must explicitly allow edit tools and paths"
            );
            for path in paths {
                ensure!(
                    assigned.insert(path.as_str().context("invalid edit path")?.to_owned()),
                    "conflicting subagent write paths"
                );
            }
        }
        jobs.push(Job {
            id: key,
            name: agent["name"].clone(),
            review: agent
                .get("review")
                .map(|v| review::Policy::read(rt, parent, &child, v))
                .transpose()?,
            request: child,
            dependencies: vec![],
        });
    }
    // Reuse the same validation as tool plans for unknown, duplicate, cyclic
    // and forward references. Results always stay in the caller's order.
    graph::link(&mut jobs, steps)?;
    Ok(jobs)
}

// Up to seven direct inputs. Bound each *serialized* item, including escaping,
// so even extensive control text cannot exhaust the 16 KiB host context.
fn handoff(id: &str, reply: &str) -> Value {
    let mut end = reply.floor_char_boundary(reply.len().min(2048));
    loop {
        let row = json!({"id":id,"reply":&reply[..end],"truncated":end<reply.len()});
        if row.to_string().len() <= 2048 {
            return row;
        }
        end = reply.floor_char_boundary(end / 2);
    }
}

async fn execute(
    rt: &App,
    parent: &str,
    index: usize,
    request: Value,
    deadline: Option<Instant>,
    owner: Option<&durable::Run>,
    review: Option<review::Policy>,
) -> (usize, Value) {
    let outcome: Result<Value> = async {
        // FIFO across graphs. Waiting consumes neither a thread slot nor a task ID.
        let paused = async {
            if let Some(run) = owner {
                run.paused().await
            } else {
                std::future::pending::<()>().await
            }
        };
        let _slot = tokio::select! {
            biased;
            _ = paused => return Ok(Value::Null),
            _ = rt.shutdown.cancelled() => anyhow::bail!("team stopping"),
            _ = async {if let Some(at)=deadline {tokio::time::sleep_until(at).await}}, if deadline.is_some() =>
                return Ok(json!({"ok":false,"status":"skipped","error_code":"team_deadline"})),
            slot = rt.team_workers.acquire() => slot?,
        };
        if let Some(policy) = review {
            return owner
                .context("review requires a background team")?
                .reviewed(index, &request, &policy)
                .await;
        }
        // Resolve current child settings when the node is ready. Parent and
        // child policies are both checked again at model and tool dispatch.
        let mut request = request;
        experience::lookup(rt, parent, &mut request)?;
        let mut work = rt.prepare(&request, Default::default())?;
        work.scope.parent_agent = parent.to_owned();
        rt.scope(&work)?;
        if let Some(owner) = owner {
            return owner.child(index, work, None).await;
        }
        let Some(at) = deadline else {
            return rt.start(work, None).await;
        };
        let cancelled = work.result("cancelled", "");
        match timeout_at(at, rt.start(work, None)).await {
            Ok(result) => result,
            Err(_) => {
                let mut v = cancelled;
                v["error_code"] = json!("team_deadline");
                Ok(v)
            }
        }
    }
    .await;
    (
        index,
        outcome.unwrap_or_else(|e| json!({"ok":false,"status":"failed","error":e.to_string()})),
    )
}

// Dropping an executing Turn cancels it. Completed turns waiting on the
// host need an explicit guard until the caller receives their tickets.
struct Suspended<'a> {
    rt: &'a App,
    ids: Vec<(usize, String)>,
}
impl Drop for Suspended<'_> {
    fn drop(&mut self) {
        for (_, id) in &self.ids {
            let _ = self.rt.cancel(id);
        }
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct Continuation {
    delay_ms: u64,
    max_resumes: u8,
}

fn local_read_only(request: &Value) -> bool {
    request["discussion_only"] == true
        || request["allowed_tools"].as_array().is_some_and(|tools| {
            tools.iter().all(|v| {
                matches!(
                    v.as_str(),
                    Some("read_file" | "list_files" | "search_files" | "search_text")
                )
            })
        })
}

impl Continuation {
    fn validate(&self, jobs: &[Job]) -> Result<()> {
        ensure!(
            (100..=3_600_000).contains(&self.delay_ms) && (1..=32).contains(&self.max_resumes),
            "invalid auto_continue limits"
        );
        // Automatic retries may repeat interrupted reads. Even an allowlisted
        // external callback could have different behavior after a restart.
        for job in jobs {
            ensure!(
                local_read_only(&job.request),
                "auto_continue permits discussion and local file inspection only"
            );
        }
        Ok(())
    }
}

#[derive(serde::Serialize, serde::Deserialize)]
struct Graph {
    #[serde(default)]
    goal: String,
    parent: Scope,
    jobs: Vec<Job>,
    width: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    yield_after_waves: Option<usize>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    auto_continue: Option<Continuation>,
    timeout: Option<Duration>,
    selected: Option<usize>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    learn_fields: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    decomposition: Option<auto::Decomposition>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    adaptive: Option<auto::Adaptive>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    phases: Option<auto::Phases>,
    #[serde(default)]
    recall_rounds: u8,
}
fn compile(rt: &App, b: &Value) -> Result<Graph> {
    ensure!(b.get("phases").is_none(), "phases require auto_team");
    ensure!(
        b.get("review").is_none(),
        "put review on an individual subagent"
    );
    ensure!(
        b.get("adapt").is_none(),
        "adapt requires the automatic team entry point"
    );
    ensure!(
        b.get("required_checks").is_none(),
        "put required_checks on a planning subagent"
    );
    ensure!(
        b.get("required_commands").is_none() && b.get("required_changes").is_none(),
        "only edit subagents can require file changes, commands are disabled"
    );
    let parent = rt.request_scope(b)?;
    let jobs = jobs(rt, b, &parent)?;
    let width = match b.get("max_parallel") {
        None => 4,
        Some(v) => v
            .as_u64()
            .filter(|n| (1..=4).contains(n))
            .context("invalid max_parallel")? as usize,
    };
    let auto_continue = b
        .get("auto_continue")
        .map(|v| serde_json::from_value::<Continuation>(v.clone()))
        .transpose()?;
    if let Some(options) = &auto_continue {
        options.validate(&jobs)?;
    }
    let yield_after_waves = b
        .get("yield_after_waves")
        .map(|v| {
            v.as_u64()
                .filter(|n| (1..=8).contains(n))
                .map(|n| n as usize)
                .context("invalid yield_after_waves")
        })
        .transpose()?
        .or_else(|| auto_continue.as_ref().map(|_| 1));
    let max_timeout = if auto_continue.is_some() {
        86_400_000
    } else {
        3_600_000
    };
    let timeout = b
        .get("timeout_ms")
        .map(|v| {
            v.as_u64()
                .filter(|n| (1..=max_timeout).contains(n))
                .map(Duration::from_millis)
                .context("invalid team timeout")
        })
        .transpose()?
        .or_else(|| {
            auto_continue
                .as_ref()
                .map(|_| Duration::from_millis(max_timeout))
        });
    let selected = b
        .get("result_id")
        .map(|target| {
            jobs.iter()
                .position(|j| *target == j.id)
                .context("unknown result_id")
        })
        .transpose()?;

    let learn_fields: Vec<String> =
        serde_json::from_value(b.get("learn_fields").cloned().unwrap_or(json!([])))?;
    if !learn_fields.is_empty() {
        let job = &jobs[selected.context("learning requires a selected result")?];
        ensure!(
            learn_fields.len() <= 8
                && learn_fields.iter().all(|k| valid_key(k))
                && job
                    .review
                    .as_ref()
                    .is_some_and(|policy| policy.independent(rt))
                && job.request["discussion_only"] == true
                && job.request["agent_id"] == parent.agent
                && rt.config["memory"]["enabled"] != false,
            "learning requires reviewed same-owner discussion"
        );
    }
    Ok(Graph {
        learn_fields,
        goal: text(b, "goal").to_owned(),
        parent,
        jobs,
        width,
        yield_after_waves,
        auto_continue,
        timeout,
        selected,
        decomposition: None,
        adaptive: None,
        phases: None,
        recall_rounds: 0,
    })
}
pub(crate) async fn subagents(rt: &App, b: &Value) -> Result<Value> {
    ensure!(
        b.get("lesson_query").is_none(),
        "lesson_query requires a durable team"
    );
    let graph = compile(rt, b)?;
    ensure!(
        graph.jobs.iter().all(|j| j.review.is_none()),
        "review requires a background team"
    );
    ensure!(
        graph.yield_after_waves.is_none(),
        "yield_after_waves requires a background team"
    );
    let results = vec![Value::Null; graph.jobs.len()];
    schedule(rt, graph, results, None).await
}
async fn schedule(
    rt: &App,
    mut graph: Graph,
    mut results: Vec<Value>,
    owner: Option<&durable::Run>,
) -> Result<Value> {
    let parent = graph.parent.agent.clone();
    let width = graph.width;
    let timeout = graph.timeout;
    ensure!(results.len() == graph.jobs.len(), "invalid team checkpoint");
    let deadline = if owner.is_some() {
        None
    } else {
        timeout.map(|t| Instant::now() + t)
    };
    let mut pending: HashSet<usize> = (0..graph.jobs.len())
        .filter(|&i| results[i].is_null())
        .collect();
    // Owning these futures here (instead of spawning them) ensures dropping
    // the caller also drops each active Turn, cancelling it in the store.
    let mut running = FuturesUnordered::new();
    let mut suspended = Suspended { rt, ids: vec![] };
    let mut waves = 0;
    loop {
        // Stop at a quiescent boundary before spending another planning
        // round. Resumption starts a fresh slice of the same persisted graph.
        let at_limit = graph.yield_after_waves.is_some_and(|n| waves >= n);
        if running.is_empty() {
            if let Some(owner) = owner
                && graph.adaptive.is_some()
            {
                match auto::revise(rt, owner, &mut graph, &mut results, at_limit).await? {
                    auto::Revision::Unchanged => {}
                    auto::Revision::Paused => return Ok(json!({"status":"paused"})),
                    auto::Revision::Replaced => {
                        pending = (0..results.len())
                            .filter(|&i| results[i].is_null())
                            .collect();
                    }
                }
            }
            if pending.is_empty()
                && graph.phases.as_ref().is_some_and(auto::Phases::remaining)
                && results.iter().all(|r| r["status"] == "succeeded")
            {
                let worker = owner.context("phases require a durable team")?;
                if at_limit || !worker.reserve_revision(&graph)? {
                    return Ok(json!({"status":"paused"}));
                }
                let start = results.len();
                auto::advance(rt, worker, &mut graph, &results).await?;
                pending.extend(start..graph.jobs.len());
                results.resize(graph.jobs.len(), Value::Null);
            }
            // A revision may have been in flight when the host paused.
            // It may also have introduced new jobs after the last failed job.
            if pending.is_empty() {
                break;
            }
            if at_limit || owner.is_some_and(durable::Run::pausing) {
                return Ok(json!({"status":"paused"}));
            }
        }
        let jobs = &graph.jobs;
        let mut changed = false;
        // Default static teams can still fill a slot as soon as it frees up.
        let waiting_for_wave = !running.is_empty()
            && (graph.adaptive.is_some()
                || graph.yield_after_waves.is_some()
                || owner.is_some_and(durable::Run::pausing));
        for (i, job) in jobs.iter().enumerate() {
            if waiting_for_wave {
                break;
            }
            if !pending.contains(&i) {
                continue;
            }
            let expired = deadline.is_some_and(|at| Instant::now() >= at);
            if expired || rt.shutdown.is_cancelled() {
                results[i] = json!({"ok":false,"status":"skipped","error_code":if expired {"team_deadline"} else {"stopping"}});
            } else {
                if running.len() >= width || job.dependencies.iter().any(|&d| results[d].is_null())
                {
                    continue;
                }
                let failed: Vec<_> = job
                    .dependencies
                    .iter()
                    .filter(|&&d| results[d]["status"] != "succeeded")
                    .map(|&d| &jobs[d].id)
                    .collect();
                if failed.is_empty() {
                    let mut req = job.request.clone();
                    if !job.dependencies.is_empty() {
                        let inputs: Vec<_> = job
                            .dependencies
                            .iter()
                            .map(|&d| handoff(&jobs[d].id, text(&results[d], "reply")))
                            .collect();
                        req["context"] = json!({"subagent_results":inputs});
                    }
                    if running.is_empty() {
                        waves += 1;
                    }
                    running.push(execute(
                        rt,
                        &parent,
                        i,
                        req,
                        deadline,
                        owner,
                        job.review.clone(),
                    ));
                } else {
                    results[i] = json!({"ok":false,"status":"skipped","error_code":"dependency_failed","blocked_by":failed});
                }
            }
            if let Some(owner) = owner
                && !results[i].is_null()
            {
                owner.settle(i, &results[i])?;
            }
            pending.remove(&i);
            changed = true;
        }
        if let Some((i, answer)) = running.next().await {
            if answer.is_null() && owner.is_some_and(durable::Run::pausing) {
                pending.insert(i);
                continue;
            }
            if matches!(text(&answer, "status"), "waiting_approval" | "paused") {
                suspended.ids.push((i, text(&answer, "task_id").to_owned()));
            }
            if let Some(owner) = owner {
                owner.settle(i, &answer)?;
            }
            results[i] = answer;
        } else {
            ensure!(changed, "cannot schedule team");
        }
    }
    if deadline.is_some_and(|at| Instant::now() >= at) || rt.shutdown.is_cancelled() {
        for (i, task) in &suspended.ids {
            let old = &results[*i];
            results[*i] = json!({"ok":false,"status":"cancelled","task_status":"cancelled",
                "task_id":task,"session_id":old["session_id"],"usage":old["usage"],
                "error_code":if rt.shutdown.is_cancelled(){"stopping"}else{"team_deadline"}});
        }
    } else {
        // Return live tickets only as individual results. A dependent job
        // cannot be resumed implicitly or consume an unconfirmed answer.
        suspended.ids.clear();
    }
    Ok(report(&graph.jobs, graph.selected, results))
}
fn report(jobs: &[Job], selected: Option<usize>, mut results: Vec<Value>) -> Value {
    let mut rounds = 0;
    let mut tools = 0;
    let mut reviews = 0;
    for (job, reply) in jobs.iter().zip(&mut results) {
        if let Some(kind) = diagnosis::classify(reply) {
            reply["diagnosis"] = json!(kind);
        }
        reply["id"] = json!(job.id);
        reply["name"] = job.name.clone();
        reply["depends_on"] = json!(
            job.dependencies
                .iter()
                .map(|d| &jobs[*d].id)
                .collect::<Vec<_>>()
        );
        rounds += reply["usage"]["model_rounds"].as_u64().unwrap_or_default();
        reviews += reply["usage"]["review_rounds"].as_u64().unwrap_or_default();
        tools += reply["usage"]["tool_attempts"].as_u64().unwrap_or_default();
    }
    let ok = results.iter().all(|v| v["status"] == "succeeded");
    let mut answer = json!({"ok":ok,"status":if ok {"succeeded"} else {"incomplete"},
        "usage":{"model_rounds":rounds,"tool_attempts":tools}});
    if reviews > 0 {
        answer["usage"]["review_rounds"] = json!(reviews);
    }
    if let Some(i) = selected {
        answer["result_id"] = json!(jobs[i].id);
        if results[i]["status"] == "succeeded" {
            answer["reply"] = results[i]["reply"].clone();
        }
    }
    answer["results"] = Value::Array(results);
    answer
}

mod diagnosis;
mod experience;
mod graph;
pub(crate) use experience::remember;
pub(crate) use graph::revise_team;
mod auto;
mod review;
pub(crate) use auto::{auto_team, plan_team};
mod durable;
pub(crate) use durable::{
    ActiveTeams, cancel_team, list_teams, pause_team, resume_team, start_scheduler, submit_team,
    team_status,
};
