//! Offline replay with *no* mutable state in the scripted model. The next
//! filename is discovered from a real read_file result after each reopen.
use anyhow::{Context, Result, ensure};
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{fs, path::Path, sync::Arc};

async fn follow(request: ModelRequest) -> Result<Value> {
    let last = request.messages.last().context("missing messages")?;
    let name = if last["role"] == "tool" {
        let result: Value =
            serde_json::from_str(last["content"].as_str().context("missing report")?)?;
        let next = result["results"][0]["output"]["text"]
            .as_str()
            .context("missing file")?;
        if next == "done" {
            ensure!(result["completed"] == true, "final check did not pass");
            return Ok(
                json!({"role":"assistant","content":"已沿文件中的路径读到终点，最后一项为 done。"}),
            );
        }
        next.to_string()
    } else {
        "node-01.txt".to_string()
    };
    let batch = json!({"steps":[{"id":"follow","tool":"read_file","arguments":{"path":name}}]});
    Ok(json!({"role":"assistant","content":null,"tool_calls":[
        {"id":format!("read-{name}"),"type":"function","function":{"name":"submit_plan","arguments":batch.to_string()}}
    ]}))
}

fn open(path: &Path) -> Result<Harness> {
    Harness::open(
        path,
        json!({
            "permissions":{"files_read":true},"harness":{"max_rounds":40,"max_steps":40},
            "skills":{"enabled":false},"context":{"max_bytes":8192}
        }),
        vec![],
        Some(Arc::new(follow)),
    )
}

#[tokio::main]
async fn main() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let mut app = open(&tmp.path().join("state"))?;
    let root = tmp.path().join("state/files");
    for i in 1..32 {
        fs::write(
            root.join(format!("node-{i:02}.txt")),
            format!("node-{:02}.txt", i + 1),
        )?;
    }
    fs::write(root.join("node-32.txt"), "done")?;
    let mut state=app.run(json!({
        "session_id":"demo","planning":true,"durable":true,"yield_after_steps":8,
        "message":"从 node-01.txt 开始，按文件内容继续读取，直到找到 done。",
        "allowed_tools":["read_file"],
        "required_checks":[{"tool":"read_file","arguments":{"path":"node-32.txt"},"expect":{"/text":"done"}}]
    })).await?;
    let task = state["task_id"].as_str().context("no task")?.to_owned();
    let mut checkpoints = Vec::new();
    for n in [8, 16, 24] {
        ensure!(
            state["status"] == "paused" && state["pause_reason"] == "slice",
            "unexpected turn: {state}"
        );
        drop(app);
        app = open(&tmp.path().join("state"))?;
        let saved = app.task(&task)?["recovery"].clone();
        ensure!(
            saved["resumable"] == true && saved["tool_attempts"] == n,
            "wrong checkpoint"
        );
        checkpoints.push(n);
        state = app.resume("demo", &task, None).await?;
    }
    ensure!(
        state["status"] == "succeeded" && state["usage"]["tool_attempts"] == 32,
        "unexpected result: {state}"
    );
    println!(
        "{}",
        serde_json::to_string_pretty(&json!({
            "task_id":task,"status":state["status"],"reopened_after":checkpoints,
            "verification":state["plan"]["verification"],"usage":state["usage"],"reply":state["reply"]
        }))?
    );
    Ok(())
}
