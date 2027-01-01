//! Offline example. Substitute your inference client for the scripted model.
//! cargo run --locked --example embedded
use anyhow::{Result, ensure};
use clavis_agent::{
    Harness, ModelRequest,
    tools::{NativeTool, Risk},
};
use serde_json::{Value, json};
use std::sync::Arc;
#[tokio::main]
async fn main() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let tool = NativeTool::new(
        "queue_status",
        "Inspect the host job queue",
        Risk::Read,
        json!({"type":"object","properties":{},"additionalProperties":false}),
        |_| async { Ok(json!({"pending":0})) },
    )?;
    let model = Arc::new(|req: ModelRequest| async move {
        let last = req.messages.last().unwrap();
        if last["role"] == "tool" {
            let result: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
            ensure!(result["completed"] == true, "goal not yet verified");
            let pending = &result["results"][0]["output"]["pending"];
            Ok(json!({"role":"assistant","content":format!("当前排队任务数为 {pending}。")}))
        } else {
            let batch = json!({"steps":[{"id":"inspect","tool":"queue_status","arguments":{}}]});
            Ok(json!({"role":"assistant","content":null,"tool_calls":[{
                "type":"function","id":"p1","function":{"name":"submit_plan","arguments":batch.to_string()}
            }]}))
        }
    });
    let app = Harness::open(
        dir.path().join("state"),
        json!({"permissions":{"native":true}}),
        vec![tool],
        Some(model),
    )?;
    let result = app
        .run(json!({
            "message":"确认队列里没有待处理的任务","planning":true,"allowed_tools":["queue_status"],
            "required_checks":[{"tool":"queue_status","arguments":{},"expect":{"/pending":0}}]
        }))
        .await?;
    println!("{}", serde_json::to_string_pretty(&result)?);
    ensure!(result["status"] == "succeeded", "example failed");
    Ok(())
}
