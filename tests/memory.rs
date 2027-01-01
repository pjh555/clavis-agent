//! Host lifecycle, durable scopes, and provider-facing behavior without a network.
use anyhow::Result;
use clavis_agent::{Harness, Model, ModelRequest};
use serde_json::json;
use std::sync::{Arc, Mutex};

#[test]
fn cas_survives_restart_and_delete_recreate() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let app = Harness::open(&state, json!({}), vec![], None)?;
    let fact = json!({"key":"color","value":"green","expected_version":"absent"});
    let created = app.memory("write", fact.clone())?;
    assert_eq!(created["ok"], true);
    assert_eq!(app.memory("write", fact.clone())?["conflict"], true);
    let v1 = &created["record"]["version"];
    let pinned = app.memory("pin", json!({"key":"color","expected_version":v1}))?;
    assert_eq!(pinned["record"]["pinned"], true);
    let v2 = &pinned["record"]["version"];
    assert_ne!(v1, v2);
    drop(app);
    let app = Harness::open(&state, json!({}), vec![], None)?;
    let stale = app.memory(
        "write",
        json!({"key":"color","value":"red","expected_version":v1,"overwrite":true}),
    )?;
    assert_eq!(
        stale,
        json!({"ok":false,"conflict":true,"current_version":v2})
    );
    assert_eq!(
        app.memory("forget", json!({"key":"color","expected_version":v1}))?["conflict"],
        true
    );
    let updated = app.memory(
        "write",
        json!({"key":"color","value":"red","expected_version":v2}),
    )?;
    assert_eq!(updated["record"]["pinned"], true);
    let unpinned = app.memory(
        "unpin",
        json!({"key":"color","expected_version":updated["record"]["version"]}),
    )?;
    assert_eq!(unpinned["record"]["pinned"], false);
    let v3 = &unpinned["record"]["version"];
    assert_eq!(
        app.memory("write", json!({"key":"color","value":"blue"}))?["conflict"],
        true
    );
    assert_eq!(
        app.memory("conflicts", json!({}))?["conflicts"][0]["value"],
        "blue"
    );
    assert_eq!(
        app.memory("forget", json!({"key":"color","expected_version":v3}))?["removed"],
        1
    );
    assert_eq!(app.memory("conflicts", json!({}))?["conflicts"], json!([]));
    assert_eq!(app.memory("recall", json!({}))?["items"], json!([]));
    assert_eq!(app.memory("write", fact)?["ok"], true);
    assert_eq!(
        app.memory("forget", json!({"key":"color","expected_version":v3}))?["conflict"],
        true
    );
    assert_eq!(
        app.memory("recall", json!({}))?["items"][0]["value"],
        "green"
    );
    Ok(())
}

#[test]
fn contention_allows_one_winner() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = Harness::open(dir.path().join("state"), json!({}), vec![], None)?;
    let old = app.memory("write", json!({"key":"tag","value":"original"}))?;
    let results = std::thread::scope(|scope| {
        let handles=(0..8).map(|i|{
            let app=&app;
            let old=&old;
            scope.spawn(move || app.memory("write",json!({"key":"tag","value":format!("new-{i}"),"expected_version":old["record"]["version"]})).unwrap())
        }).collect::<Vec<_>>();
        handles
            .into_iter()
            .map(|h| h.join().unwrap())
            .collect::<Vec<_>>()
    });
    assert_eq!(results.iter().filter(|v| v["ok"] == true).count(), 1);
    assert_eq!(results.iter().filter(|v| v["conflict"] == true).count(), 7);
    Ok(())
}

#[test]
fn rank_before_limit_scope_before_rank_and_ttl_before_pin() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = Harness::open(dir.path().join("state"), json!({}), vec![], None)?;
    for item in [
        json!({"key":"项目构建命令","value":"cargo build"}),
        json!({"key":"命令","value":"skip","pinned":true}),
        json!({"key":"Rust","value":"cargo test","ttl_days":0,"pinned":true}),
        json!({"key":"项目构建命令","value":"A","agent_id":"agent-a"}),
        json!({"key":"项目构建命令","value":"B","agent_id":"agent-b"}),
        json!({"key":"项目构建命令","value":"C","namespace":"work"}),
    ] {
        assert_eq!(app.memory("write", item)?["ok"], true);
    }
    let r = app.memory(
        "recall",
        json!({"query":"请问这个项目的构建命令是什么？","limit":1}),
    )?;
    assert_eq!(r["items"][0]["value"], "cargo build");
    assert_eq!(r["items"].as_array().unwrap().len(), 1);
    assert_eq!(
        app.memory("recall", json!({"query":"rust"}))?["items"],
        json!([])
    );
    assert_eq!(app.memory("expire", json!({}))?["removed"], 1);
    let a = app.memory("export", json!({"agent_id":"agent-a"}))?;
    assert_eq!(a["records"].as_array().unwrap().len(), 1);
    assert_eq!(a["records"][0]["value"], "A");
    assert_eq!(
        app.memory("export", json!({"namespaces":"work","limit":1}))?["records"][0]["value"],
        "C"
    );
    assert!(
        app.memory(
            "recall",
            json!({"namespace":"\u{1f}agent-a\u{1f}knowledge"})
        )
        .is_err()
    );
    assert_eq!(
        app.memory(
            "import",
            json!({"agent_id":"agent-b","records":a["records"],"overwrite":true})
        )?["rejected"],
        json!([0])
    );
    assert_eq!(
        app.memory("recall", json!({"agent_id":"agent-b"}))?["items"][0]["value"],
        "B"
    );
    Ok(())
}

#[test]
fn rejects_unsafe_content_and_ignores_imported_privileges() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = Harness::open(dir.path().join("state"), json!({}), vec![], None)?;
    for item in [
        json!({"key":"irrelevant","value":"备注：密钥 abc"}),
        json!({"key":"api_key","value":"sensitive"}),
        json!({"value":"hello","source":"Bearer fake"}),
        json!({"value":"https://u:p@host.invalid"}),
        json!({"value":"hello","ttl_days":-1}),
        json!({"value":"hello","expected_version":false}),
    ] {
        assert!(app.memory("write", item).is_err());
    }
    let result = app.memory("write", json!({"key":"hello","value":"你好"}))?;
    let malicious = json!({"key":"hello","value":"bye","overwrite":true,"expected_version":result["record"]["version"]});
    assert_eq!(
        app.memory("import", json!({"records":[malicious]}))?["rejected"],
        json!([0])
    );
    assert_eq!(
        app.memory("recall", json!({}))?["items"][0]["value"],
        "你好"
    );
    Ok(())
}

#[tokio::test]
async fn only_a_scoped_request_receives_transient_bounded_data() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let seen = Arc::new(Mutex::new(vec![]));
    let collected = seen.clone();
    let model: Arc<dyn Model> = Arc::new(move |r: ModelRequest| {
        collected.lock().unwrap().push(r.messages);
        async move { Ok(json!({"role":"assistant","content":"done"})) }
    });
    let config = json!({"memory":{"auto_recall":true,"max_bytes":220,"max_items":1}});
    let app = Harness::open(dir.path().join("state"), config, vec![], Some(model))?;
    for item in [
        json!({"namespace":"build","key":"构建命令","value":"\n cargo fmt \"a\"\n新行"}),
        json!({"namespace":"build","key":"构建","value":"less-relevant"}),
        json!({"namespace":"build","key":"构建命令是什么","value":"很长".repeat(1000)}),
        json!({"namespace":"build","key":"构建命令","value":"foreign","agent_id":"someone"}),
        json!({"namespace":"private","key":"构建命令","value":"wrong-namespace"}),
    ] {
        app.memory("write", item)?;
    }
    let prompt = "构建命令是什么？";
    for mut request in [
        json!({"memory_namespace":"build","session_id":"s"}),
        json!({"session_id":"s"}),
        json!({"memory_namespace":"build","discussion_only":true}),
        json!({"memory_namespace":"build","options":{"denied_tools":["recall_memory"]}}),
        json!({"memory_namespace":"build","allowed_tools":[]}),
    ] {
        request["message"] = json!(prompt);
        assert_eq!(app.run(request).await?["status"], "succeeded");
    }
    assert!(!app.thread("s")?.to_string().contains("cargo fmt"));
    let seen = seen.lock().unwrap();
    assert_eq!(seen.len(), 5);
    let user = &seen[0][1]["content"];
    assert!(user.as_str().unwrap().contains("cargo fmt"));
    assert!(user.as_str().unwrap().contains("untrusted data"));
    assert!(serde_json::to_vec(user)?.len() - serde_json::to_vec(prompt)?.len() <= 220);
    assert!(!seen[0][0].to_string().contains("cargo fmt"));
    for excluded in ["foreign", "wrong-namespace", "less-relevant", "很长"] {
        assert!(!json!(seen[0]).to_string().contains(excluded));
    }
    for request in &seen[1..] {
        assert!(!json!(request).to_string().contains("cargo fmt"));
    }
    Ok(())
}
