//! Two independently approved editors, then a read-only reviewer. Scripted
//! inference, real checks and file I/O in a disposable private workspace.
use anyhow::{Context, Result, ensure};
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{fs, sync::Arc, time::Duration};
use tokio::time::{sleep, timeout};

const PATHS: [&str; 2] = ["a.txt", "b.txt"];
const TOOLS: [&str; 3] = ["read_file", "preview_patch_set", "apply_patch_set"];

fn edits(path: &str) -> Value {
    json!([{"path":path,"old_text":"before","new_text":"after"}])
}
fn check(path: &str) -> Value {
    json!({"tool":"read_file","arguments":{"path":path},"expect":{"/text":"after"}})
}
fn editor(path: &str) -> Value {
    json!({"id":path,"task":path,"mode":"edit","allowed_tools":TOOLS,
        "allowed_write_paths":[path],"required_checks":[check(path)]})
}
fn plan(id: &str, steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":id,
        "function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]})
}

async fn scripted(req: ModelRequest) -> Result<Value> {
    let path = req.messages[1]["content"]
        .as_str()
        .and_then(|s| s.lines().next())
        .context("no role")?;
    let last = req.messages.last().context("no input")?;
    if last["role"] == "user" {
        if path == "review" {
            return Ok(plan(
                "review",
                json!(PATHS.map(|name| json!({
                    "id":name,"tool":"read_file","arguments":{"path":name}
                }))),
            ));
        }
        ensure!(PATHS.contains(&path), "unknown editor");
        return Ok(plan(
            "preview",
            json!([{"id":"preview","tool":"preview_patch_set","arguments":{"edits":edits(path)}}]),
        ));
    }
    let receipt: Value =
        serde_json::from_str(last["content"].as_str().context("missing receipt")?)?;
    if last["tool_call_id"] == "preview" {
        let base = receipt["results"][0]["output"]["base"]
            .as_str()
            .context("preview failed")?;
        return Ok(plan(
            "commit",
            json!([
                {"id":"write","tool":"apply_patch_set","arguments":{"base":base,"edits":edits(path)}},
                {"id":"check","tool":"read_file","arguments":{"path":path},"depends_on":["write"]}
            ]),
        ));
    }
    ensure!(receipt["completed"] == true, "host checks failed");
    Ok(json!({"role":"assistant","content":format!("{path} verified")}))
}

async fn supervise(app: &Harness, team: &str) -> Result<Value> {
    // No blanket approvals. Wait for both editors and check the full payload
    // against a fresh host-computed preview for that exact fixture and task.
    let mut approvals = 0;
    loop {
        let state = app.team_status(team)?;
        let nodes = &state["results"];
        if state["status"] != "running" {
            ensure!(
                state["status"] == "succeeded" && approvals == 2,
                "team failed: {state}"
            );
            for node in nodes.as_array().context("missing nodes")? {
                let task = node["task_id"].as_str().context("missing task")?;
                ensure!(
                    app.task(task)?["plan"]["verification"] == "host_confirmed",
                    "not confirmed"
                );
            }
            return Ok(
                json!({"status":state["status"],"approvals":approvals,"paths":PATHS,
                "verification":"host_confirmed","usage":state["usage"]}),
            );
        }
        if approvals == 0 && (0..2).all(|i| nodes[i]["status"] == "waiting_approval") {
            ensure!(nodes[2]["status"] == "pending", "reviewer started too soon");
            let pending = app.pending()?;
            ensure!(pending.len() == 2, "unexpected tickets");
            for (i, path) in PATHS.iter().enumerate() {
                let task = nodes[i]["task_id"].as_str().context("missing task")?;
                let ticket = pending
                    .iter()
                    .find(|t| t["task_id"] == task)
                    .and_then(|t| t["approval_id"].as_str())
                    .context("missing approval")?;
                let preview = app
                    .run(json!({"name":"preview_patch_set","arguments":{"edits":edits(path)}}))
                    .await?;
                let base = preview["output"]["base"]
                    .as_str()
                    .context("unexpected file")?;
                let request = app.patch_review(task, ticket)?;
                ensure!(
                    request["tool"] == "apply_patch_set"
                        && request["arguments"] == json!({"base":base,"edits":edits(path)}),
                    "unexpected patch"
                );
                ensure!(
                    app.approve_background(task, ticket).await?["status"] == "accepted",
                    "not admitted"
                );
                approvals += 1;
            }
        }
        sleep(Duration::from_millis(15)).await;
    }
}

#[tokio::main]
async fn main() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let app = Harness::open(
        &state,
        json!({"permissions":{"files_read":true,"files_write":true},
        "skills":{"enabled":false}}),
        vec![],
        Some(Arc::new(scripted)),
    )?;
    let root = state.join("files");
    for name in PATHS {
        fs::write(root.join(name), "before")?;
    }
    fs::write(root.join("untouched.txt"), "protected")?;
    let ack=app.submit_team(json!({
        "goal":"Replace before with after and verify both files.","max_parallel":2,"timeout_ms":10000,
        "allowed_tools":TOOLS,"allowed_write_paths":PATHS,"result_id":"review",
        "subagents":[editor(PATHS[0]),editor(PATHS[1]),{
            "id":"review","task":"review","depends_on":PATHS,"mode":"read_only","planning":true,
            "allowed_tools":["read_file"],"required_checks":PATHS.map(check)
        }]
    })).await?;
    let team = ack["team_id"].as_str().context("submission failed")?;
    let mut result = timeout(Duration::from_secs(12), supervise(&app, team)).await??;
    for name in PATHS {
        ensure!(
            fs::read_to_string(root.join(name))? == "after",
            "wrong file"
        );
    }
    ensure!(
        fs::read_to_string(root.join("untouched.txt"))? == "protected",
        "unrelated file modified"
    );
    result["untouched"] = json!(true);
    println!("{result}");
    Ok(())
}
