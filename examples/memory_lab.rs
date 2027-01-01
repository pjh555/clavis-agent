//! An offline, disposable memory review. Only the exact known test change
//! is accepted. User-facing hosts should render proposals for a human.
use anyhow::{Context, Result, ensure};
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{sync::Arc, time::Duration};
use tokio::time::{sleep, timeout};

const PROMPT: &str = "项目使用 Rust。构建命令是 cargo build --locked。";
const FACT: &str = "构建命令是 cargo build --locked。";

async fn provider(req: ModelRequest) -> Result<Value> {
    let name = req.functions[0]["function"]["name"]
        .as_str()
        .context("missing tool")?;
    let args = match name {
        "submit_memory_facts" => json!({"facts":[
            {"source":0,"key":"语言","quote":"项目使用 Rust。"},
            {"source":0,"key":"构建","quote":FACT}
        ]}),
        "submit_memory_edits" => {
            let data: Value = serde_json::from_str(
                req.messages[1]["content"]
                    .as_str()
                    .context("missing input")?,
            )?;
            ensure!(
                data["facts"] == json!([{"source":0,"key":"构建","quote":FACT}]),
                "deduplication failed"
            );
            ensure!(
                data["existing"][0]["value"] == "构建工具是 Cargo。",
                "missing prior"
            );
            json!({"edits":[{"op":"merge","key":"构建","facts":[0]}]})
        }
        _ => return Ok(json!({"role":"assistant","content":"已了解。"})),
    };
    Ok(json!({"role":"assistant","content":null,
        "tool_calls":[{"id":"suggestion","type":"function","function":{"name":name,"arguments":args.to_string()}}]}))
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let app = Harness::open(
        dir.path().join("state"),
        json!({"memory":{"consolidation":true},"skills":{"enabled":false}}),
        vec![],
        Some(Arc::new(provider)),
    )?;
    for (key, value) in [("语言", "项目使用 Rust。"), ("构建", "构建工具是 Cargo。")]
    {
        app.memory("write", json!({"namespace":"lab","key":key,"value":value}))?;
    }
    let result=app.run(json!({"message":PROMPT,"session_id":"example","memory_namespace":"lab","allowed_tools":["recall_memory"]})).await?;
    ensure!(result["status"] == "succeeded", "failed turn");
    let ack = app
        .memory_job("start", json!({"namespace":"lab","session_id":"example"}))
        .await?;
    let mut request = json!({"namespace":"lab","job_id":ack["job_id"]});
    let review = timeout(Duration::from_secs(5), async {
        loop {
            let r = app.memory_job("status", request.clone()).await?;
            if r["status"] != "extracting" && r["status"] != "merging" {
                return Ok::<_, anyhow::Error>(r);
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await??;
    let change = &review["proposals"][0];
    let expected = format!("构建工具是 Cargo。\n{FACT}");
    ensure!(
        review["status"] == "pending_review"
            && review["changes"] == 1
            && change["key"] == "构建"
            && change["op"] == "merge"
            && change["previous"] == "构建工具是 Cargo。"
            && change["value"] == expected,
        "unexpected proposal: {review}"
    );
    let lookup = || app.memory("recall", json!({"namespace":"lab","query":"构建"}));
    ensure!(
        lookup()?["items"][0]["value"] == change["previous"],
        "changed before review"
    );
    request["review_id"] = review["review_id"].clone();
    let approved = app.memory_job("accept", request.clone()).await?;
    ensure!(
        approved["status"] == "accepted" && lookup()?["items"][0]["value"] == expected,
        "incorrect commit"
    );
    ensure!(
        app.memory_job("accept", request).await.is_err(),
        "reusable review"
    );
    println!(
        "{}",
        json!({"status":"accepted","scripted":true,"model_rounds":review["model_rounds"],
        "duplicates":1,"changes":review["changes"],"replay_blocked":true,"value":expected})
    );
    Ok(())
}
