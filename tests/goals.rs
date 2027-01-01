//! Reproduce the 0.3 false-positive and exercise suspended work end to end.
use anyhow::Result;
use clavis_agent::{
    Harness, Model, ModelRequest, Progress,
    tools::{NativeTool, Risk},
};
use serde_json::{Value, json};
use std::sync::Arc;
use tokio::{
    sync::{Notify, mpsc},
    time::{Duration, timeout},
};

fn answer(reply: &str) -> Value {
    json!({"role":"assistant","content":reply})
}
fn propose(id: &str, steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"id":id,"type":"function","function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]})
}
fn scan() -> Value {
    propose(
        "p1",
        json!([{"id":"scan","tool":"list_files","arguments":{}}]),
    )
}
fn config() -> Value {
    json!({"permissions":{"files_read":true,"files_write":true,"native":true},"skills":{"user":false}})
}
fn verdict(decision: &str, effect: &str, keys: Value) -> Value {
    answer(&json!({"decision":decision,"effect":effect,"evidence":keys,"reason":"compare requested artifact against actual results"}).to_string())
}

#[tokio::test]
async fn a_listing_cannot_prove_a_write_even_if_both_model_calls_claim_it_can() -> Result<()> {
    for review in [
        answer("done"),
        verdict("accept", "mutate", json!(["1:scan"])),
        verdict("accept", "observe", json!(["1:scan"])),
        verdict("accept", "observe", json!(["2:bogus"])),
    ] {
        let dir = tempfile::tempdir()?;
        let model = Arc::new(move |req: ModelRequest| {
            let review = review.clone();
            async move {
                if req.functions.is_empty() {
                    return Ok(review);
                }
                if req.messages.last().unwrap()["role"] == "tool" {
                    req.deltas.send("I created result.txt".into()).await?;
                    Ok(answer("I created result.txt and verified it."))
                } else {
                    Ok(scan())
                }
            }
        });
        let app = Harness::open(dir.path().join("state"), config(), vec![], Some(model))?;
        let (tx, mut rx) = mpsc::channel(64);
        let r=app.submit(json!({"message":"Create result.txt containing hello and verify it","planning":true}))?.execute(Some(tx)).await?;
        assert_eq!(r["status"], "needs_verification", "{r}");
        assert!(!dir.path().join("state/files/result.txt").exists());
        while let Some(event) = rx.recv().await {
            assert!(!matches!(event, Progress::Delta(_)));
        }
        assert!(!r.to_string().contains("I created"));
        assert_eq!(
            app.task(r["task_id"].as_str().unwrap())?["plan"]["verification"],
            r["plan"]["verification"]
        );
    }
    Ok(())
}

#[tokio::test]
async fn missing_evidence_triggers_replanning_approval_and_final_review() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let model = Arc::new(|req: ModelRequest| async move {
        let last = req.messages.last().unwrap();
        if req.functions.is_empty() {
            assert_eq!(req.messages.len(), 2);
            let report: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
            if report["receipts"].as_array().unwrap().len() == 1 {
                return Ok(verdict("revise", "mutate", json!(["1:scan"])));
            }
            assert_eq!(report["receipts"][1]["tool"], "write_file");
            return Ok(verdict("accept", "mutate", json!(["2:write", "2:verify"])));
        }
        if last["role"] == "tool" {
            return Ok(answer("created result.txt"));
        }
        if last["content"].as_str().unwrap().contains("Goal review") {
            return Ok(propose(
                "p2",
                json!([
                    {"id":"write","tool":"write_file","arguments":{"path":"result.txt","content":"hello"}},
                    {"id":"verify","tool":"read_file","arguments":{"path":"result.txt"},"expect":{"/text":"hello"},"depends_on":["write"]}
                ]),
            ));
        }
        Ok(scan())
    });
    let app = Harness::open(dir.path().join("state"), config(), vec![], Some(model))?;
    let r = app
        .run(json!({"message":"Create result.txt containing hello","planning":true}))
        .await?;
    assert_eq!(r["status"], "waiting_approval", "{r}");
    assert!(!dir.path().join("state/files/result.txt").exists());
    let r = app
        .decide(
            r["task_id"].as_str().unwrap(),
            r["approval_id"].as_str().unwrap(),
            true,
            None,
        )
        .await?;
    assert_eq!(r["status"], "succeeded", "{r}");
    assert_eq!(r["plan"]["verification"], "model_reviewed");
    assert_eq!(r["plan"]["replans"], 1);
    assert_eq!(
        std::fs::read_to_string(dir.path().join("state/files/result.txt"))?,
        "hello"
    );
    Ok(())
}

fn delayed(started: Arc<Notify>, finish: Arc<Notify>) -> Result<NativeTool> {
    NativeTool::new(
        "wait_probe",
        "Wait for a probe",
        Risk::Read,
        json!({"type":"object","properties":{}}),
        move |_| {
            let (started, finish) = (started.clone(), finish.clone());
            async move {
                started.notify_one();
                finish.notified().await;
                Ok(json!({"ready":true}))
            }
        },
    )
}

fn partial_model() -> Arc<dyn Model> {
    Arc::new(|req: ModelRequest| async move {
        let last = req.messages.last().unwrap();
        if req.functions.is_empty() {
            let report: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
            assert_eq!(report["goal"], "改为只列目录");
            return Ok(verdict("accept", "observe", json!(["2:list"])));
        }
        if last["role"] == "tool" {
            return Ok(answer("checked"));
        }
        if last["content"] == "改为只列目录" {
            let previous = &req.messages[req.messages.len() - 2];
            assert_eq!(previous["role"], "tool");
            return Ok(propose(
                "second",
                json!([{"id":"list","tool":"list_files","arguments":{}}]),
            ));
        }
        Ok(propose(
            "first",
            json!([
                {"id":"probe","tool":"wait_probe","arguments":{}},
                {"id":"save","tool":"write_file","arguments":{"path":"later.txt","content":"after approval"},"depends_on":["probe"]}
            ]),
        ))
    })
}

#[tokio::test]
async fn steer_during_a_tool_discards_unsent_write_before_approval() -> Result<()> {
    let r = redirect_write(false).await?;
    assert_eq!(r["status"], "succeeded", "{r}");
    Ok(())
}

#[tokio::test]
async fn replacement_does_not_discard_a_required_host_check() -> Result<()> {
    let r = redirect_write(true).await?;
    assert_eq!(r["status"], "needs_input", "{r}");
    assert_eq!(r["plan"]["checks"], json!({"total":1,"passed":0}));
    Ok(())
}

async fn redirect_write(require_read: bool) -> Result<Value> {
    let dir = tempfile::tempdir()?;
    let (started, finish) = (Arc::new(Notify::new()), Arc::new(Notify::new()));
    let app = Harness::open(
        dir.path().join("state"),
        config(),
        vec![delayed(started.clone(), finish.clone())?],
        Some(partial_model()),
    )?;
    let mut request = json!({"message":"创建 later.txt","session_id":"s","planning":true});
    if require_read {
        request["required_checks"] = json!([{"tool":"read_file","arguments":{"path":"later.txt"},"expect":{"/text":"after approval"}}]);
    }
    let run = app.submit(request)?;
    let id = run.task_id().to_owned();
    let (r, ()) = timeout(Duration::from_secs(3), async {
        tokio::join!(run.execute(None), async {
            started.notified().await;
            assert!(app.steer("s", "unrelated", "no").is_err());
            app.steer("s", &id, "改为只列目录").unwrap();
            finish.notify_one();
        })
    })
    .await?;
    let r = r?;
    assert_eq!(r["plan"]["steps"][1]["state"], "skipped");
    assert!(app.pending()?.is_empty());
    assert!(!dir.path().join("state/files/later.txt").exists());
    Ok(r)
}

#[tokio::test]
async fn paused_goal_survives_restart_without_replaying_probe_or_granting_write() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("state");
    let (started, finish) = (Arc::new(Notify::new()), Arc::new(Notify::new()));
    let app = Harness::open(
        &path,
        config(),
        vec![delayed(started.clone(), finish.clone())?],
        Some(partial_model()),
    )?;
    let run = app.submit(json!({"message":"check probe","session_id":"s","planning":true}))?;
    let id = run.task_id().to_owned();
    let (r, ()) = timeout(Duration::from_secs(3), async {
        tokio::join!(run.execute(None), async {
            started.notified().await;
            assert!(app.pause("wrong", &id).is_err());
            app.pause("s", &id).unwrap();
            finish.notify_one();
        })
    })
    .await?;
    assert_eq!(r?["status"], "paused");
    assert!(
        app.submit(json!({"session_id":"s","name":"list_files"}))
            .is_err()
    );
    drop(app);
    let app = Harness::open(&path, config(), vec![], Some(partial_model()))?;
    assert_eq!(app.task(&id)?["plan"]["steps"][1]["state"], "pending");
    assert!(app.resume("wrong", &id, None).await.is_err());
    let r = app.resume("s", &id, None).await?;
    assert_eq!(r["status"], "waiting_approval", "{r}");
    assert!(app.resume("s", &id, None).await.is_err());
    assert_eq!(app.task(&id)?["operations"].as_array().unwrap().len(), 1);
    assert!(!path.join("files/later.txt").exists());
    app.decide(&id, r["approval_id"].as_str().unwrap(), false, None)
        .await?;
    Ok(())
}

#[tokio::test]
async fn discovery_limits_model_schema_count_and_never_expands_permissions() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let mut tools = vec![];
    for i in 0..55 {
        tools.push(NativeTool::new(
            format!("sensor_{i}"),
            format!("Read sensor {i}"),
            Risk::Read,
            json!({"type":"object","properties":{}}),
            move |_| async move { Ok(json!({"value":i})) },
        )?);
    }
    let model = Arc::new(|req: ModelRequest| async move {
        assert_eq!(req.functions.len(), 32);
        let contains = |name: &str| req.functions.iter().any(|t| t["function"]["name"] == name);
        assert!(!contains("sensor_53"));
        let last = req.messages.last().unwrap();
        let (id, name, args) = match last["tool_call_id"].as_str() {
            None => {
                assert!(contains("search_tools") && !contains("sensor_54"));
                ("search", "search_tools", json!({"query":"sensor_54"}))
            }
            Some("search") => {
                assert!(contains("sensor_54"));
                ("read", "sensor_54", json!({}))
            }
            Some("read") => {
                assert!(last["content"].as_str().unwrap().contains("54"));
                return Ok(answer("sensor reached"));
            }
            _ => unreachable!(),
        };
        Ok(
            json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":id,"function":{"name":name,"arguments":args.to_string()}}]}),
        )
    });
    let app = Harness::open(dir.path().join("state"), config(), tools, Some(model))?;
    let r = app
        .run(json!({"message":"Check the last sensor","denied_tools":["sensor_53"]}))
        .await?;
    assert_eq!(r["reply"], "sensor reached");
    let r=app.run(json!({"name":"search_tools","arguments":{"query":"sensor_53"},"denied_tools":["sensor_53"]})).await?;
    assert_eq!(r["output"]["total"], 0);
    Ok(())
}

#[tokio::test]
async fn an_unrelated_write_cannot_satisfy_a_named_file_goal() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let model = Arc::new(|req: ModelRequest| async move {
        if req.functions.is_empty() {
            return Ok(verdict("accept", "mutate", json!(["1:other"])));
        }
        if req.messages.last().unwrap()["role"] == "tool" {
            return Ok(answer("created result.txt"));
        }
        Ok(propose(
            "p1",
            json!([{"id":"other","tool":"write_file","arguments":{"path":"other.txt","content":"hello"}}]),
        ))
    });
    let app = Harness::open(dir.path().join("state"), config(), vec![], Some(model))?;
    let r = app
        .run(json!({"message":"创建 result.txt，内容为 hello","planning":true}))
        .await?;
    let r = app
        .decide(
            r["task_id"].as_str().unwrap(),
            r["approval_id"].as_str().unwrap(),
            true,
            None,
        )
        .await?;
    assert_eq!(r["status"], "needs_verification", "{r}");
    assert_eq!(r["plan"]["verification"], "missing_evidence");
    assert!(!dir.path().join("state/files/result.txt").exists());
    Ok(())
}
