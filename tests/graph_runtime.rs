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

#[tokio::test]
async fn late_contract_rolls_back_only_descendants_then_learns_verified_fields() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let calls = Arc::new(Mutex::new(Vec::new()));
    let log = calls.clone();
    let model = Arc::new(move |r: ModelRequest| {
        let s = r.messages[1]["content"].as_str().unwrap();
        let mut trace = log.lock().unwrap();
        let answer = if s.starts_with("count") && trace.is_empty() {
            "41"
        } else if s.starts_with("lesson") {
            r#"{"limit":42,"discard":"draft"}"#
        } else {
            "42"
        };
        trace.push(s.to_string());
        async move { Ok(json!({"role":"assistant","content":answer})) }
    });
    let h = Harness::open(
        dir.path().join("state"),
        json!({"team_workers":1}),
        vec![],
        Some(model),
    )?;
    let a = h
        .submit_team(json!({"goal":"audit","yield_after_waves":2,"subagents":[
            {"id":"root","task":"count"},{"id":"keep","task":"keep"},
            {"id":"derived","task":"derived","depends_on":["root"]},
            {"id":"finish","task":"end","depends_on":["derived"]}
        ]}))
        .await?;
    let id = a["team_id"].as_str().unwrap();
    let before = settled(&h, id).await?;
    let patch = json!({"generation":before["generation"],"recheck":{"root":42}});
    let reset = h.revise_team(id, patch.clone())?;
    assert_eq!(reset["invalidated"], json!(["root", "derived", "finish"]));
    assert!(h.revise_team(id, patch).is_err());
    h.resume_team(id).await?;
    let mid = settled(&h, id).await?;
    assert_eq!(mid["status"], "paused", "{mid}");
    h.resume_team(id).await?;
    let r = settled(&h, id).await?;
    assert_eq!(r["status"], "succeeded", "{r}");
    assert_eq!(r["results"][1]["task_id"], before["results"][1]["task_id"]);
    assert_ne!(r["results"][2]["task_id"], before["results"][2]["task_id"]);
    assert_eq!(calls.lock().unwrap().len(), 6);
    let ack=h.submit_team(json!({"goal":"learn","result_id":"result","learn_fields":["limit"],"subagents":[
        {"id":"result","task":"lesson","review":{"criteria":"data","contract_only":true,"expected_json":{"limit":42,"discard":"draft"}}}
    ]})).await?;
    let tid = ack["team_id"].as_str().unwrap();
    let learned = settled(&h, tid).await?;
    assert_eq!(learned["status"], "succeeded", "{learned}");
    let db = rusqlite::Connection::open(dir.path().join("state/clavis-rust.sqlite3"))?;
    let lesson: String = db.query_row(
        "select json_extract(body,'$.value') from memory where key=?",
        [format!("team-{tid}")],
        |row| row.get(0),
    )?;
    assert_eq!(lesson, r#"{"limit":42}"#);
    Ok(())
}

#[tokio::test]
async fn global_workers_limit_concurrent_graphs() -> Result<()> {
    use std::sync::atomic::{AtomicUsize, Ordering::SeqCst};
    let dir = tempfile::tempdir()?;
    let active = Arc::new(AtomicUsize::new(0));
    let high = Arc::new(AtomicUsize::new(0));
    let peak = high.clone();
    let h = Harness::open(
        dir.path().join("s"),
        json!({"team_workers":2}),
        vec![],
        Some(Arc::new(move |_: ModelRequest| {
            let (n, p) = (active.clone(), peak.clone());
            async move {
                p.fetch_max(n.fetch_add(1, SeqCst) + 1, SeqCst);
                sleep(Duration::from_millis(25)).await;
                n.fetch_sub(1, SeqCst);
                Ok(json!({"role":"assistant","content":"ok"}))
            }
        })),
    )?;
    let req =
        json!({"goal":"parallel","subagents":[{"task":"one"},{"task":"two"},{"task":"three"}]});
    let (a, b) = tokio::try_join!(h.subagents(req.clone()), h.subagents(req))?;
    assert_eq!(a["ok"], true);
    assert_eq!(b["ok"], true);
    assert_eq!(high.load(SeqCst), 2);
    Ok(())
}

#[test]
fn distinct_reviewer_must_not_share_a_worker_fallback() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let settings = |name: &str| json!({"model":name,"base_url":"http://127.0.0.1:18901/v1"});
    let mut cfg = json!({"models":{"providers":[settings("primary"),settings("other")]},"reviewer":settings("other")});
    cfg["reviewer"]["require_distinct"] = json!(true);
    assert!(Harness::open(dir.path().join("state"), cfg.clone(), vec![], None).is_err());
    cfg["reviewer"]["model"] = json!("third");
    Harness::open(dir.path().join("state"), cfg, vec![], None)?;
    Ok(())
}

#[tokio::test]
async fn phase_checkpoints_survive_restart_and_expand_one_graph_past_24() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let calls = Arc::new(Mutex::new(Vec::new()));
    let trace = calls.clone();
    let model = Arc::new(move |r: ModelRequest| {
        let trace = trace.clone();
        async move {
            if r.functions.is_empty() {
                return Ok(json!({"role":"assistant","content":"evidence"}));
            }
            let data: Value = serde_json::from_str(r.messages[1]["content"].as_str().unwrap())?;
            let mut log = trace.lock().unwrap();
            if !log.is_empty() {
                assert_eq!(data["prior_results"][0]["reply"], "evidence");
            }
            log.push(data);
            let tasks:Vec<_>=(0..8).map(|i|json!({"id":format!("n{i}"),"role":"discuss","task":"inspect","depends_on":if i==7{(0..7).map(|k|format!("n{k}")).collect::<Vec<_>>()}else{vec![]}})).collect();
            let plan = json!({"subagents":tasks,"result_id":"n7"});
            Ok(
                json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"plan","function":{"name":"submit_team_plan","arguments":plan.to_string()}}]}),
            )
        }
    });
    let open = || {
        Harness::open(
            dir.path().join("state"),
            json!({}),
            vec![],
            Some(model.clone()),
        )
    };
    let h = open()?;
    let ack=h.auto_team(json!({"goal":"deliver","phases":["audit","code","test","report"],"yield_after_waves":2})).await?;
    let id = ack["team_id"].as_str().unwrap();
    let first = settled(&h, id).await?;
    assert_eq!(first["status"], "paused", "{first}");
    let original = first["results"][0]["task_id"].clone();
    drop(h);
    let h = open()?;
    for _ in 0..12 {
        h.resume_team(id).await?;
        let snapshot = settled(&h, id).await?;
        if snapshot["status"] == "succeeded" {
            break;
        }
        assert_eq!(snapshot["status"], "paused");
    }
    let r = h.team_status(id)?;
    assert_eq!(r["status"], "succeeded");
    assert_eq!(r["results"].as_array().unwrap().len(), 32);
    assert_eq!(r["results"][0]["task_id"], original);
    assert_eq!(r["usage"]["planning_rounds"], 4);
    assert_eq!(r["usage"]["model_rounds"], 36);
    assert_eq!(r["phase"]["number"], 4);
    Ok(())
}

#[tokio::test]
async fn large_dag_checks_cycles_and_preserves_tool_budget() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let h = Harness::open(
        dir.path().join("state"),
        json!({"permissions":{"files_read":true}}),
        vec![],
        Some(Arc::new(|_: ModelRequest| async {
            Ok(json!({"role":"assistant","content":"ok"}))
        })),
    )?;
    let mut tasks:Vec<_>=(0..256).map(|i|json!({"id":format!("n{i}"),"task":"test","depends_on":if i==0{vec![]}else{vec![format!("n{}",i-1)]}})).collect();
    let ok = h
        .subagents(json!({"goal":"loop","subagents":tasks}))
        .await?;
    assert_eq!(ok["results"].as_array().unwrap().len(), 256);
    assert_eq!(ok["status"], "succeeded");
    let mut scans =
        vec![json!({"mode":"read_only","allowed_tools":["list_files"],"task":"inspect"}); 32];
    assert!(
        h.subagents(json!({"goal":"inspect","subagents":scans}))
            .await
            .is_err()
    );
    let mixed = h
        .subagents(json!({"goal":"inspect","allowed_tools":["list_files"],"subagents":scans}))
        .await?;
    assert_eq!(mixed["status"], "succeeded");
    scans[31]["allowed_tools"] = json!(["apply_patch_set"]);
    assert!(
        h.subagents(json!({"goal":"inspect","allowed_tools":["list_files"],"subagents":scans}))
            .await
            .is_err()
    );
    tasks[0]["depends_on"] = json!(["n255"]);
    assert!(
        h.subagents(json!({"goal":"cycle","subagents":tasks}))
            .await
            .is_err()
    );
    Ok(())
}

#[tokio::test]
async fn lesson_search_reranks_promoted_records_before_dispatch() -> Result<()> {
    let d = tempfile::tempdir()?;
    let model = Arc::new(|r: ModelRequest| async move {
        if r.functions
            .first()
            .is_some_and(|f| f["function"]["name"] == "submit_team_plan")
        {
            let plan = json!({"subagents":[{"id":"one","role":"discuss","task":"reuse","depends_on":[]}],"result_id":"one"});
            return Ok(
                json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"plan","function":{"name":"submit_team_plan","arguments":plan.to_string()}}]}),
            );
        }
        if !r.functions.is_empty() {
            assert_eq!(r.functions[0]["function"]["name"], "select_memories");
            return Ok(
                json!({"role":"assistant","content":null,"tool_calls":[{"id":"select","type":"function","function":{"name":"select_memories","arguments":"{\"indices\":[0]}"}}]}),
            );
        }
        let body = r.messages[1]["content"].as_str().unwrap();
        if body.starts_with("reuse") {
            assert!(body.contains("offline verification"), "{body}");
        }
        Ok(json!({"role":"assistant","content":"offline verification"}))
    });
    let open = || {
        Harness::open(
            d.path().join("state"),
            json!({"memory":{"semantic_search":true}}),
            vec![],
            Some(model.clone()),
        )
    };
    let app = open()?;
    let a = app
        .submit_team(
            json!({"goal":"save","result_id":"a","subagents":[{"id":"a","task":"inspect"}]}),
        )
        .await?;
    let id = a["team_id"].as_str().unwrap();
    settled(&app, id).await?;
    let r = app.team_memory(id, json!({"action":"archive"}))?;
    app.team_memory(
        id,
        json!({"action":"promote","version":r["record"]["version"]}),
    )?;
    drop(app);
    let app = open()?;
    assert!(app.submit_team(json!({"goal":"learn","denied_tools":["recall_memory"],"lesson_query":"离线验收","subagents":[{"task":"reuse"}]})).await.is_err());
    let ack = app
        .submit_team(
            json!({"goal":"learn","lesson_query":"离线验收","subagents":[{"task":"reuse"}]}),
        )
        .await?;
    let final_state = settled(&app, ack["team_id"].as_str().unwrap()).await?;
    assert_eq!(final_state["usage"]["recall_rounds"], 1);
    assert_eq!(final_state["usage"]["model_rounds"], 2);
    let rolling = app
        .auto_team(json!({"goal":"learn","lesson_query":"离线验收","phases":["inspect","report"]}))
        .await?;
    let report = settled(&app, rolling["team_id"].as_str().unwrap()).await?;
    assert_eq!(report["status"], "succeeded", "{report}");
    assert_eq!(report["usage"]["recall_rounds"], 1);
    assert_eq!(report["usage"]["model_rounds"], 5);
    Ok(())
}
