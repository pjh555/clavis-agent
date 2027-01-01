use anyhow::Result;
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::sync::Arc;
use tokio::sync::Notify;

fn reply(indices: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"id":"choice","type":"function",
        "function":{"name":"select_memories","arguments":json!({"indices":indices}).to_string()}}]})
}
fn query() -> Value {
    json!({"namespace":"work","agent_id":"", "query":"How do I compile this project?"})
}
fn add(app: &Harness) -> Result<()> {
    app.memory(
        "write",
        json!({"namespace":"work","key":"构建","value":"使用 cargo build"}),
    )?;
    Ok(())
}

#[tokio::test]
async fn scoped_semantic_rerank_can_select_an_entry_without_shared_terms() -> Result<()> {
    let root = tempfile::tempdir()?;
    let app = Harness::open(
        root.path().join("state"),
        json!({"memory":{"semantic_search":true}}),
        vec![],
        Some(Arc::new(|r: ModelRequest| async move {
            assert_eq!(r.functions.len(), 1);
            assert_eq!(r.functions[0]["function"]["name"], "select_memories");
            let payload: Value = serde_json::from_str(r.messages[1]["content"].as_str().unwrap())?;
            assert_eq!(payload["candidates"].as_array().unwrap().len(), 2);
            assert!(!payload.to_string().contains("hidden"));
            assert!(!payload.to_string().contains("version"));
            let index = payload["candidates"]
                .as_array()
                .unwrap()
                .iter()
                .position(|v| v["key"] == "构建")
                .unwrap();
            Ok(reply(json!([index])))
        })),
    )?;
    add(&app)?;
    for row in [
        json!({"namespace":"work","key":"note","value":"unrelated"}),
        json!({"namespace":"other","key":"answer","value":"hidden"}),
        json!({"namespace":"work","agent_id":"another","key":"answer","value":"hidden"}),
        json!({"namespace":"work","key":"large","value":"hidden".repeat(1200)}),
    ] {
        app.memory("write", row)?;
    }
    assert_eq!(app.memory("recall", query())?["items"], json!([]));
    let result = app.semantic_memory(query()).await?;
    assert_eq!(result["items"][0]["value"], "使用 cargo build");
    assert_eq!(result["model_rounds"], 1);
    Ok(())
}

#[tokio::test]
async fn explicit_access_only_no_foreign_values_duplicate_indices_or_scope_override() -> Result<()>
{
    let root = tempfile::tempdir()?;
    for cfg in [
        json!({}),
        json!({"memory":{"semantic_search":true},"permissions":{"memory":false}}),
    ] {
        let app = Harness::open(
            root.path().join(clavis_agent::id()),
            cfg,
            vec![],
            Some(Arc::new(|_: ModelRequest| async move {
                panic!("unexpected inference")
            })),
        )?;
        add(&app)?;
        assert!(app.semantic_memory(query()).await.is_err());
    }
    for indices in [
        json!([5]),
        json!([-1]),
        json!([0, 0]),
        json!(["value"]),
        json!([{"key":"new"}]),
    ] {
        let app = Harness::open(
            root.path().join(clavis_agent::id()),
            json!({"memory":{"semantic_search":true}}),
            vec![],
            Some(Arc::new(move |_: ModelRequest| {
                let data = indices.clone();
                async move { Ok(reply(data)) }
            })),
        )?;
        assert_eq!(app.semantic_memory(query()).await?["model_rounds"], 0);
        add(&app)?;
        assert!(app.semantic_memory(query()).await.is_err());
        assert!(app.semantic_memory(json!({"query":"text"})).await.is_err());
        assert!(
            app.semantic_memory(json!({"query":"text","namespace":"work","limit":99}))
                .await
                .is_err()
        );
        assert_eq!(
            app.memory("recall", json!({"namespace":"work"}))?["items"]
                .as_array()
                .unwrap()
                .len(),
            1
        );
    }
    Ok(())
}

#[tokio::test]
async fn forgotten_record_cannot_return_after_inference() -> Result<()> {
    let root = tempfile::tempdir()?;
    let start = Arc::new(Notify::new());
    let stop = Arc::new(Notify::new());
    let (s, t) = (start.clone(), stop.clone());
    let app = Harness::open(
        root.path().join("state"),
        json!({"memory":{"semantic_search":true}}),
        vec![],
        Some(Arc::new(move |_: ModelRequest| {
            let (s, t) = (s.clone(), t.clone());
            async move {
                s.notify_one();
                t.notified().await;
                Ok(reply(json!([0])))
            }
        })),
    )?;
    add(&app)?;
    let change = async {
        start.notified().await;
        app.memory("forget", json!({"namespace":"work","key":"构建"}))
            .unwrap();
        stop.notify_one();
    };
    let (reply, ()) = tokio::time::timeout(std::time::Duration::from_secs(3), async {
        tokio::join!(app.semantic_memory(query()), change)
    })
    .await?;
    assert!(reply.is_err());
    Ok(())
}
