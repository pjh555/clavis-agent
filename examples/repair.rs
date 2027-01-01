//! Standalone offline repair drill. The model is scripted. The failed and
//! successful checks run /usr/bin/grep against a real disposable file.
use anyhow::{Context, Result, ensure};
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::sync::Arc;

fn batch(call: &str, steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"id":call,"type":"function",
        "function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]})
}
fn scripted(req: ModelRequest) -> Result<Value> {
    let last = req.messages.last().context("no request")?;
    if last["role"] == "user" {
        return Ok(batch(
            "inspect",
            json!([
                {"id":"read","tool":"read_file","arguments":{"path":"state.txt"}},
                {"id":"check","tool":"run_command","arguments":{"name":"ready"},"depends_on":["read"]}
            ]),
        ));
    }
    let report: Value = serde_json::from_str(last["content"].as_str().context("no receipt")?)?;
    let results = &report["results"];
    if last["tool_call_id"] == "inspect" {
        ensure!(
            report["replan"] == true && results[1]["output"]["exit_code"] == 1,
            "expected a failing check"
        );
        let before = results[0]["output"]["text"]
            .as_str()
            .context("missing file text")?;
        return Ok(batch(
            "repair",
            json!([
                {"id":"patch","tool":"apply_patch","arguments":{"path":"state.txt","old_text":before,"new_text":"ready\n"}},
                {"id":"test","tool":"run_command","arguments":{"name":"ready"},"depends_on":["patch"],"expect":{"/exit_code":0}},
                {"id":"verify","tool":"read_file","arguments":{"path":"state.txt"},"depends_on":["test"],"expect":{"/text":"ready\n"}}
            ]),
        ));
    }
    ensure!(
        report["completed"] == true && results[1]["output"]["exit_code"] == 0,
        "repair not verified"
    );
    Ok(
        json!({"role":"assistant","content":"第一次检查退出码为 1。补丁已写入，复查退出码为 0，文件读回为 ready。"}),
    )
}

pub async fn run_demo() -> Result<Value> {
    let root = tempfile::tempdir()?;
    let path = root.path().join("private");
    let config = json!({"permissions":{"files_read":true,"files_write":true,"commands":true},
        "skills":{"enabled":false},"execution":{"enabled":true,"sandbox":"trusted",
        "commands":{"ready":{"program":"/usr/bin/grep","args":["-Fxq","ready","state.txt"],"check_only":true}}}});
    let app = Harness::open(
        &path,
        config,
        vec![],
        Some(Arc::new(|req: ModelRequest| async move { scripted(req) })),
    )?;
    let file = path.join("files/state.txt");
    std::fs::write(&file, "pending\n")?;
    let mut r=app.run(json!({"planning":true,"message":"检查 state.txt，修正为 ready 后重新测试",
        "allowed_tools":["read_file","apply_patch","run_command"],
        "required_checks":[{"tool":"read_file","arguments":{"path":"state.txt"},"expect":{"/text":"ready\n"}}]
    })).await?;
    // Limit auto-consent to this isolated, deterministic example. Never
    // approve arbitrary model requests in a real application this way.
    for (step, expected) in ["run_command", "apply_patch", "run_command"]
        .iter()
        .enumerate()
    {
        let action = &r["preview"];
        ensure!(
            r["status"] == "waiting_approval" && action["tool"] == *expected,
            "unexpected action {r}"
        );
        let args = &action["arguments"];
        ensure!(
            if *expected == "run_command" {
                args["name"] == "ready"
            } else {
                args["path"] == "state.txt"
            },
            "unexpected target"
        );
        eprintln!("临时示例目录，第 {} 次确认 {expected}", step + 1);
        r = app
            .decide(
                r["task_id"].as_str().context("missing task")?,
                r["approval_id"].as_str().context("missing approval")?,
                true,
                None,
            )
            .await?;
    }
    ensure!(
        r["status"] == "succeeded"
            && r["plan"]["verification"] == "host_confirmed"
            && r["plan"]["replans"] == 1
            && std::fs::read_to_string(file)? == "ready\n",
        "unexpected outcome {r}"
    );
    Ok(r)
}

#[tokio::main]
async fn main() -> Result<()> {
    let r = run_demo().await?;
    println!("{}", serde_json::to_string_pretty(&r)?);
    Ok(())
}
