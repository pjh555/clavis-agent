//! File-backed, independently approved editors through the real scheduler.
use super::{
    durable::{URI, approval, submit, until},
    *,
};

const TICKETS: &str = "/v1/aif/approvals";

fn plan(id: &str, steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{
        "type":"function","id":id,"function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}
    }]})
}

// Only the in-scope case obtains a real base from a previous preview. A
// malicious proposal includes a second path outside the child's assignment.
pub(super) async fn respond(b: &Value) -> Option<Json<Value>> {
    let messages = b["messages"].as_array()?;
    let task = messages.get(1)?["content"].as_str()?.lines().next()?;
    let path = task.strip_prefix("edit ")?;
    let path = path.split(' ').next()?;
    let last = messages.last()?;
    let mut edits = json!([{"path":path,"old_text":"before","new_text":"after"}]);
    let message = match last["tool_call_id"].as_str() {
        None => {
            if task.contains("outside") {
                edits
                    .as_array_mut()?
                    .push(json!({"path":"b","old_text":"before","new_text":"unauthorized"}));
            }
            if task.ends_with("fake") {
                plan(
                    "fake",
                    json!([{"id":"inspect","tool":"read_file","arguments":{"path":path}}]),
                )
            } else if task.ends_with("outside-commit") {
                plan(
                    "bad",
                    json!([{"id":"change","tool":"apply_patch_set","arguments":{"edits":edits,"base":"0".repeat(64)}}]),
                )
            } else {
                plan(
                    "preview",
                    json!([{"id":"prepare","tool":"preview_patch_set","arguments":{"edits":edits}}]),
                )
            }
        }
        Some("preview") => {
            let result: Value = serde_json::from_str(last["content"].as_str()?).unwrap();
            if result["accepted"] == false {
                json!({"role":"assistant","content":"blocked"})
            } else {
                let base = &result["results"][0]["output"]["base"];
                plan(
                    "patch",
                    json!([
                        {"id":"change","tool":"apply_patch_set","arguments":{"edits":edits,"base":base}},
                        {"id":"inspect","tool":"read_file","arguments":{"path":path},"depends_on":["change"]}
                    ]),
                )
            }
        }
        Some("patch") => {
            if task.ends_with("hold") {
                sleep(Duration::from_secs(20)).await;
            }
            json!({"role":"assistant","content":format!("verified {path}")})
        }
        _ => json!({"role":"assistant","content":"done"}),
    };
    Some(Json(
        json!({"choices":[{"message":message,"finish_reason":"stop"}]}),
    ))
}

fn editor(file: &str) -> Value {
    json!({"id":file,"task":format!("edit {file}"),"mode":"edit",
        "allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
        "allowed_write_paths":[file],
        "required_checks":[{"tool":"read_file","arguments":{"path":file},"expect":{"/text":"after"}}]})
}
fn graph() -> Value {
    json!({"goal":"fix files","allowed_tools":["read_file","preview_patch_set","apply_patch_set"],
        "allowed_write_paths":["a","b"],"result_id":"report",
        "subagents":[editor("a"),{"id":"report","task":"merge","depends_on":["a"]}]})
}
async fn setup() -> (Fixture, Calls) {
    let (f, log) = fixture().await;
    for name in ["a", "b"] {
        fs::write(f.dir.path().join("state/files").join(name), "before").unwrap();
    }
    (f, log)
}
fn read(f: &Fixture, path: &str) -> String {
    fs::read_to_string(f.dir.path().join("state/files").join(path)).unwrap()
}
async fn approve(f: &Fixture, ticket: &Value) -> Value {
    let id = ticket["approval_id"].as_str().unwrap();
    f.send(
        &format!("{TICKETS}/{id}/approve"),
        json!({"task_id":ticket["task_id"],"background":true}),
    )
    .await
}

#[tokio::test]
async fn independent_editors_require_two_tickets_before_fan_in() {
    let (f, log) = setup().await;
    let changed = f
        .send(
            "/v1/aif/tool-permissions",
            json!({"tool":"apply_patch_set","mode":"always_allow"}),
        )
        .await;
    assert_eq!(changed["ok"], true, "{changed}");
    let mut g = graph();
    g["subagents"][1]["depends_on"] = json!(["a", "b"]);
    g["subagents"].as_array_mut().unwrap().push(editor("b"));
    let path = submit(&f, g).await;
    let tickets = until(&f, TICKETS, |v| {
        v["approvals"].as_array().unwrap().len() == 2
    })
    .await;
    assert_eq!(read(&f, "a"), "before");
    assert_eq!(read(&f, "b"), "before");
    let list = tickets["approvals"].as_array().unwrap();
    assert_ne!(list[0]["task_id"], list[1]["task_id"]);
    assert_ne!(list[0]["arguments"]["paths"], list[1]["arguments"]["paths"]);
    let id = list[0]["approval_id"].as_str().unwrap();
    let diff = f
        .send(
            &format!("{TICKETS}/{id}/patch"),
            json!({"task_id":list[0]["task_id"]}),
        )
        .await;
    assert_eq!(diff["arguments"]["edits"][0]["new_text"], "after", "{diff}");
    assert_eq!(approve(&f, &list[0]).await["status"], "accepted");
    let midway = until(&f, &path, |v| {
        v["results"]
            .as_array()
            .unwrap()
            .iter()
            .any(|n| n["status"] == "succeeded")
    })
    .await;
    assert_eq!(midway["results"][1]["status"], "pending");
    assert_eq!(
        read(&f, list[1]["arguments"]["paths"][0].as_str().unwrap()),
        "before"
    );
    assert_ne!(approve(&f, &list[0]).await["status"], "accepted");
    assert_eq!(approve(&f, &list[1]).await["status"], "accepted");
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["usage"]["tool_attempts"], 6);
    assert_eq!(done["reply"], "summary");
    assert_eq!(read(&f, "a"), "after");
    assert_eq!(read(&f, "b"), "after");
    let last = log.lock().unwrap().last().unwrap().clone();
    let inputs = handoff(&last["messages"][1]);
    assert_eq!(inputs[0]["reply"], "verified a");
    assert_eq!(inputs[1]["reply"], "verified b");
    assert!(!last.to_string().contains(id));
}

#[tokio::test]
async fn invalid_edits_fail_the_entire_graph_before_work_starts() {
    let (f, log) = setup().await;
    let mut cases = vec![];
    for field in ["allowed_write_paths", "allowed_tools"] {
        for parent in [true, false] {
            let mut b = graph();
            let scope = if parent {
                &mut b
            } else {
                &mut b["subagents"][0]
            };
            scope.as_object_mut().unwrap().remove(field);
            cases.push(b);
        }
    }
    let mut duplicate = graph();
    let mut another = editor("a");
    another["id"] = json!("other");
    another["depends_on"] = json!(["a"]);
    duplicate["subagents"].as_array_mut().unwrap().push(another);
    cases.push(duplicate);
    for tool in [
        "write_file",
        "apply_patch",
        "run_command",
        "mcp_call_tool",
        "remember",
    ] {
        let mut b = graph();
        b["allowed_tools"].as_array_mut().unwrap().push(json!(tool));
        b["subagents"][0]["allowed_tools"]
            .as_array_mut()
            .unwrap()
            .push(json!(tool));
        cases.push(b);
    }
    for paths in [
        json!([]),
        json!(["./a"]),
        json!(["a", "a"]),
        json!(["../a"]),
        json!(["c"]),
        json!(["a//b"]),
    ] {
        let mut b = graph();
        b["subagents"][0]["allowed_write_paths"] = paths;
        cases.push(b);
    }
    for (k, v) in [
        ("options", json!({"allowed_write_paths":["b"]})),
        ("allowed_tools", json!(["read_file", "apply_patch_set"])),
        ("planning", json!(false)),
        ("mode", json!("read_only")),
        ("required_changes", json!(["b"])),
    ] {
        let mut b = graph();
        b["subagents"][0][k] = v;
        cases.push(b);
    }
    for b in cases {
        assert_ne!(f.send(URI, b.clone()).await["ok"], true, "{b}");
    }
    assert_eq!(f.get(URI).await["teams"], json!([]));
    assert!(log.lock().unwrap().is_empty());
}

#[tokio::test]
async fn rejected_out_of_scope_paths_never_dispatch_or_reach_approval() {
    let (f, _) = setup().await;
    for task in ["edit a outside-preview", "edit a outside-commit"] {
        let mut g = graph();
        g["subagents"][0]["task"] = json!(task);
        let path = submit(&f, g).await;
        let end = until(&f, &path, |v| v["status"] != "running").await;
        assert_eq!(end["status"], "incomplete", "{end}");
        assert_eq!(end["results"][1]["status"], "skipped");
        let task = end["results"][0]["task_id"].as_str().unwrap();
        assert_eq!(
            f.get(&format!("/v1/harness/tasks/{task}")).await["operations"],
            json!([])
        );
        assert_eq!(f.get(TICKETS).await["approvals"], json!([]));
    }
    assert_eq!(read(&f, "a"), "before");
    assert_eq!(read(&f, "b"), "before");
}

#[tokio::test]
async fn successful_reads_cannot_satisfy_a_required_edit() {
    let (f, _) = setup().await;
    let mut g = graph();
    g["subagents"][0]["task"] = json!("edit a fake");
    g["subagents"][0]["required_checks"][0]["expect"]["/text"] = json!("before");
    let path = submit(&f, g).await;
    let end = until(&f, &path, |v| v["status"] != "running").await;
    assert_eq!(end["results"][0]["status"], "needs_input", "{end}");
    assert_eq!(end["results"][1]["status"], "skipped");
    assert_eq!(read(&f, "a"), "before");
}

#[tokio::test]
async fn changing_parent_policy_between_preview_and_approval_blocks_write() {
    let (f, _) = setup().await;
    let agent = f
        .send(
            "/v1/agent-os/agents",
            json!({"name":"parent","allowed_write_paths":["a"]}),
        )
        .await;
    let key = agent["agent"]["id"].as_str().unwrap();
    let mut g = graph();
    g["agent_id"] = json!(key);
    let path = submit(&f, g).await;
    let ticket = approval(&f).await;
    let patch = f
        .client
        .patch(f.url(&format!("/v1/agent-os/agents/{key}")))
        .bearer_auth(&f.key)
        .json(&json!({"allowed_write_paths":["b"]}))
        .send()
        .await
        .unwrap();
    assert!(patch.status().is_success());
    approve(&f, &ticket).await;
    let end = until(&f, &path, |v| v["status"] != "running").await;
    assert_eq!(end["status"], "incomplete", "{end}");
    assert_eq!(read(&f, "a"), "before");
}

#[tokio::test]
async fn cancelling_a_waiting_writer_retires_the_ticket() {
    let (f, _) = setup().await;
    let path = submit(&f, graph()).await;
    let ticket = approval(&f).await;
    assert_eq!(
        f.send(&format!("{path}/cancel"), json!({})).await["cancelled"],
        true
    );
    assert_ne!(approve(&f, &ticket).await["status"], "accepted");
    assert_eq!(f.get(TICKETS).await["approvals"], json!([]));
    assert_eq!(read(&f, "a"), "before");
}

#[tokio::test]
async fn unspent_approval_requires_new_preview_and_fresh_ticket_after_restart() {
    let (mut f, _) = setup().await;
    let path = submit(&f, graph()).await;
    let ticket = approval(&f).await;
    f.restart().await;
    assert_eq!(f.get(&path).await["status"], "interrupted");
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    let next = approval(&f).await;
    assert_ne!(next["task_id"], ticket["task_id"]);
    assert_ne!(approve(&f, &ticket).await["status"], "accepted");
    assert_eq!(read(&f, "a"), "before");
    assert_eq!(approve(&f, &next).await["status"], "accepted");
    until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(read(&f, "a"), "after");
}

#[tokio::test]
async fn interrupted_writer_with_a_dispatched_patch_cannot_be_replayed() {
    let (mut f, log) = setup().await;
    let mut g = graph();
    g["subagents"][0]["task"] = json!("edit a hold");
    let path = submit(&f, g).await;
    let ticket = approval(&f).await;
    assert_eq!(approve(&f, &ticket).await["status"], "accepted");
    until(&f, &path, |_| log.lock().unwrap().len() == 3).await;
    assert_eq!(read(&f, "a"), "after");
    f.restart().await;
    let final_state = f.get(&path).await;
    assert_eq!(
        final_state["status"], "needs_reconciliation",
        "{final_state}"
    );
    assert_eq!(
        final_state["results"][0]["error_code"],
        "team_write_needs_review"
    );
    assert_eq!(final_state["results"][1]["status"], "cancelled");
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    f.restart().await;
    assert_eq!(f.get(&path).await["status"], "needs_reconciliation");
    assert_eq!(log.lock().unwrap().len(), 3);
}

#[tokio::test]
async fn successful_writer_does_not_restart_if_its_dependent_was_interrupted() {
    let (mut f, log) = setup().await;
    let mut g = graph();
    g["subagents"][1]["task"] = json!("once");
    let path = submit(&f, g).await;
    assert_eq!(approve(&f, &approval(&f).await).await["status"], "accepted");
    let old = until(&f, &path, |v| {
        v["results"][0]["status"] == "succeeded"
            && v["results"][1]["status"] == "running"
            && log.lock().unwrap().len() == 4
    })
    .await;
    assert_eq!(old["results"][0]["status"], "succeeded");
    f.restart().await;
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["results"][0]["task_id"], old["results"][0]["task_id"]);
    assert_eq!(done["reply"], "retried");
    assert_eq!(read(&f, "a"), "after");
    assert_eq!(log.lock().unwrap().len(), 5);
}

#[tokio::test]
async fn foreground_returns_an_independent_editor_ticket() {
    let (f, _) = setup().await;
    let r = f.send(TEAMS, graph()).await;
    assert_eq!(r["status"], "incomplete", "{r}");
    let writer = &r["results"][0];
    assert_eq!(writer["status"], "waiting_approval");
    assert_eq!(writer["plan"]["pending_changes"], 1);
    assert_eq!(r["results"][1]["status"], "skipped");
    assert_eq!(approve(&f, writer).await["status"], "accepted");
    let task = writer["task_id"].as_str().unwrap();
    until(&f, &format!("/v1/harness/tasks/{task}"), |v| {
        v["task"]["status"] == "succeeded"
    })
    .await;
    assert_eq!(read(&f, "a"), "after");
}

#[tokio::test]
async fn pause_drains_an_approved_writer_without_replaying_it_after_resume() {
    let (mut f, log) = setup().await;
    let path = submit(&f, graph()).await;
    let ticket = approval(&f).await;
    let pause = format!("{path}/pause");
    assert_eq!(f.send(&pause, json!({})).await["pause_requested"], true);
    assert_eq!(f.send(&pause, json!({})).await["pause_requested"], false);
    let waiting = f.get(&path).await;
    assert_eq!(waiting["status"], "pausing");
    assert_eq!(waiting["results"][0]["status"], "waiting_approval");
    assert!(
        !waiting
            .to_string()
            .contains(ticket["approval_id"].as_str().unwrap())
    );
    assert_eq!(read(&f, "a"), "before");
    assert_eq!(approve(&f, &ticket).await["status"], "accepted");
    let paused = until(&f, &path, |v| v["status"] == "paused").await;
    assert_eq!(paused["results"][0]["task_id"], ticket["task_id"]);
    assert_eq!(paused["results"][1]["status"], "pending");
    assert_eq!(paused["usage"]["tool_attempts"], 3);
    assert_eq!(read(&f, "a"), "after");
    assert_eq!(log.lock().unwrap().len(), 3);
    let task = ticket["task_id"].as_str().unwrap();
    let response = f
        .client
        .delete(f.url(&format!("/v1/aif/tasks/{task}")))
        .bearer_auth(&f.key)
        .send()
        .await
        .unwrap();
    assert!(!response.status().is_success());
    f.restart().await;
    assert_ne!(approve(&f, &ticket).await["status"], "accepted");
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["generation"],
        2
    );
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["results"][0], paused["results"][0]);
    assert_eq!(done["usage"]["tool_attempts"], 3);
    assert_eq!(done["reply"], "summary");
    assert_eq!(log.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn pause_does_not_allow_retry_after_a_patch_is_dispatched_then_interrupted() {
    let (mut f, log) = setup().await;
    let mut g = graph();
    g["subagents"][0]["task"] = json!("edit a hold");
    let path = submit(&f, g).await;
    let ticket = approval(&f).await;
    assert_eq!(
        f.send(&format!("{path}/pause"), json!({})).await["status"],
        "pausing"
    );
    assert_eq!(approve(&f, &ticket).await["status"], "accepted");
    until(&f, &path, |_| log.lock().unwrap().len() == 3).await;
    assert_eq!(read(&f, "a"), "after");
    f.restart().await;
    let blocked = f.get(&path).await;
    assert_eq!(blocked["status"], "needs_reconciliation", "{blocked}");
    assert_eq!(
        blocked["results"][0]["error_code"],
        "team_write_needs_review"
    );
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    assert_eq!(log.lock().unwrap().len(), 3);
}
