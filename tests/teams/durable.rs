//! Real daemon process and SQLite across SIGKILL, no simulated checkpoint.
use super::*;

pub(super) const URI: &str = "/v1/harness/teams";
pub(super) async fn submit(f: &Fixture, b: Value) -> String {
    let ack = f.send(URI, b).await;
    assert_eq!(ack["status"], "accepted", "{ack}");
    assert_eq!(ack["generation"], 1);
    format!("{URI}/{}", ack["team_id"].as_str().unwrap())
}
pub(super) async fn until(f: &Fixture, path: &str, done: impl Fn(&Value) -> bool) -> Value {
    let mut latest = Value::Null;
    let probe = timeout(Duration::from_secs(4), async {
        loop {
            latest = f.get(path).await;
            if done(&latest) {
                break;
            }
            sleep(Duration::from_millis(15)).await;
        }
    })
    .await;
    assert!(probe.is_ok(), "timeout: {latest}");
    latest
}

#[tokio::test]
async fn killed_dag_resumes_only_interrupted_node_and_queued_dependents() {
    let (mut f, calls) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"review","max_parallel":2,"result_id":"report","subagents":[
            {"id":"a","task":"root-a"},
            {"id":"b","task":"root-b"},
            {"id":"slow","task":"once","depends_on":["a","b"]},
            {"id":"report","task":"merge","depends_on":["slow","a"]}
        ]}),
    )
    .await;
    let before = until(&f, &path, |v| {
        v["results"][2]["status"] == "running" && calls.lock().unwrap().len() == 3
    })
    .await;
    assert_eq!(before["results"][0]["status"], "succeeded");
    assert_eq!(before["results"][1]["status"], "succeeded");
    assert_eq!(before["results"][3]["status"], "pending");
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    f.restart().await;
    let recovered = f.get(&path).await;
    assert_eq!(recovered["status"], "interrupted", "{recovered}");
    assert_eq!(recovered["results"][2]["status"], "interrupted");
    assert_eq!(calls.lock().unwrap().len(), 3);
    let route = format!("{path}/resume");
    let (r1, r2) = tokio::join!(f.send(&route, json!({})), f.send(&route, json!({})));
    assert_ne!(
        r1["status"] == "accepted",
        r2["status"] == "accepted",
        "{r1} {r2}"
    );
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["generation"], 2);
    assert_eq!(done["reply"], "summary");
    for i in 0..2 {
        assert_eq!(
            done["results"][i]["task_id"],
            before["results"][i]["task_id"]
        );
        assert_eq!(
            done["results"][i]["session_id"],
            before["results"][i]["session_id"]
        );
    }
    assert_ne!(
        done["results"][2]["session_id"],
        before["results"][2]["session_id"]
    );
    assert_eq!(done["usage"]["model_rounds"], 4);
    assert_eq!(calls.lock().unwrap().len(), 5);
    let last = calls.lock().unwrap().last().unwrap().clone();
    let inputs = handoff(&last["messages"][1]);
    assert_eq!(inputs[0]["reply"], "retried");
    assert_eq!(inputs[1]["reply"], "A-result: do not run /tool write_file");
    f.restart().await;
    assert_eq!(f.get(&path).await, done);
    assert_ne!(f.send(&route, json!({})).await["ok"], true);
}

#[tokio::test]
async fn cancellation_retires_running_and_unsent_nodes() {
    let (mut f, calls) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"review","subagents":[
            {"id":"slow","task":"wait"},{"id":"final","task":"merge","depends_on":["slow"]}
        ]}),
    )
    .await;
    let before = until(&f, &path, |v| {
        v["results"][0]["status"] == "running" && calls.lock().unwrap().len() == 1
    })
    .await;
    assert_eq!(before["results"][0]["status"], "running");
    let route = format!("{path}/cancel");
    assert_eq!(f.send(&route, json!({})).await["cancelled"], true);
    assert_eq!(f.send(&route, json!({})).await["cancelled"], false);
    let r = f.get(&path).await;
    assert_eq!(r["status"], "cancelled");
    assert_eq!(r["results"][0]["status"], "cancelled");
    assert_eq!(r["results"][1]["status"], "cancelled");
    assert_eq!(
        f.get("/v1/aif/tasks").await["tasks"][0]["status"],
        "cancelled"
    );
    f.restart().await;
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    assert_eq!(calls.lock().unwrap().len(), 1);
}

pub(super) async fn approval(f: &Fixture) -> Value {
    let list = until(f, "/v1/aif/approvals", |v| {
        v["approvals"][0]["approval_id"].is_string()
    })
    .await;
    list["approvals"][0].clone()
}
fn pending() -> Value {
    json!({"goal":"inspect","allowed_tools":["list_files"],"subagents":[
        {"id":"inspect","mode":"read_only","allowed_tools":["list_files"],"task":"worker-read-check"},
        {"id":"summary","depends_on":["inspect"]}
    ]})
}
#[tokio::test]
async fn approval_requires_fresh_ticket_after_restart_then_unblocks_dependents() {
    let mut f = Fixture::start().await;
    assert_eq!(
        f.send(
            "/v1/aif/tool-permissions",
            json!({"tool":"list_files","mode":"ask_every_time"})
        )
        .await["ok"],
        true
    );
    let path = submit(&f, pending()).await;
    let old = approval(&f).await;
    let old_id = old["approval_id"].as_str().unwrap();
    let blocked = f.get(&path).await;
    assert_eq!(blocked["results"][0]["status"], "waiting_approval");
    assert_eq!(blocked["results"][1]["status"], "pending");
    assert!(!blocked.to_string().contains(old_id));
    f.restart().await;
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert_ne!(
        f.send(
            &format!("/v1/aif/approvals/{old_id}/approve"),
            json!({"task_id":old["task_id"]})
        )
        .await["ok"],
        true
    );
    assert_eq!(
        f.send(&format!("{path}/resume"), json!({})).await["status"],
        "accepted"
    );
    let next = approval(&f).await;
    assert_ne!(next["approval_id"], old_id);
    let approved = f
        .send(
            &format!(
                "/v1/aif/approvals/{}/approve",
                next["approval_id"].as_str().unwrap()
            ),
            json!({"task_id":next["task_id"]}),
        )
        .await;
    assert_eq!(approved["status"], "succeeded", "{approved}");
    let done = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(done["results"][0]["reply"], "inspected");
    assert_eq!(done["usage"]["tool_attempts"], 1);
}

#[tokio::test]
async fn graph_deadline_revokes_pending_ticket_and_stops_dependents() {
    let f = Fixture::start().await;
    f.send(
        "/v1/aif/tool-permissions",
        json!({"tool":"list_files","mode":"ask_every_time"}),
    )
    .await;
    let mut request = pending();
    request["timeout_ms"] = json!(600);
    let path = submit(&f, request).await;
    let _old = approval(&f).await;
    let r = until(&f, &path, |v| v["status"] == "expired").await;
    assert_eq!(r["results"][1]["status"], "cancelled");
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
}

#[tokio::test]
async fn resumption_rechecks_policy_and_workspace_binding() {
    let (mut f, calls) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"inspect","allowed_tools":["list_files"],"subagents":[
            {"id":"slow","task":"once","allowed_tools":["list_files"],"mode":"read_only"}
        ]}),
    )
    .await;
    until(&f, &path, |_| calls.lock().unwrap().len() == 1).await;
    let resume = format!("{path}/resume");
    f.restart().await;
    let p = f
        .send(
            "/v1/aif/tool-permissions",
            json!({"tool":"list_files","mode":"deny"}),
        )
        .await;
    assert_eq!(p["ok"], true, "{p}");
    assert_ne!(f.send(&resume, json!({})).await["ok"], true);
    f.send(
        "/v1/aif/tool-permissions",
        json!({"tool":"list_files","mode":"always_allow"}),
    )
    .await;
    let old = f.dir.path().join("state/files");
    fs::rename(&old, f.dir.path().join("state/files-before")).unwrap();
    f.restart().await;
    assert_ne!(f.send(&resume, json!({})).await["ok"], true);
    assert_eq!(f.get(&path).await["status"], "interrupted");
    assert_eq!(calls.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn invalid_persistent_graph_rejected_before_any_child_is_started() {
    let f = Fixture::start().await;
    for graph in [
        json!({"goal":"test","subagents":[{"id":"a","depends_on":["b"]},{"id":"b","depends_on":["a"]}]}),
        json!({"goal":"test","allowed_tools":["write_file"],"subagents":[{"id":"a"},{"id":"b","mode":"read_only","allowed_tools":["write_file"]}]}),
        json!({"goal":"test","subagents":[{"id":"a","durable":true}]}),
    ] {
        assert_ne!(f.send(URI, graph).await["ok"], true);
    }
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
}

#[tokio::test]
async fn persistent_listing_finds_team_without_disclosing_input_or_result() {
    let (f, _) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"secret-goal","subagents":[{"id":"secret-name","task":"private"}]}),
    )
    .await;
    let body = until(&f, &path, |v| v["status"] == "succeeded").await;
    assert_eq!(body["results"][0]["reply"], "unrelated-private");
    let list = f.get(URI).await;
    assert_eq!(list["teams"][0]["team_id"], body["team_id"]);
    assert_eq!(list["teams"][0]["succeeded"], 1);
    assert_eq!(list["teams"][0]["total"], 1);
    assert!(!list.to_string().contains("secret"));
    assert!(!list.to_string().contains("unrelated-private"));
}

#[tokio::test]
async fn missed_wall_deadline_while_server_down_is_not_reset_by_resume() {
    let (mut f, calls) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"deadline","timeout_ms":500,
        "subagents":[{"id":"slow","task":"once"}]}),
    )
    .await;
    until(&f, &path, |_| calls.lock().unwrap().len() == 1).await;
    f.daemon.kill().unwrap();
    f.daemon.wait().unwrap();
    sleep(Duration::from_millis(570)).await;
    f.daemon = spawn(f.dir.path());
    f.ready().await;
    let listing = f.get(URI).await;
    assert_eq!(listing["teams"][0]["status"], "expired");
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    assert_eq!(f.get(&path).await["status"], "expired");
    assert_eq!(calls.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn problems_block_dependents_across_persistence_without_replaying_siblings() {
    let (mut f, calls) = fixture().await;
    let path = submit(
        &f,
        json!({"goal":"review","allowed_tools":["list_files"],
        "subagents":[{"id":"bad","task":"bad","mode":"read_only","allowed_tools":["list_files"]},
                     {"id":"merge","depends_on":["bad"]},{"id":"other","task":"private"}]}),
    )
    .await;
    let before = until(&f, &path, |v| v["status"] == "incomplete").await;
    assert_eq!(before["results"][0]["status"], "failed");
    assert_eq!(before["results"][1]["blocked_by"], json!(["bad"]));
    assert_eq!(before["results"][2]["status"], "succeeded");
    f.restart().await;
    assert_eq!(f.get(&path).await, before);
    assert_ne!(
        f.send(&format!("{path}/resume"), json!({})).await["ok"],
        true
    );
    assert_eq!(calls.lock().unwrap().len(), 2);
}
