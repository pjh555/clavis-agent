//! A host edit and an adaptive rewrite share the same edge validator and
//! transactional remap. The host can replace only the unstarted suffix.
use super::*;
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Change {
    generation: i64,
    pending: Vec<Node>,
    result_id: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Node {
    id: String,
    task: String,
    review: Option<Value>,
    depends_on: Vec<String>,
}

pub(super) fn link(jobs: &mut [Job], steps: Vec<Value>) -> Result<()> {
    let indices: HashMap<_, _> = jobs
        .iter()
        .enumerate()
        .map(|(i, j)| (j.id.clone(), i))
        .collect();
    for step in plan(&json!({"steps":steps}))? {
        ensure!(step.depends_on.len() <= 7, "too many direct dependencies");
        let i = indices[&step.step_id];
        jobs[i].dependencies = step.depends_on.iter().map(|key| indices[key]).collect();
    }
    Ok(())
}

pub(crate) fn revise_team(rt: &App, team: &str, input: &Value) -> Result<Value> {
    let change: Change = serde_json::from_value(input.clone())?;
    let saved = rt.db.team_snapshot(team)?;
    ensure!(
        saved.status == "paused" && saved.generation == change.generation,
        "stale or active team"
    );
    ensure!(
        saved.workspace == serde_json::to_string(&rt.local.workspace_id()?)?,
        "workspace changed"
    );
    let mut graph: Graph = serde_json::from_value(saved.request)?;
    ensure!(
        !graph.goal.is_empty()
            && graph.auto_continue.is_none()
            && graph.decomposition.is_none()
            && graph
                .jobs
                .iter()
                .all(|j| j.review.is_none() && j.request["discussion_only"] == true),
        "only manual discussion graphs can replace pending nodes"
    );
    ensure!(
        !change.pending.is_empty()
            && change.pending.len() <= 24
            && saved.results.len() == graph.jobs.len(),
        "invalid replacement"
    );
    let mut mapping = Vec::new();
    let mut steps = Vec::new();
    let mut jobs = Vec::new();
    let ids: Vec<_> = graph.jobs.iter().map(|j| j.id.clone()).collect();
    for (idx, (job, result)) in graph.jobs.into_iter().zip(saved.results).enumerate() {
        if result["status"] == "pending" {
            continue;
        }
        ensure!(result["status"] == "succeeded", "unsettled node");
        let deps: Vec<_> = job.dependencies.iter().map(|i| &ids[*i]).collect();
        steps.push(json!({"name":"subagent","id":job.id,"depends_on":deps}));
        jobs.push(job);
        mapping.push(Some(idx));
    }
    ensure!(!jobs.is_empty(), "no completed evidence");
    for node in change.pending {
        ensure!(
            valid_key(&node.id) && !node.task.trim().is_empty() && node.task.len() <= 8192,
            "invalid replacement node"
        );
        let req = prepare(
            rt,
            &json!({"task":node.task,"mode":"discussion","agent_id":graph.parent.agent}),
            &graph.parent,
            &graph.goal,
        )?;
        steps.push(json!({"name":"subagent","id":node.id,"depends_on":node.depends_on}));
        jobs.push(Job {
            id: node.id.clone(),
            name: json!(node.id),
            request: req.clone(),
            dependencies: vec![],
            review: node
                .review
                .as_ref()
                .map(|v| review::Policy::read(rt, &graph.parent, &req, v))
                .transpose()?,
        });
        mapping.push(None);
    }
    link(&mut jobs, steps)?;
    graph.selected = Some(
        jobs.iter()
            .enumerate()
            .position(|(i, j)| j.id == change.result_id && mapping[i].is_none())
            .context("result must be a new node")?,
    );
    graph.jobs = jobs;
    rt.db.replace_paused(
        team,
        change.generation,
        &serde_json::to_value(graph)?,
        &mapping,
    )?;
    team_status(rt, team)
}
