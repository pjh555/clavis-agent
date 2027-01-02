//! Model requests and actual SQLite changes. The provider is deliberately untrusted.
use anyhow::Result;
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{
    path::Path,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::time::{sleep, timeout};

type Calls = Arc<Mutex<Vec<Value>>>;

fn fixture(root: &Path, facts: Value, edits: Value) -> Result<(Harness, Calls)> {
    configured_fixture(root, facts, edits, false)
}

fn configured_fixture(
    root: &Path,
    facts: Value,
    edits: Value,
    semantic: bool,
) -> Result<(Harness, Calls)> {
    let calls = Calls::default();
    let log = calls.clone();
    let provider = move |r: ModelRequest| {
        let facts = facts.clone();
        let edits = edits.clone();
        let log = log.clone();
        async move {
            let name = r
                .functions
                .first()
                .map(|v| &v["function"]["name"])
                .and_then(Value::as_str)
                .unwrap_or("");
            let args = match name {
                "submit_memory_facts" => json!({"facts":facts}),
                "submit_memory_edits" => json!({"edits":edits}),
                _ => {
                    return Ok(
                        json!({"role":"assistant","content":"untrusted reply, do not remember"}),
                    );
                }
            };
            assert_eq!(r.messages.len(), 2);
            assert_eq!(r.functions.len(), 1);
            log.lock()
                .unwrap()
                .push(serde_json::from_str(r.messages[1]["content"].as_str().unwrap()).unwrap());
            if facts.is_null() {
                std::future::pending::<()>().await;
            }
            for _ in 0..40 {
                r.deltas.send(".".into()).await.unwrap();
            }
            Ok(json!({"role":"assistant","content":null,"tool_calls":[{
                "type":"function","id":"extract","function":{"name":name,"arguments":args.to_string()}
            }]}))
        }
    };
    let app = Harness::open(
        root.join("state"),
        json!({"memory":{"consolidation":true,"semantic_search":semantic},"skills":{"enabled":false}}),
        vec![],
        Some(Arc::new(provider)),
    )?;
    Ok((app, calls))
}
async fn turn(app: &Harness, msg: &str) -> Result<()> {
    assert_eq!(
        app.run(
            json!({"message":msg,"memory_namespace":"build","session_id":"s",
        "allowed_tools":["recall_memory"]})
        )
        .await?["status"],
        "succeeded"
    );
    Ok(())
}
fn sample() -> Value {
    json!([{"source":0,"key":"build","quote":"cargo check"}])
}
fn create() -> Value {
    json!([{"op":"create","key":"build","facts":[0]}])
}
async fn start(app: &Harness) -> Result<Value> {
    let v = app
        .memory_job("start", json!({"session_id":"s","namespace":"build"}))
        .await?;
    Ok(json!({"namespace":"build","job_id":v["job_id"]}))
}
async fn wait(app: &Harness, job: &Value) -> Result<Value> {
    timeout(Duration::from_secs(5), async {
        loop {
            let data = app.memory_job("status", job.clone()).await?;
            if !matches!(data["status"].as_str(), Some("extracting" | "merging")) {
                return Ok(data);
            }
            sleep(Duration::from_millis(8)).await;
        }
    })
    .await?
}
fn ticket(job: &Value, review: &Value) -> Value {
    let mut request = job.clone();
    request["review_id"] = review["review_id"].clone();
    request
}

#[tokio::test]
async fn review_survives_restart_validates_ticket_and_preserves_expiry() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, calls) = fixture(
        dir.path(),
        sample(),
        json!([{"op":"merge","key":"build","facts":[0]}]),
    )?;
    let seed = app.memory(
        "write",
        json!({"key":"build","value":"use rust","namespace":"build","ttl_days":2}),
    )?;
    turn(&app, "cargo check").await?;
    let job = start(&app).await?;
    let ready = wait(&app, &job).await?;
    assert_eq!(ready["status"], "pending_review", "{ready}");
    assert_eq!(calls.lock().unwrap().len(), 2);
    assert_eq!(
        ready["proposals"][0]["expected_version"],
        seed["record"]["version"]
    );
    assert_eq!(ready["proposals"][0]["value"], "use rust\ncargo check");
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"][0]["value"],
        "use rust"
    );
    assert!(app.memory_job("accept", job.clone()).await.is_err());
    let mut req = ticket(&job, &ready);
    req["review_id"] = json!("wrong");
    assert!(app.memory_job("accept", req).await.is_err());
    let list = app.memory_job("list", json!({"namespace":"build"})).await?;
    assert_eq!(list["jobs"][0]["job_id"], job["job_id"]);
    assert!(!list.to_string().contains("cargo check"));
    assert!(!list.to_string().contains("review_id"));
    drop(app);
    let (app, calls) = fixture(dir.path(), json!([]), json!([]))?;
    let req = ticket(&job, &ready);
    assert_eq!(
        app.memory_job("accept", req.clone()).await?["status"],
        "accepted"
    );
    assert!(app.memory_job("accept", req).await.is_err());
    assert!(calls.lock().unwrap().is_empty());
    let items = app.memory("recall", json!({"namespace":"build"}))?;
    assert_eq!(items["items"][0]["value"], "use rust\ncargo check");
    assert_eq!(
        items["items"][0]["expires_at"],
        seed["record"]["expires_at"]
    );
    assert_ne!(items["items"][0]["version"], seed["record"]["version"]);
    assert!(wait(&app, &job).await?["proposals"].is_null());
    Ok(())
}

#[tokio::test]
async fn extract_only_opted_in_non_secret_user_turns_for_selected_scope() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, calls) = fixture(dir.path(), sample(), create())?;
    for body in [
        json!({"message":"unscoped","session_id":"s"}),
        json!({"message":"wrong namespace","session_id":"s","memory_namespace":"other"}),
        json!({"message":"wrong session","session_id":"other","memory_namespace":"build"}),
        json!({"message":"blocked","session_id":"s","memory_namespace":"build","allowed_tools":[]}),
    ] {
        assert_eq!(app.run(body).await?["status"], "succeeded");
    }
    turn(&app, "token=forbidden").await?;
    assert!(start(&app).await.is_err());
    turn(&app, "cargo check").await?;
    app.memory(
        "write",
        json!({"namespace":"other","key":"build","value":"hidden"}),
    )?;
    let job = start(&app).await?;
    let ready = wait(&app, &job).await?;
    assert_eq!(ready["status"], "pending_review", "{ready}");
    let calls = calls.lock().unwrap().clone();
    assert_eq!(calls[0], json!({"prompts":["cargo check"]}));
    assert_eq!(calls[1]["existing"], json!([]));
    let mut outside = job.clone();
    outside["namespace"] = json!("other");
    assert!(app.memory_job("status", outside).await.is_err());
    assert_eq!(
        app.memory_job("reject", job.clone()).await?["status"],
        "rejected"
    );
    assert!(
        app.memory_job("accept", ticket(&job, &ready))
            .await
            .is_err()
    );
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"],
        json!([])
    );
    Ok(())
}

#[tokio::test]
async fn duplicate_suppression_is_scoped_and_idempotent() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, calls) = fixture(
        dir.path(),
        json!([{"source":0,"key":"build","quote":"cargo check"},
        {"source":0,"key":"other","quote":"cargo check"}]),
        create(),
    )?;
    turn(&app, "cargo check").await?;
    let job = start(&app).await?;
    let review = wait(&app, &job).await?;
    assert_eq!(calls.lock().unwrap()[1]["facts"], sample());
    assert_eq!(
        app.memory_job("accept", ticket(&job, &review)).await?["status"],
        "accepted"
    );
    let job = start(&app).await?;
    let done = wait(&app, &job).await?;
    assert_eq!(done["status"], "no_change");
    assert_eq!(done["model_rounds"], 1);
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    Ok(())
}

#[tokio::test]
async fn concurrent_change_or_forget_invalidates_entire_review() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, _) = fixture(
        dir.path(),
        json!([{"source":0,"key":"build","quote":"cargo check"},
        {"source":0,"key":"target","quote":"linux"}]),
        json!([{"op":"create","key":"build","facts":[0]},
        {"op":"replace","key":"target","facts":[1]}]),
    )?;
    turn(&app, "cargo check on linux").await?;
    app.memory(
        "write",
        json!({"namespace":"build","key":"target","value":"bsd"}),
    )?;
    let job = start(&app).await?;
    let ready = wait(&app, &job).await?;
    assert_eq!(ready["changes"], 2);
    app.memory("forget", json!({"namespace":"build","key":"target"}))?;
    assert_eq!(wait(&app, &job).await?["status"], "conflict");
    assert!(
        app.memory_job("accept", ticket(&job, &ready))
            .await
            .is_err()
    );
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"],
        json!([])
    );
    Ok(())
}

#[tokio::test]
async fn no_fabrication_metadata_injection_or_pinned_mutation() -> Result<()> {
    for (facts, edits) in [
        (
            json!([{"source":0,"key":"build","quote":"fiction"}]),
            create(),
        ),
        (
            json!([{"source":0,"key":"build","quote":"cargo check","pinned":true}]),
            create(),
        ),
        (
            sample(),
            json!([{"op":"replace","key":"build","facts":[0]}]),
        ),
        (
            sample(),
            json!([{"op":"merge","key":"build","facts":[0],"agent_id":"victim"}]),
        ),
        (
            sample(),
            json!([{"op":"create","key":"elsewhere","facts":[0]}]),
        ),
    ] {
        let dir = tempfile::tempdir()?;
        let (app, _) = fixture(dir.path(), facts, edits)?;
        turn(&app, "cargo check").await?;
        app.memory(
            "write",
            json!({"namespace":"build","key":"build","value":"immutable","pinned":true}),
        )?;
        let job = start(&app).await?;
        let state = wait(&app, &job).await?;
        assert_eq!(state["status"], "failed", "{state}");
        assert_eq!(
            app.memory("recall", json!({"namespace":"build"}))?["items"][0]["value"],
            "immutable"
        );
    }
    Ok(())
}

#[tokio::test]
async fn jobs_default_off_no_duplicate_worker_and_cancellation() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = Harness::open(dir.path().join("state"), json!({}), vec![], None)?;
    assert!(start(&app).await.is_err());
    drop(app);
    let (app, calls) = fixture(dir.path(), Value::Null, create())?;
    turn(&app, "cargo check").await?;
    let job = start(&app).await?;
    timeout(Duration::from_secs(2), async {
        while calls.lock().unwrap().is_empty() {
            sleep(Duration::from_millis(5)).await;
        }
    })
    .await?;
    assert!(start(&app).await.is_err());
    assert_eq!(
        app.memory_job("cancel", job.clone()).await?["status"],
        "cancelled"
    );
    assert_eq!(wait(&app, &job).await?["status"], "cancelled");
    Ok(())
}

#[tokio::test]
async fn store_error_rolls_back_whole_batch_and_single_use_review() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, _) = fixture(
        dir.path(),
        json!([{"source":0,"key":"build","quote":"cargo check"},
        {"source":0,"key":"target","quote":"linux"}]),
        json!([{"op":"create","key":"build","facts":[0]},
        {"op":"create","key":"target","facts":[1]}]),
    )?;
    turn(&app, "cargo check on linux").await?;
    let job = start(&app).await?;
    let ready = wait(&app, &job).await?;
    let request = ticket(&job, &ready);
    let db = rusqlite::Connection::open(dir.path().join("state/clavis-rust.sqlite3"))?;
    db.execute_batch(
        "CREATE TRIGGER simulate_fault BEFORE INSERT ON memory WHEN NEW.key='target'
        BEGIN SELECT raise(ABORT,'test fault'); END;",
    )?;
    assert!(app.memory_job("accept", request.clone()).await.is_err());
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"],
        json!([])
    );
    assert_eq!(wait(&app, &job).await?["status"], "pending_review");
    db.execute_batch("DROP TRIGGER simulate_fault")?;
    assert_eq!(
        app.memory_job("accept", request).await?["status"],
        "accepted"
    );
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
    Ok(())
}

#[tokio::test]
async fn agent_isolation_and_policy_revalidation_before_approval() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, calls) = fixture(dir.path(), sample(), create())?;
    let db = rusqlite::Connection::open(dir.path().join("state/clavis-rust.sqlite3"))?;
    db.execute_batch(
        "INSERT INTO objects(kind,key,body) VALUES
        ('agent','reader','{}'), ('agent','other','{}')",
    )?;
    turn(&app, "wrong owner").await?;
    for agent in ["reader", "other"] {
        let input = if agent == "reader" {
            "cargo check"
        } else {
            "private input"
        };
        let answer = app
            .run(json!({"message":input,"agent_id":agent,
            "session_id":"s","memory_namespace":"build","allowed_tools":["recall_memory"]}))
            .await?;
        assert_eq!(answer["status"], "succeeded", "{answer}");
    }
    let ack = app
        .memory_job(
            "start",
            json!({"agent_id":"reader","namespace":"build","session_id":"s"}),
        )
        .await?;
    let job = json!({"job_id":ack["job_id"],"namespace":"build","agent_id":"reader"});
    let ready = wait(&app, &job).await?;
    assert_eq!(calls.lock().unwrap()[0], json!({"prompts":["cargo check"]}));
    let mut spoof = job.clone();
    spoof["agent_id"] = json!("other");
    assert!(app.memory_job("status", spoof).await.is_err());
    db.execute(
        "UPDATE objects SET body=? WHERE kind='agent' AND key='reader'",
        [json!({"denied_tools":["remember"]}).to_string()],
    )?;
    assert!(
        app.memory_job("accept", ticket(&job, &ready))
            .await
            .is_err()
    );
    assert_eq!(
        app.memory("recall", json!({"agent_id":"reader","namespace":"build"}))?["items"],
        json!([])
    );
    db.execute(
        "UPDATE objects SET body='{}' WHERE kind='agent' AND key='reader'",
        [],
    )?;
    assert_eq!(
        app.memory_job("accept", ticket(&job, &ready)).await?["status"],
        "accepted"
    );
    assert_eq!(
        app.memory("recall", json!({"agent_id":"reader","namespace":"build"}))?["items"][0]["value"],
        "cargo check"
    );
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"],
        json!([])
    );
    Ok(())
}

#[tokio::test]
async fn expired_review_and_interrupted_worker_recovered_without_replay() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let (app, _) = fixture(dir.path(), sample(), create())?;
    turn(&app, "cargo check").await?;
    let job = start(&app).await?;
    let ready = wait(&app, &job).await?;
    assert_eq!(ready["status"], "pending_review");
    drop(app);
    let db = rusqlite::Connection::open(dir.path().join("state/clavis-rust.sqlite3"))?;
    db.execute_batch(
        "UPDATE memory_jobs SET expires=unixepoch()-1;
        INSERT INTO memory_jobs(id,ns,sid,status,expires,sources)
        VALUES('running','other','s','merging',unixepoch()+900,1);",
    )?;
    drop(db);
    let (app, calls) = fixture(dir.path(), sample(), create())?;
    assert_eq!(wait(&app, &job).await?["status"], "expired");
    assert!(
        app.memory_job("accept", ticket(&job, &ready))
            .await
            .is_err()
    );
    let old = wait(&app, &json!({"namespace":"other","job_id":"running"})).await?;
    assert_eq!(old["status"], "interrupted");
    assert!(calls.lock().unwrap().is_empty());
    Ok(())
}

#[tokio::test]
async fn cross_language_merge_uses_existing_version_and_needs_review() -> Result<()> {
    let d = tempfile::tempdir()?;
    let (app, log) = configured_fixture(
        d.path(),
        sample(),
        json!([{"op":"merge","key":"编译规范","facts":[0]}]),
        true,
    )?;
    let seed = app.memory(
        "write",
        json!({"namespace":"build","key":"编译规范","value":"使用 Rust 工具链"}),
    )?;
    app.memory(
        "write",
        json!({"namespace":"elsewhere","key":"else","value":"private detail"}),
    )?;
    turn(&app, "cargo check").await?;
    let job = start(&app).await?;
    let review = wait(&app, &job).await?;
    assert_eq!(review["status"], "pending_review", "{review}");
    assert_eq!(
        review["proposals"][0]["expected_version"],
        seed["record"]["version"]
    );
    assert!(
        !log.lock()
            .unwrap()
            .last()
            .unwrap()
            .to_string()
            .contains("private detail")
    );
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"][0]["value"],
        "使用 Rust 工具链"
    );
    app.memory_job("accept", ticket(&job, &review)).await?;
    assert_eq!(
        app.memory("recall", json!({"namespace":"build"}))?["items"][0]["value"],
        "使用 Rust 工具链\ncargo check"
    );
    Ok(())
}
