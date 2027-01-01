//! A real daemon and a local model test both boundaries of a reviewed
//! dependency, including the interval after the worker task has succeeded.
use super::{
    durable::{URI, approval, submit, until},
    *,
};

pub(super) async fn respond(b: &Value) -> Option<Json<Value>> {
    let tool = b["tools"][0]["function"]["name"].as_str();
    let input = b["messages"][1]["content"].as_str()?;
    let task = input.lines().next()?;
    let msg = if tool == Some("submit_team_review") {
        let args: Value = serde_json::from_str(input).unwrap();
        let criteria = args["criteria"].as_str()?;
        let corrected = args["candidate"] == "corrected";
        if criteria == "slow accept" {
            sleep(Duration::from_millis(800)).await;
        }
        if criteria == "hold" {
            sleep(Duration::from_secs(10)).await;
        }
        let name = if criteria == "wrong_tool" {
            "write_file"
        } else {
            "submit_team_review"
        };
        let mut verdict = if criteria == "reject" || (!corrected && criteria == "revise") {
            json!({"decision":"retry","reason":"give a concrete fix"})
        } else {
            json!({"decision":"accept","reason":"meets the criteria"})
        };
        if criteria == "inject" {
            verdict["allowed_tools"] = json!(["write_file"]);
        }
        json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"verdict",
            "function":{"name":name,"arguments":verdict.to_string()}}]})
    } else {
        let out = match task {
            "fix current" | "skip current" => {
                return Some(Json(
                    json!({"choices":[{"message":correction(b,task),"finish_reason":"stop"}]}),
                ));
            }
            "draft" => "untrusted draft",
            "correct" => "corrected",
            "review-read" if b["messages"].as_array()?.len() == 2 => {
                return Some(Json(
                    json!({"choices":[{"message":{"role":"assistant","content":null,
                    "tool_calls":[{"type":"function","id":"read","function":{"name":"list_files","arguments":"{}"}}]},
                    "finish_reason":"tool_calls"}]}),
                ));
            }
            "review-read" => "inspected",
            _ => return None,
        };
        json!({"role":"assistant","content":out})
    };
    Some(Json(
        json!({"choices":[{"message":msg,"finish_reason":if msg["tool_calls"].is_array(){"tool_calls"}else{"stop"}}]}),
    ))
}

fn graph(criteria: &str) -> Value {
    json!({"goal":"assess","result_id":"finish","subagents":[
        {"id":"worker","task":"draft","review":{"criteria":criteria,"alternate":{"task":"correct"}}},
        {"id":"finish","task":"merge","depends_on":["worker"]}
    ]})
}

#[tokio::test]
async fn retry_replaces_only_the_candidate_then_auto_continues_to_the_consumer() {
    let (mut f, calls) = fixture().await;
    let mut req = graph("revise");
    let agent = f
        .send(
            "/v1/agent-os/agents",
            json!({"name":"backup","instructions":"independent backup"}),
        )
        .await;
    let key = &agent["agent"]["id"];
    assert!(key.is_string(), "{agent}");
    req["subagents"][0]["review"]["alternate"]["agent_id"] = key.clone();
    req["auto_continue"] = json!({"delay_ms":100,"max_resumes":1});
    let path = submit(&f, req).await;
    let done = until(&f, &path, |s| s["status"] == "succeeded").await;
    assert_eq!(done["auto_resumes"], 1);
    assert_eq!(
        done["usage"],
        json!({"model_rounds":5,"review_rounds":2,"tool_attempts":0})
    );
    let worker = &done["results"][0];
    let attempts = &worker["attempts"];
    assert_eq!(attempts[0]["review"]["decision"], "retry");
    assert_eq!(attempts[0]["reply"], "untrusted draft");
    assert_eq!(attempts[1]["review"]["decision"], "accept");
    assert_eq!(attempts[1]["agent_id"], *key);
    assert_eq!(attempts[1]["task_id"], worker["task_id"]);
    assert_ne!(attempts[0]["task_id"], worker["task_id"]);
    assert_ne!(attempts[0]["session_id"], worker["session_id"]);
    {
        let log = calls.lock().unwrap();
        assert_eq!(log.len(), 5);
        for i in [1, 3] {
            assert_eq!(log[i]["messages"].as_array().unwrap().len(), 2);
            assert_eq!(log[i]["tools"].as_array().unwrap().len(), 1);
            assert_eq!(log[i]["tools"][0]["function"]["name"], "submit_team_review");
            assert!(!log[i].to_string().contains("independent backup"));
        }
        assert!(log[2].to_string().contains("independent backup"));
        assert!(log[2].to_string().contains("give a concrete fix"));
        assert!(log[2].to_string().contains("untrusted draft"));
        let inputs = handoff(&log[4]["messages"][1]);
        assert_eq!(
            inputs,
            json!([{"id":"worker","reply":"corrected","truncated":false}])
        );
    }
    f.restart().await;
    assert_eq!(f.get(&path).await, done);
}

#[tokio::test]
async fn worker_failure_allows_a_single_predeclared_alternate() {
    let (f, calls) = fixture().await;
    let mut req = graph("accept");
    req["subagents"][0]["task"] = json!("bad");
    let path = submit(&f, req).await;
    let done = until(&f, &path, |s| s["status"] == "succeeded").await;
    let first = &done["results"][0]["attempts"][0];
    assert_eq!(first["status"], "failed");
    assert!(first["review"].is_null());
    assert_eq!(done["results"][0]["reply"], "corrected");
    assert_eq!(done["usage"]["tool_attempts"], 0);
    assert_eq!(done["usage"]["review_rounds"], 1);
    assert_eq!(calls.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn malformed_or_exhausted_review_never_publishes_a_candidate() {
    let (f, calls) = fixture().await;
    for (criteria, n) in [("inject", 1), ("wrong_tool", 1), ("reject", 2)] {
        let path = submit(&f, graph(criteria)).await;
        let done = until(&f, &path, |s| s["status"] == "incomplete").await;
        let worker = &done["results"][0];
        assert_eq!(worker["status"], "needs_verification");
        assert!(worker["reply"].is_null());
        assert_eq!(worker["attempts"].as_array().unwrap().len(), n);
        assert_eq!(done["results"][1]["status"], "skipped");
        assert_eq!(done["usage"]["model_rounds"], 2 * n);
        assert_eq!(done["usage"]["tool_attempts"], 0);
    }
    assert_eq!(calls.lock().unwrap().len(), 8);
}

#[tokio::test]
async fn killed_reviewer_cannot_publish_or_repeat_the_inflight_review() {
    let (mut f, calls) = fixture().await;
    let path = submit(&f, graph("hold")).await;
    let row = until(&f, &path, |s| {
        s["results"][0]["status"] == "reviewing" && calls.lock().unwrap().len() == 2
    })
    .await;
    assert!(row["results"][0]["reply"].is_null());
    assert_eq!(row["results"][1]["status"], "pending");
    f.restart().await;
    assert_eq!(f.get(&path).await["status"], "interrupted");
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    let done = until(&f, &path, |s| s["status"] == "incomplete").await;
    assert_eq!(done["results"][0]["error_code"], "team_review_interrupted");
    assert_eq!(done["results"][1]["status"], "skipped");
    assert_eq!(calls.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn approval_is_independent_for_the_actor_and_cannot_be_overridden_by_review() {
    let (f, calls) = fixture().await;
    ask_for_reads(&f).await;
    for action in ["reject", "approve"] {
        let path = submit(&f, read_graph("accept")).await;
        let ticket = approval(&f).await;
        let id = ticket["approval_id"].as_str().unwrap();
        let pending = f.get(&path).await;
        assert_eq!(pending["results"][0]["status"], "waiting_approval");
        assert!(!pending.to_string().contains(id));
        assert_eq!(pending["results"][1]["status"], "pending");
        f.send(
            &format!("/v1/aif/approvals/{id}/{action}"),
            json!({"task_id":ticket["task_id"]}),
        )
        .await;
        let done = until(&f, &path, |s| s["status"] != "running").await;
        if action == "reject" {
            assert_eq!(done["results"][0]["status"], "rejected");
            assert_eq!(done["results"][1]["status"], "skipped");
            assert_eq!(calls.lock().unwrap().len(), 1);
        } else {
            assert_eq!(done["status"], "succeeded", "{done}");
            assert_eq!(done["results"][0]["reply"], "inspected");
            assert_eq!(done["usage"]["tool_attempts"], 1);
            assert_eq!(done["usage"]["review_rounds"], 1);
        }
    }
}

#[tokio::test]
async fn review_is_a_host_role_constraint_and_never_a_planner_permission() {
    let (f, calls) = fixture().await;
    let mut req = graph("accept");
    assert_eq!(f.send(TEAMS, req.clone()).await["ok"], false);
    for alt in [
        json!({"task":"x","allowed_tools":["write_file"]}),
        json!({"task":"x","agent_id":"missing"}),
        json!({"task":""}),
    ] {
        req["subagents"][0]["review"]["alternate"] = alt;
        assert_eq!(f.send(URI, req.clone()).await["ok"], false);
    }
    let mut auto = json!({"goal":"independent","roles":[{"id":"discuss","mode":"discussion","review":{"criteria":"accept"}}],
        "adapt":{"when":"on_failure","max_revisions":1}});
    let route = format!("{URI}/auto");
    assert_eq!(f.send(&route, auto.clone()).await["ok"], false);
    assert!(calls.lock().unwrap().is_empty());
    auto.as_object_mut().unwrap().remove("adapt");
    let ack = f.send(&route, auto).await;
    let path = format!("{URI}/{}", ack["team_id"].as_str().unwrap());
    let done = until(&f, &path, |s| s["status"] == "succeeded").await;
    assert_eq!(done["usage"]["review_rounds"], 3);
    assert_eq!(done["usage"]["model_rounds"], 7);
}

fn read_graph(criteria: &str) -> Value {
    let mut req = graph(criteria);
    req["allowed_tools"] = json!(["list_files"]);
    req["subagents"][0]["allowed_tools"] = json!(["list_files"]);
    req["subagents"][0]["mode"] = json!("read_only");
    req["subagents"][0]["task"] = json!("review-read");
    req
}

async fn ask_for_reads(f: &Fixture) {
    let ack = f
        .send(
            "/v1/aif/tool-permissions",
            json!({"tool":"list_files","mode":"ask_every_time"}),
        )
        .await;
    assert_eq!(ack["ok"], true);
}

async fn grant(f: &Fixture, ticket: &Value) {
    let id = ticket["approval_id"].as_str().unwrap();
    let ack = f
        .send(
            &format!("/v1/aif/approvals/{id}/approve"),
            json!({"task_id":ticket["task_id"]}),
        )
        .await;
    assert_eq!(ack["status"], "succeeded", "{ack}");
}

#[tokio::test]
async fn pause_after_admission_retains_the_candidate_without_replaying_the_read() {
    let (mut f, calls) = fixture().await;
    ask_for_reads(&f).await;
    let path = submit(&f, read_graph("accept")).await;
    let ticket = approval(&f).await;
    let pause = f.send(&format!("{path}/pause"), json!({})).await;
    assert_eq!(pause["pause_requested"], true);
    grant(&f, &ticket).await;
    let paused = until(&f, &path, |s| s["status"] == "paused").await;
    let attempts = &paused["results"][0]["attempts"];
    assert_eq!(attempts[0]["reply"], "inspected");
    assert!(attempts[0]["review"].is_null());
    assert_eq!(calls.lock().unwrap().len(), 2);
    f.restart().await;
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    let done = until(&f, &path, |s| s["status"] == "succeeded").await;
    assert_eq!(
        done["usage"],
        json!({"model_rounds":4,"review_rounds":1,"tool_attempts":1})
    );
    assert_eq!(done["results"][0]["task_id"], ticket["task_id"]);
    assert_eq!(calls.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn a_replacement_repeats_the_approval_boundary_with_a_fresh_ticket() {
    let (f, calls) = fixture().await;
    ask_for_reads(&f).await;
    let mut req = read_graph("reject");
    req["subagents"][0]["review"]["alternate"]["task"] = json!("review-read");
    let path = submit(&f, req).await;
    let first = approval(&f).await;
    grant(&f, &first).await;
    let second = approval(&f).await;
    assert_ne!(first["approval_id"], second["approval_id"]);
    assert_ne!(first["task_id"], second["task_id"]);
    let state = f.get(&path).await;
    assert_eq!(
        state["results"][0]["attempts"][0]["review"]["decision"],
        "retry"
    );
    assert_eq!(state["results"][1]["status"], "pending");
    assert_eq!(state["usage"]["tool_attempts"], 1);
    let id = second["approval_id"].as_str().unwrap();
    assert!(!state.to_string().contains(id));
    f.send(
        &format!("/v1/aif/approvals/{id}/reject"),
        json!({"task_id":second["task_id"]}),
    )
    .await;
    let done = until(&f, &path, |s| s["status"] == "incomplete").await;
    assert_eq!(done["results"][0]["status"], "rejected");
    assert_eq!(done["usage"]["review_rounds"], 1);
    assert_eq!(calls.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn cancellation_while_reviewing_retires_the_candidate_and_consumes_no_alternate() {
    let (f, calls) = fixture().await;
    let path = submit(&f, graph("hold")).await;
    until(&f, &path, |s| {
        s["results"][0]["status"] == "reviewing" && calls.lock().unwrap().len() == 2
    })
    .await;
    f.send(&format!("{path}/cancel"), json!({})).await;
    let done = until(&f, &path, |s| s["status"] == "cancelled").await;
    assert_eq!(
        done["results"][0]["attempts"][0]["review"]["decision"],
        "cancelled"
    );
    assert_eq!(done["results"][0]["status"], "cancelled");
    assert_eq!(done["results"][1]["status"], "cancelled");
    assert_eq!(calls.lock().unwrap().len(), 2);
}

fn correction(b: &Value, task: &str) -> Value {
    let last = b["messages"].as_array().unwrap().last().unwrap();
    let edits = json!([{"path":"a","old_text":"after","new_text":"corrected content"}]);
    let (key, steps) = match last["tool_call_id"].as_str() {
        None if task == "fix current" => (
            "current",
            json!([{"id":"read","tool":"read_file","arguments":{"path":"a"}}]),
        ),
        Some("current") | None => (
            "show",
            json!([{"id":"preview","tool":"preview_patch_set","arguments":{"edits":edits}}]),
        ),
        Some("show") => {
            let v: Value = serde_json::from_str(last["content"].as_str().unwrap()).unwrap();
            if let Some(base) = v["results"][0]["output"]["base"].as_str() {
                (
                    "commit",
                    json!([{"id":"patch","tool":"apply_patch_set","arguments":{"edits":edits,"base":base}},
                      {"id":"confirm","tool":"read_file","arguments":{"path":"a"},"depends_on":["patch"]}]),
                )
            } else {
                return json!({"role":"assistant","content":"failed"});
            }
        }
        _ => return json!({"role":"assistant","content":"corrected"}),
    };
    json!({"role":"assistant","content":null,"tool_calls":[{
        "type":"function","id":key,"function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}
    }]})
}

fn edit_graph(criteria: &str) -> Value {
    let mut req = graph(criteria);
    req["allowed_write_paths"] = json!(["a", "b"]);
    req["allowed_tools"] = json!(["preview_patch_set", "apply_patch_set", "read_file"]);
    req["subagents"][0]["mode"] = json!("edit");
    req["subagents"][0]["task"] = json!("edit a");
    req["subagents"][0]["allowed_tools"] = req["allowed_tools"].clone();
    req["subagents"][0]["allowed_write_paths"] = json!(["a"]);
    req["subagents"][0]["required_checks"] =
        json!([{"tool":"read_file","arguments":{"path":"a"},"expect":{"/truncated":false}}]);
    req["subagents"][0]["review"]["alternate"]["task"] = json!("fix current");
    req
}

fn file(f: &Fixture) -> std::path::PathBuf {
    f.dir.path().join("state/files/a")
}
async fn edited(criteria: &str) -> (Fixture, Calls, String, Value) {
    let (f, calls) = fixture().await;
    fs::write(file(&f), "before").unwrap();
    let path = submit(&f, edit_graph(criteria)).await;
    let first = approval(&f).await;
    assert_eq!(first["arguments"]["paths"], json!(["a"]));
    (f, calls, path, first)
}

#[tokio::test]
async fn edit_retry_uses_real_committed_edits_and_a_distinct_ticket() {
    let (mut f, calls, path, first) = edited("revise").await;
    grant(&f, &first).await;
    let second = approval(&f).await;
    assert_eq!(second["arguments"]["paths"], json!(["a"]));
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "after");
    assert_ne!(first["approval_id"], second["approval_id"]);
    assert_ne!(first["task_id"], second["task_id"]);
    let state = f.get(&path).await;
    assert_eq!(state["results"][1]["status"], "pending");
    assert_eq!(
        state["results"][0]["attempts"][0]["review"]["decision"],
        "retry"
    );
    assert!(!state.to_string().contains("old_text"));
    let id = second["approval_id"].as_str().unwrap();
    let shown = f
        .send(
            &format!("/v1/aif/approvals/{id}/patch"),
            json!({"task_id":second["task_id"]}),
        )
        .await;
    assert_eq!(shown["arguments"]["edits"][0]["old_text"], "after");
    let invalid = f
        .send(
            &format!("/v1/aif/approvals/{id}/approve"),
            json!({"task_id":first["task_id"]}),
        )
        .await;
    assert_ne!(invalid["status"], "succeeded");
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "after");
    grant(&f, &second).await;
    let done = until(&f, &path, |r| r["status"] != "running").await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["results"][0]["reply"], "corrected");
    assert_eq!(
        done["results"][0]["attempts"][1]["review"]["patches"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
    assert_eq!(done["usage"]["review_rounds"], 2);
    assert_eq!(done["usage"]["tool_attempts"], 7);
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "corrected content");
    {
        let log = calls.lock().unwrap();
        let judges: Vec<Value> = log
            .iter()
            .filter(|v| v["tools"][0]["function"]["name"] == "submit_team_review")
            .map(|v| serde_json::from_str(v["messages"][1]["content"].as_str().unwrap()).unwrap())
            .collect();
        assert_eq!(judges.len(), 2);
        let first = &judges[0]["patches"][0];
        assert_eq!(first["edits"][0]["old_text"], "before");
        assert_eq!(first["files"][0]["lines"], json!([1]));
        assert_eq!(judges[1]["patches"][0], *first);
        assert_eq!(
            judges[1]["patches"][1]["edits"][0]["new_text"],
            "corrected content"
        );
        assert_eq!(
            handoff(&log.last().unwrap()["messages"][1]),
            json!([{"id":"worker","reply":"corrected","truncated":false}])
        );
    }
    assert_eq!(
        rusqlite::Connection::open(f.dir.path().join("state/clavis-rust.sqlite3"))
            .unwrap()
            .query_row("SELECT count(*) FROM team_edit_receipts", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        0
    );
    f.restart().await;
    assert_eq!(f.get(&path).await, done);
}

#[tokio::test]
async fn changed_file_during_editor_review_blocks_publication_and_takeover() {
    let (f, calls, path, first) = edited("slow accept").await;
    grant(&f, &first).await;
    until(&f, &path, |r| {
        r["results"][0]["status"] == "reviewing" && calls.lock().unwrap().len() == 4
    })
    .await;
    fs::write(file(&f), "external save").unwrap();
    let done = until(&f, &path, |r| r["status"] != "running").await;
    assert_eq!(
        done["results"][0]["error_code"], "team_review_file_changed",
        "{done}"
    );
    assert_eq!(done["results"][1]["status"], "skipped");
    assert_eq!(done["usage"]["review_rounds"], 1);
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "external save");
}

#[tokio::test]
async fn rejection_of_backup_preserves_approved_edits_and_blocks_consumer() {
    let (f, _calls, path, first) = edited("revise").await;
    grant(&f, &first).await;
    let ticket = approval(&f).await;
    let id = ticket["approval_id"].as_str().unwrap();
    f.send(
        &format!("/v1/aif/approvals/{id}/reject"),
        json!({"task_id":ticket["task_id"]}),
    )
    .await;
    let done = until(&f, &path, |r| r["status"] != "running").await;
    assert_eq!(done["results"][0]["status"], "rejected", "{done}");
    assert_eq!(done["results"][1]["status"], "skipped");
    assert_eq!(done["usage"]["review_rounds"], 1);
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "after");
}

#[tokio::test]
async fn reviewed_edit_cannot_skip_reread_or_expand_path_or_autoresume() {
    let (f, calls) = fixture().await;
    fs::write(file(&f), "before").unwrap();
    for bad in ["scope", "resume", "read"] {
        let mut req = edit_graph("revise");
        match bad {
            "scope" => {
                req["subagents"][0]["review"]["alternate"]["allowed_write_paths"] = json!(["b"])
            }
            "read" => {
                req["subagents"][0]["allowed_tools"] =
                    json!(["preview_patch_set", "apply_patch_set"])
            }
            _ => req["auto_continue"] = json!({"delay_ms":100,"max_resumes":1}),
        }
        assert_eq!(f.send(URI, req).await["ok"], false);
    }
    assert!(calls.lock().unwrap().is_empty());
    let mut req = edit_graph("revise");
    req["subagents"][0]["review"]["alternate"]["task"] = json!("skip current");
    let path = submit(&f, req).await;
    grant(&f, &approval(&f).await).await;
    let done = until(&f, &path, |r| r["status"] != "running").await;
    assert_eq!(done["status"], "incomplete", "{done}");
    assert_eq!(done["results"][1]["status"], "skipped");
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "after");
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

#[tokio::test]
async fn approved_edit_survives_manual_pause_before_review_without_replaying_patch() {
    let (mut f, calls, path, first) = edited("accept").await;
    assert_eq!(
        f.send(&format!("{path}/pause"), json!({})).await["pause_requested"],
        true
    );
    grant(&f, &first).await;
    let paused = until(&f, &path, |r| r["status"] == "paused").await;
    assert!(paused["results"][0]["attempts"][0]["review"].is_null());
    assert_eq!(calls.lock().unwrap().len(), 3);
    f.restart().await;
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    let done = until(&f, &path, |r| r["status"] != "running").await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["usage"]["tool_attempts"], 3);
    assert_eq!(calls.lock().unwrap().len(), 5);
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "after");
}

#[tokio::test]
async fn killed_backup_with_an_unspent_ticket_keeps_first_writes_for_reconciliation() {
    let (mut f, _calls, path, first) = edited("revise").await;
    grant(&f, &first).await;
    let second = approval(&f).await;
    assert_ne!(first["task_id"], second["task_id"]);
    f.restart().await;
    let state = f.get(&path).await;
    assert_eq!(state["status"], "needs_reconciliation", "{state}");
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert_eq!(fs::read_to_string(file(&f)).unwrap(), "after");
}
