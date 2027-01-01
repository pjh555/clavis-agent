use anyhow::Result;
use axum::{Json, Router, routing::post};
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::sync::{Arc, Mutex};
use tokio::sync::Notify;

fn insert(app: &Harness, key: &str, value: &str) -> Result<()> {
    assert_eq!(
        app.memory(
            "write",
            json!({"namespace":"work","key":key,"value":value,"overwrite":true})
        )?["ok"],
        true
    );
    Ok(())
}
fn req() -> Value {
    json!({"namespace":"work"})
}
fn question() -> Value {
    json!({"namespace":"work","query":"How do I compile this?"})
}

#[tokio::test]
async fn local_incremental_restart_expiry_and_namespace_invalidation() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let open = || {
        Harness::open(
            dir.path().join("state"),
            json!({"memory":{"vector":{"enabled":true}}}),
            vec![],
            None,
        )
    };
    let app = open()?;
    for v in [
        json!({"agent_id":"another","namespace":"work","key":"rust","value":"hidden"}),
        json!({"namespace":"other","key":"rust","value":"private"}),
        json!({"namespace":"work","key":"past","value":"rust","expires_at":1}),
    ] {
        app.memory("write", v)?;
    }
    insert(&app, "build", "Rust 编译工具 Cargo")?;
    insert(&app, "theme", "配色")?;
    let q = json!({"namespace":"work","query":"编译工具"});
    assert_eq!(
        app.vector_memory("vector", q.clone()).await?["encoded"],
        false
    );
    let one = app
        .vector_memory("index", json!({"namespace":"work","batch_size":1}))
        .await?;
    assert_eq!(one["indexed"], 1);
    assert_eq!(one["more"], true);
    let two = app.vector_memory("index", req()).await?;
    assert_eq!(two["indexed"], 1);
    assert_eq!(two["more"], false);
    assert_eq!(app.vector_memory("index", req()).await?["indexed"], 0);
    drop(app);
    let app = open()?;
    let hits = app.vector_memory("vector", q.clone()).await?;
    assert_eq!(hits["items"].as_array().unwrap().len(), 1);
    assert_eq!(hits["items"][0]["key"], "build");
    assert!(hits["items"][0]["cosine"].as_f64().unwrap() >= 0.15);
    insert(&app, "build", "replace")?;
    assert_eq!(
        app.vector_memory("vector", q.clone()).await?["items"],
        json!([])
    );
    assert_eq!(app.vector_memory("index", req()).await?["indexed"], 1);
    app.memory("forget", json!({"namespace":"work","key":"build"}))?;
    assert!(app.memory("unindex", json!({})).is_err());
    assert_eq!(app.memory("unindex", req())?["removed"], 1);
    assert_eq!(app.memory("recall", req())?["items"][0]["key"], "theme");
    Ok(())
}

async fn server<T: 'static>(handler: impl axum::handler::Handler<T, ()>) -> Result<String> {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let addr = listener.local_addr()?;
    let router = Router::new().route("/v1/embeddings", post(handler));
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    Ok(format!("http://{addr}/v1/embeddings"))
}

fn config(url: &str) -> Value {
    json!({"memory":{"auto_recall":true,"vector":{"enabled":true,"auto_recall":true,"model":"encoder","endpoint":url}}})
}
#[tokio::test]
async fn dense_ranking_after_reordered_response_and_explicit_chat_consent() -> Result<()> {
    let requests = Arc::new(Mutex::new(vec![]));
    let logs = requests.clone();
    let url = server(move |Json(r): Json<Value>| {
        let logs = logs.clone();
        async move {
            assert_eq!(r["model"], "encoder");
            assert!(!r.to_string().contains("hidden"));
            let data: Vec<_> = r["input"]
                .as_array()
                .unwrap()
                .iter()
                .enumerate()
                .rev()
                .map(|(index, s)| {
                    let v = if s.as_str().unwrap().starts_with("theme") {
                        [1, 0]
                    } else {
                        [0, 3]
                    };
                    json!({"index":index,"embedding":v})
                })
                .collect();
            logs.lock().unwrap().push(r);
            Json(json!({"data":data}))
        }
    })
    .await?;
    let dir = tempfile::tempdir()?;
    let app = Harness::open(
        dir.path().join("state"),
        config(&url),
        vec![],
        Some(Arc::new(|r: ModelRequest| async move {
            let s = r.messages.last().unwrap()["content"].as_str().unwrap();
            assert!(!s.contains("hidden") && !s.contains("theme"));
            Ok(json!({"role":"assistant","content":if s.contains("构建指令"){ "yes" }else{"no"}}))
        })),
    )?;
    insert(&app, "build", "构建指令")?;
    insert(&app, "theme", "蓝色")?;
    app.memory(
        "write",
        json!({"namespace":"personal","key":"build","value":"hidden"}),
    )?;
    assert_eq!(app.vector_memory("index", req()).await?["indexed"], 2);
    assert_eq!(app.memory("recall", question())?["items"], json!([]));
    let result = app.vector_memory("vector", question()).await?;
    assert_eq!(result["items"].as_array().unwrap().len(), 1);
    assert_eq!(result["items"][0]["value"], "构建指令");
    let mut run =
        json!({"message":question()["query"],"force_model":true,"allowed_tools":["recall_memory"]});
    assert_eq!(app.run(run.clone()).await?["reply"], "no");
    run["memory_namespace"] = json!("work");
    assert_eq!(app.run(run.clone()).await?["reply"], "yes");
    run["allowed_tools"] = json!([]);
    assert_eq!(app.run(run).await?["reply"], "no");
    let recorded = requests.lock().unwrap();
    assert_eq!(recorded.len(), 3);
    assert_eq!(recorded[1]["input"], json!([question()["query"]]));
    assert_eq!(recorded[2], recorded[1]);
    Ok(())
}

#[tokio::test]
async fn forget_in_flight_rolls_back_entire_index_batch() -> Result<()> {
    index_race(false).await
}
#[tokio::test]
async fn clearing_empty_index_cancels_pending_writeback() -> Result<()> {
    index_race(true).await
}
async fn index_race(clear: bool) -> Result<()> {
    let started = Arc::new(Notify::new());
    let proceed = Arc::new(Notify::new());
    let (signal, wait) = (started.clone(), proceed.clone());
    let url = server(move |Json(_): Json<Value>| {
        let (signal, wait) = (signal.clone(), wait.clone());
        async move {
            signal.notify_one();
            wait.notified().await;
            Json(json!({"data":[{"index":0,"embedding":[1,0]},{"index":1,"embedding":[0,1]}]}))
        }
    })
    .await?;
    let dir = tempfile::tempdir()?;
    let app = Harness::open(dir.path().join("state"), config(&url), vec![], None)?;
    insert(&app, "a", "first")?;
    insert(&app, "z", "last")?;
    let race = async {
        tokio::time::timeout(std::time::Duration::from_secs(5), started.notified()).await?;
        if clear {
            assert_eq!(app.memory("unindex", req())?["removed"], 0);
        } else {
            app.memory("forget", json!({"namespace":"work","key":"z"}))?;
        }
        proceed.notify_one();
        Ok::<_, anyhow::Error>(())
    };
    let (result, update) = tokio::join!(app.vector_memory("index", req()), race);
    update?;
    assert!(result.is_err());
    assert_eq!(app.memory("unindex", req())?["removed"], 0);
    Ok(())
}

#[tokio::test]
async fn refuses_ambiguous_inputs_and_read_denials() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    for cfg in [
        json!({}),
        json!({"permissions":{"memory":false},"memory":{"vector":{"enabled":true}}}),
    ] {
        let app = Harness::open(tmp.path().join("state"), cfg, vec![], None)?;
        assert!(app.vector_memory("index", req()).await.is_err());
        assert!(app.vector_memory("vector", question()).await.is_err());
    }
    for url in [
        "http://example.org/api",
        "https://x/?q=s",
        "https://customer@x/",
        "file:///tmp/model",
    ] {
        assert!(Harness::open(tmp.path().join("state"), config(url), vec![], None).is_err());
    }
    let app = Harness::open(
        tmp.path().join("state"),
        json!({"memory":{"vector":{"enabled":true}}}),
        vec![],
        None,
    )?;
    for b in [
        json!({"query":"test"}),
        json!({"namespace":"work","query":"Bearer invalid"}),
        json!({"namespace":"work","query":"hi","endpoint":"here"}),
    ] {
        assert!(app.vector_memory("vector", b).await.is_err());
    }
    Ok(())
}

#[tokio::test]
async fn steering_cancels_an_embedding_and_uses_the_latest_query() -> Result<()> {
    let started = Arc::new(Notify::new());
    let signal = started.clone();
    let url = server(move |Json(body): Json<Value>| {
        let signal = signal.clone();
        async move {
            let q = body["input"][0].as_str().unwrap();
            if q == "first" {
                signal.notify_one();
                tokio::time::sleep(std::time::Duration::from_secs(5)).await;
            }
            let v = if q == "first\nrevised" || q == "answer\ncorrect" {
                [0, 1]
            } else {
                [1, 0]
            };
            Json(json!({"data":[{"index":0,"embedding":v}]}))
        }
    })
    .await?;
    let tmp = tempfile::tempdir()?;
    let app = Harness::open(
        tmp.path().join("state"),
        config(&url),
        vec![],
        Some(Arc::new(|r: ModelRequest| async move {
            let s = r.messages.last().unwrap()["content"].as_str().unwrap();
            assert!(s.contains("revised") && s.contains("correct"), "{s}");
            Ok(json!({"role":"assistant","content":"ok"}))
        })),
    )?;
    insert(&app, "answer", "correct")?;
    app.vector_memory("index", req()).await?;
    let run=app.submit(json!({"session_id":"s","message":"first","memory_namespace":"work","allowed_tools":["recall_memory"],"force_model":true}))?;
    let task = run.task_id().to_owned();
    let change = async {
        tokio::time::timeout(std::time::Duration::from_secs(5), started.notified()).await?;
        app.steer("s", &task, "revised")
    };
    let (out, changed) = tokio::join!(run.execute(None), change);
    changed?;
    let result = out?;
    assert_eq!(result["reply"], "ok");
    assert_eq!(result["usage"]["model_rounds"], 1);
    Ok(())
}
