//! Host-controlled bridge between ephemeral handoffs, expiring episodes
//! and reusable knowledge. Workers never select an owner or promote outputs.
use super::*;
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reference {
    key: String,
    version: String,
}

pub(crate) fn remember(rt: &App, team: &str, b: &Value) -> Result<Value> {
    let old = rt.db.team_snapshot(team)?;
    ensure!(
        old.status == "succeeded"
            && old.workspace == serde_json::to_string(&rt.local.workspace_id()?)?,
        "team not completed in this workspace"
    );
    let graph: Graph = serde_json::from_value(old.request)?;
    let index = graph.selected.context("select a team result first")?;
    let result = &old.results[index];
    ensure!(result["status"] == "succeeded", "unverified team result");
    let owner = graph.parent.agent;
    let key = format!("team-{team}");
    let source = text(result, "task_id");
    let reply = text(result, "reply");
    ensure!(
        !reply.is_empty() && reply.len() <= 4096 && valid_key(source),
        "empty or oversized result"
    );
    let mut request = json!({"agent_id":owner,"key":key,"value":reply,"source":source,"expected_version":"absent"});
    match text(b, "action") {
        "distill" => {
            ensure!(!graph.learn_fields.is_empty(), "learning not enabled");
            let review = &result["attempts"]
                .as_array()
                .and_then(|a| a.last())
                .context("missing review")?["review"];
            ensure!(
                review["decision"] == "accept"
                    && matches!(text(review, "backend"), "contract" | "dedicated"),
                "independent acceptance required"
            );
            let value: Value = serde_json::from_str(reply)?;
            let mut lesson = json!({});
            for field in &graph.learn_fields {
                let v = &value[field];
                ensure!(
                    v.is_boolean()
                        || v.is_number()
                        || v.as_str()
                            .is_some_and(|s| !s.trim().is_empty() && s.len() <= 512),
                    "invalid lesson field"
                );
                lesson[field] = v.clone();
            }
            request["value"] = json!(lesson.to_string());
            request["namespace"] = json!("knowledge");
            request["kind"] = json!("team_lesson");
            request["pinned"] = json!(true);
        }
        "archive" => {
            request["namespace"] = json!("team_episodes");
            request["ttl_days"] = json!(30);
            request["kind"] = json!("episode");
        }
        "promote" => {
            let episode = rt
                .db
                .experience(&owner, "team_episodes", &key, text(b, "version"))?;
            ensure!(
                episode["value"] == reply && episode["source"] == source,
                "episode changed"
            );
            request["namespace"] = json!("knowledge");
            request["kind"] = json!("team_lesson");
            request["pinned"] = json!(true);
        }
        _ => anyhow::bail!("expected archive, promote or distill"),
    }
    rt.memory_request("write", &request)
}

pub(super) fn bind(rt: &App, agent: &Value, parent: &Scope, request: &mut Value) -> Result<()> {
    let Some(raw) = agent.get("experience") else {
        return Ok(());
    };
    let refs: Vec<Reference> = serde_json::from_value(raw.clone())?;
    ensure!(
        (1..=3).contains(&refs.len())
            && request["agent_id"] == parent.agent
            && request["discussion_only"] == true
            && agent.get("review").is_none(),
        "experience requires same-owner discussion without delegation to a reviewer"
    );
    request["experience"] = raw.clone();
    lookup(rt, &parent.agent, request)?;
    Ok(())
}
pub(super) fn lookup(rt: &App, owner: &str, request: &mut Value) -> Result<()> {
    let Some(raw) = request.get("experience") else {
        return Ok(());
    };
    ensure!(
        rt.config["memory"]["enabled"] != false && request["agent_id"] == owner,
        "experience disabled or owner changed"
    );
    let refs: Vec<Reference> = serde_json::from_value(raw.clone())?;
    let mut items = vec![];
    for item in refs {
        let record = rt
            .db
            .experience(owner, "knowledge", &item.key, &item.version)?;
        ensure!(
            record["kind"] == "team_lesson" && record["pinned"] == true,
            "lesson not promoted"
        );
        items.push(handoff(&item.key, text(&record, "value")));
    }
    request["context"]["experience"] = json!(items);
    ensure!(
        request["context"].to_string().len() <= 16384,
        "team context too large"
    );
    Ok(())
}

pub(super) async fn recall(rt: &App, graph: &mut Graph, query: &Value) -> Result<()> {
    ensure!(
        graph.parent.permits("recall_memory")
            && graph
                .parent
                .memory_namespace
                .as_deref()
                .is_none_or(|ns| ns == "knowledge"),
        "lesson recall outside parent scope"
    );
    let owner = &graph.parent.agent;
    let roots = graph
        .jobs
        .iter_mut()
        .filter(|j| j.dependencies.is_empty())
        .collect::<Vec<_>>();
    ensure!(
        roots.iter().all(|j| j.review.is_none()
            && j.request["discussion_only"] == true
            && j.request["agent_id"] == *owner
            && j.request.get("experience").is_none()),
        "lesson recall requires unreviewed same-owner discussion roots"
    );
    let answer = crate::memory::semantic_memory(
        rt,
        &json!({"agent_id":owner,"namespace":"knowledge","query":query}),
    )
    .await?;
    graph.recall_rounds = u8::from(answer["model_rounds"] == 1);
    let refs: Vec<_> = answer["items"]
        .as_array()
        .context("missing lessons")?
        .iter()
        .filter(|v| v["kind"] == "team_lesson" && v["pinned"] == true)
        .take(3)
        .map(|v| json!({"key":v["key"],"version":v["version"]}))
        .collect();
    if !refs.is_empty() {
        for root in roots {
            root.request["experience"] = json!(refs);
        }
    }
    Ok(())
}
