use anyhow::Result;
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::time::sleep;

async fn settled(app: &Harness, id: &str) -> Result<Value> {
    for _ in 0..250 {
        let v = app.team_status(id)?;
        if v["status"] != "running" {
            return Ok(v);
        }
        sleep(Duration::from_millis(15)).await;
    }
    anyhow::bail!("team timeout")
}
#[tokio::test]
async fn graph_replaces_only_pending_and_reuses_promoted_experience() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let log = Arc::new(Mutex::new(Vec::new()));
    let calls = log.clone();
    let model = Arc::new(move |r: ModelRequest| {
        calls
            .lock()
            .unwrap()
            .push(r.messages[1]["content"].as_str().unwrap().to_owned());
        async { Ok(json!({"role":"assistant","content":"verified sample"})) }
    });
    let open = || Harness::open(&state, json!({}), vec![], Some(model.clone()));
    let h = open()?;
    let a = h
        .submit_team(
            json!({"goal":"inventory","yield_after_waves":1,"subagents":[
        {"id":"r","task":"inspect"},{"id":"x","task":"unused","depends_on":["r"]}]}),
        )
        .await?;
    let id = a["team_id"].as_str().unwrap();
    let before = settled(&h, id).await?;
    assert_eq!(before["status"], "paused", "{before}");
    let change = json!({"generation":before["generation"],"pending":[
      {"id":"a","task":"audit","depends_on":["r"]},
      {"id":"b","task":"compare","depends_on":["r"]},
      {"id":"join","task":"merge","depends_on":["a","b"]}],"result_id":"join"});
    for invalid in [json!(["join"]), json!(["missing"]), json!(["a"])] {
        let mut bad = change.clone();
        bad["pending"][0]["depends_on"] = invalid;
        assert!(h.revise_team(id, bad).is_err());
    }
    h.revise_team(id, change.clone())?;
    assert!(h.revise_team(id, change).is_err());
    drop(h);
    let h = open()?;
    h.resume_team(id).await?;
    assert_eq!(settled(&h, id).await?["status"], "paused");
    h.resume_team(id).await?;
    let after = settled(&h, id).await?;
    assert_eq!(after["status"], "succeeded", "{after}");
    assert_eq!(
        after["results"][0]["task_id"],
        before["results"][0]["task_id"]
    );
    assert_eq!(log.lock().unwrap().len(), 4);
    let archived = h.team_memory(id, json!({"action":"archive"}))?;
    assert!(
        h.team_memory(id, json!({"action":"promote","version":"wrong"}))
            .is_err()
    );
    let promoted = h.team_memory(
        id,
        json!({"action":"promote","version":archived["record"]["version"]}),
    )?;
    drop(h);
    let h = open()?;
    let item = &promoted["record"];
    let mut req = json!({"goal":"next","subagents":[{"id":"later","task":"use lesson","experience":[{"key":item["key"],"version":item["version"]}]}]});
    h.subagents(req.clone()).await?;
    assert!(
        log.lock()
            .unwrap()
            .last()
            .unwrap()
            .contains("verified sample")
    );
    req["subagents"][0]["experience"][0]["version"] = json!("stale");
    assert!(h.subagents(req).await.is_err());
    Ok(())
}

#[tokio::test]
async fn contract_failure_has_one_fresh_attempt_and_independent_reviewer() -> Result<()> {
    use axum::{Json, Router, routing::post};
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let url = format!("http://{}/v1", listener.local_addr()?);
    let router=Router::new().route("/v1/chat/completions",post(|Json(req):Json<Value>|async move {
        assert_eq!(req["model"],"judge");
        assert!(req["tools"].as_array().is_none_or(Vec::is_empty));
        assert_eq!(req["messages"].as_array().unwrap().len(),2);
        let input:Value=serde_json::from_str(req["messages"][1]["content"].as_str().unwrap()).unwrap();
        assert_eq!(input["candidate"],"42");
        Json(json!({"choices":[{"message":{"role":"assistant","content":"{\"decision\":\"accept\",\"reason\":\"verified\"}"},"finish_reason":"stop"}]}))
    }));
    tokio::spawn(async move {
        axum::serve(listener, router).await.unwrap();
    });
    let dir = tempfile::tempdir()?;
    let h = Harness::open(
        dir.path().join("state"),
        json!({"reviewer":{"model":"judge","base_url":url,"format":"json","stream":false}}),
        vec![],
        Some(Arc::new(|r: ModelRequest| async move {
            let s = r.messages[1]["content"].as_str().unwrap();
            Ok(json!({"role":"assistant","content":if s.starts_with("correct"){"42"}else{"41"}}))
        })),
    )?;
    let req = json!({"goal":"calculate","result_id":"answer","subagents":[{"id":"answer","task":"try","review":{"criteria":"exact answer","expected_json":42,"alternate":{"task":"correct"}}}]});
    let ack = h.submit_team(req).await?;
    let report = settled(&h, ack["team_id"].as_str().unwrap()).await?;
    assert_eq!(report["status"], "succeeded", "{report}");
    let attempts = &report["results"][0]["attempts"];
    assert_eq!(attempts[0]["review"]["backend"], "contract");
    assert_eq!(attempts[1]["review"]["backend"], "dedicated");
    assert_ne!(attempts[0]["session_id"], attempts[1]["session_id"]);
    assert_eq!(report["usage"]["review_rounds"], 1);
    Ok(())
}

#[tokio::test]
async fn concurrent_roots_block_join_when_both_attempts_miss_contract() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let barrier = Arc::new(tokio::sync::Barrier::new(2));
    let seen = Arc::new(Mutex::new(Vec::new()));
    let log = seen.clone();
    let model = Arc::new(move |r: ModelRequest| {
        let gate = barrier.clone();
        let task = r.messages[1]["content"].as_str().unwrap().to_owned();
        log.lock().unwrap().push(task.clone());
        async move {
            if task.starts_with("root") {
                tokio::time::timeout(Duration::from_secs(2), gate.wait()).await?;
            }
            Ok(json!({"role":"assistant","content":"41"}))
        }
    });
    let h = Harness::open(dir.path().join("state"), json!({}), vec![], Some(model))?;
    let ack = h.submit_team(json!({"goal":"check","max_parallel":2,"subagents":[
        {"id":"left","task":"root left","review":{"criteria":"exact","expected_json":42,"alternate":{"task":"alternate"}}},
        {"id":"right","task":"root right"},
        {"id":"join","task":"forbidden","depends_on":["left","right"]}
    ]})).await?;
    let id = ack["team_id"].as_str().unwrap();
    let report = settled(&h, id).await?;
    let rows = &report["results"];
    assert_eq!(rows[0]["diagnosis"], "candidate_rejected", "{report}");
    assert_eq!(rows[1]["status"], "succeeded");
    assert_eq!(rows[2]["diagnosis"], "blocked_dependency");
    assert_eq!(seen.lock().unwrap().len(), 3);
    assert!(h.team_memory(id, json!({"action":"archive"})).is_err());
    Ok(())
}
