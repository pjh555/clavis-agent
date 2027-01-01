use super::{
    durable::{URI, approval, until},
    *,
};
const AUTO: &str = "/v1/harness/teams/auto";
const PLAN: &str = "/v1/harness/teams/plan";

pub(super) async fn respond(b: &Value) -> Option<Json<Value>> {
    if b["tools"][0]["function"]["name"] != "submit_team_plan" {
        return None;
    }
    assert_eq!(b["tools"].as_array()?.len(), 1);
    let input: Value = serde_json::from_str(b["messages"][1]["content"].as_str()?).unwrap();
    let goal = input["goal"].as_str()?;
    let mut proposal = json!({"result_id":"final","subagents":[
        {"id":"final","role":"discuss","task":"merge","depends_on":["a","b"]},
        {"id":"a","role":"discuss","task":"root-a","depends_on":[]},
        {"id":"b","role":"discuss","task":"root-b","depends_on":[]}
    ]});
    let mut function = "submit_team_plan";
    let nodes = &mut proposal["subagents"];
    match goal {
        "cycle" => nodes[2]["depends_on"] = json!(["final"]),
        "repair" if input["validation_error"].is_null() => {
            nodes[2]["depends_on"] = json!(["final"])
        }
        "orphan" => nodes[0]["depends_on"] = json!(["a"]),
        "escalate" => nodes[2]["allowed_tools"] = json!(["write_file"]),
        "spoof" => nodes[0]["agent_id"] = json!("other"),
        "invalid" => nodes[0]["role"] = json!("other"),
        "write" => function = "write_file",
        "timeout" => sleep(Duration::from_secs(3)).await,
        "pause" => *nodes = json!([{"id":"final","role":"discuss","task":"once","depends_on":[]}]),
        "edit" => {
            *nodes = json!([
                {"id":"editor","role":"writer","task":"edit a","depends_on":[]},
                {"id":"final","role":"discuss","task":"merge","depends_on":["editor"]}
            ])
        }
        "follow" => {
            let prior = &input["prior_results"];
            assert_eq!(prior[0]["reply"], "summary");
            assert!(!prior.to_string().contains("session_id"));
            *nodes = json!([{"id":"final","role":"discuss","task":"merge","depends_on":[]}]);
        }
        _ => {}
    }
    Some(Json(
        json!({"choices":[{"message":{"role":"assistant","content":null,
        "tool_calls":[{"type":"function","id":"graph","function":{"name":function,"arguments":proposal.to_string()}}]},
        "finish_reason":"tool_calls"}]}),
    ))
}

fn path(ack: &Value) -> String {
    assert_eq!(ack["status"], "accepted", "{ack}");
    format!("{URI}/{}", ack["team_id"].as_str().unwrap())
}

pub(super) fn editing() -> Value {
    let tools = json!(["read_file", "preview_patch_set", "apply_patch_set"]);
    json!({"goal":"edit","allowed_tools":tools,"allowed_write_paths":["a"],
    "roles":[{"id":"discuss","mode":"discussion"},
        {"id":"writer","mode":"edit","allowed_tools":tools,"allowed_write_paths":["a"],
        "required_checks":[{"tool":"read_file","arguments":{"path":"a"},"expect":{"/text":"after"}}]}]})
}

#[tokio::test]
async fn repair_then_real_parallel_fan_in_and_explicit_follow_up() {
    let (mut f, calls) = fixture().await;
    let ack = f
        .send(
            AUTO,
            json!({"goal":"repair","max_parallel":2,"timeout_ms":4000}),
        )
        .await;
    let uri = path(&ack);
    assert_eq!(ack["decomposition"]["attempts"], 2);
    let done = until(&f, &uri, |s| s["status"] == "succeeded").await;
    assert_eq!(done["decomposition"], ack["decomposition"]);
    assert_eq!(done["reply"], "summary");
    assert_eq!(
        done["usage"],
        json!({"model_rounds":5,"planning_rounds":2,"tool_attempts":0})
    );
    assert_eq!(calls.lock().unwrap().len(), 5);
    f.restart().await;
    assert_eq!(f.get(&uri).await["decomposition"], done["decomposition"]);
    let mut follow = editing();
    follow["source_team_id"] = ack["team_id"].clone();
    assert_eq!(f.send(AUTO, follow).await["ok"], false);
    assert_eq!(calls.lock().unwrap().len(), 5);
    let ack2 = f
        .send(
            AUTO,
            json!({"goal":"follow","source_team_id":ack["team_id"]}),
        )
        .await;
    let done = until(&f, &path(&ack2), |s| s["status"] == "succeeded").await;
    assert_eq!(done["decomposition"]["source_team_id"], ack["team_id"]);
    assert_eq!(calls.lock().unwrap().len(), 7);
}

#[tokio::test]
async fn preview_does_not_run_and_child_edits_require_host_approval() {
    let (f, calls) = fixture().await;
    let target = f.dir.path().join("state/files/a");
    fs::write(&target, "before").unwrap();
    let preview = f.send(PLAN, editing()).await;
    assert_eq!(preview["status"], "planned", "{preview}");
    assert_eq!(
        preview["team"]["subagents"][0]["allowed_write_paths"],
        json!(["a"])
    );
    assert_eq!(f.get(URI).await["teams"], json!([]));
    assert_eq!(calls.lock().unwrap().len(), 1);
    let route = path(&f.send(AUTO, editing()).await);
    let ticket = approval(&f).await;
    assert_eq!(fs::read_to_string(&target).unwrap(), "before");
    let uri = format!(
        "/v1/aif/approvals/{}/approve",
        ticket["approval_id"].as_str().unwrap()
    );
    let result = f.send(&uri, json!({"task_id":ticket["task_id"]})).await;
    assert_eq!(result["ok"], true, "{result}");
    let done = until(&f, &route, |s| s["status"] == "succeeded").await;
    assert_eq!(done["reply"], "summary");
    assert_eq!(fs::read_to_string(target).unwrap(), "after");
}

#[tokio::test]
async fn invalid_proposals_exhaust_budget_without_admitting_any_child() {
    let (f, calls) = fixture().await;
    for goal in [
        "cycle",
        "orphan",
        "escalate",
        "spoof",
        "invalid",
        "write",
        "oversized",
        "skip_editor",
    ] {
        let mut body = match goal {
            "oversized" => json!({"max_agents":2}),
            "skip_editor" => editing(),
            _ => json!({}),
        };
        body["goal"] = json!(goal);
        let r = f.send(AUTO, body).await;
        assert_eq!(r["ok"], false, "{r}");
    }
    let list = calls.lock().unwrap().clone();
    assert_eq!(list.len(), 24);
    assert!(
        list.iter()
            .all(|b| b["tools"][0]["function"]["name"] == "submit_team_plan")
    );
    assert!(!list.last().unwrap().to_string().contains("after"));
    assert_eq!(f.get(URI).await["teams"], json!([]));
}

#[tokio::test]
async fn invalid_host_permissions_rejected_before_model_and_timeout_cannot_submit() {
    let (f, calls) = fixture().await;
    for body in [
        json!({"goal":"x","max_agents":9}),
        json!({"goal":"x","roles":[{"id":"r","mode":"read_only","allowed_tools":["read_file"]}]}),
        json!({"goal":"x","roles":[{"id":"r","mode":"discussion","allowed_tools":["read_file"]}]}),
        json!({"goal":"x","allowed_tools":["recall_memory"],"roles":[{"id":"r","mode":"read_only","allowed_tools":["recall_memory"]}]}),
        json!({"goal":"x","roles":[{"id":"a","mode":"discussion"},{"id":"a","mode":"discussion"}]}),
        json!({"goal":"x","max_parallel":5}),
        json!({"goal":"x","allowed_commands":["shell"]}),
        json!({"goal":"x","source_team_id":"unknown"}),
    ] {
        assert_eq!(f.send(AUTO, body).await["ok"], false);
    }
    assert!(calls.lock().unwrap().is_empty());
    let r = f
        .send(AUTO, json!({"goal":"timeout","planning_timeout_ms":80}))
        .await;
    assert_eq!(r["error"], "team planning timed out", "{r}");
    assert_eq!(f.get(URI).await["teams"], json!([]));
}

#[tokio::test]
async fn interrupted_auto_team_resumes_without_replanning() {
    let (mut f, calls) = fixture().await;
    let ack = f.send(AUTO, json!({"goal":"pause"})).await;
    let uri = path(&ack);
    until(&f, &uri, |s| {
        s["results"][0]["status"] == "running" && calls.lock().unwrap().len() == 2
    })
    .await;
    f.restart().await;
    let ack2 = f.send(&format!("{uri}/resume"), json!({})).await;
    assert_eq!(ack2["generation"], 2, "{ack2}");
    let done = until(&f, &uri, |s| s["status"] == "succeeded").await;
    assert_eq!(done["decomposition"], ack["decomposition"]);
    assert_eq!(done["reply"], "retried");
    assert_eq!(calls.lock().unwrap().len(), 3);
}
