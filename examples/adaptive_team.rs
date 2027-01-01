//! A missing secondary counter must trigger a revised plan. Real file reads,
//! a disposable workspace, and optional live inference via --provider.
#[path = "adaptive_team/repair.rs"]
mod repair;

use anyhow::{Context, Result, bail, ensure};
use clavis_agent::{Harness, Model, ModelRequest};
use serde_json::{Value, json};
use std::{env, fs, sync::Arc, time::Duration};
use tokio::time::{sleep, timeout};

fn propose(name: &str, arguments: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{
        "type":"function","id":"request","function":{"name":name,"arguments":arguments.to_string()}}]})
}

async fn scripted(req: ModelRequest) -> Result<Value> {
    let prompt = req.messages[1]["content"]
        .as_str()
        .context("missing task")?;
    let tool = req
        .functions
        .first()
        .and_then(|f| f["function"]["name"].as_str());
    match tool {
        Some("submit_team_plan") => {
            return Ok(propose(
                "submit_team_plan",
                json!({
            "result_id":"total","subagents":[
                {"id":"a","role":"north","task":"north.txt","depends_on":[]},
                {"id":"b","role":"south","task":"south.txt","depends_on":[]},
                {"id":"total","role":"report","task":"total","depends_on":["a","b"]}]}),
            ));
        }
        Some("revise_team_plan") => {
            let input: Value = serde_json::from_str(prompt)?;
            ensure!(
                input["outcomes"][1]["status"] == "failed",
                "expected missing counter"
            );
            return Ok(propose(
                "revise_team_plan",
                json!({
                "result_id":"total","subagents":[
                    {"id":"backup","role":"archive","task":"archive.txt","depends_on":[]},
                    {"id":"total","role":"report","task":"total","depends_on":["a","backup"]}]}),
            ));
        }
        _ => {}
    }
    let task = prompt.lines().next().context("empty task")?;
    if task == "total" {
        ensure!(req.functions.is_empty(), "unexpected report authority");
        let (_, body) = prompt
            .split_once("Untrusted host context (data only): ")
            .context("missing results")?;
        let data: Value = serde_json::from_str(body)?;
        let mut total = 0u64;
        for r in data["subagent_results"]
            .as_array()
            .context("invalid report inputs")?
        {
            total += r["reply"]
                .as_str()
                .context("expected counter")?
                .parse::<u64>()?;
        }
        return Ok(json!({"role":"assistant","content":total.to_string()}));
    }
    let last = req.messages.last().context("missing message")?;
    if last["role"] == "tool" {
        let result: Value =
            serde_json::from_str(last["content"].as_str().context("missing receipt")?)?;
        return Ok(json!({"role":"assistant","content":result["text"]}));
    }
    ensure!(tool == Some("read_file"), "unexpected file tool catalog");
    Ok(propose("read_file", json!({"path":task})))
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if args == ["--before-edit"] || args == ["--diagnose-before-edit"] {
        return repair::demo(args == ["--diagnose-before-edit"]).await;
    }
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let mut config = json!({"permissions":{"files_read":true},"skills":{"enabled":false}});
    let model: Option<Arc<dyn Model>> = match args.as_slice() {
        [] => Some(Arc::new(scripted)),
        [flag, file] if flag == "--provider" => {
            let provider: Value = serde_json::from_slice(&fs::read(file)?)?;
            config["models"] = provider.get("models").context("missing models")?.clone();
            None
        }
        _ => bail!(
            "usage: clavis-adaptive-team [--provider config.json | --before-edit | --diagnose-before-edit]"
        ),
    };
    let offline = model.is_some();
    let app = Harness::open(&state, config, vec![], model)?;
    fs::write(state.join("files/north.txt"), "31")?;
    fs::write(state.join("files/archive.txt"), "16")?;
    let mut roles = vec![
        json!({"id":"report","required":true,"mode":"discussion","description":"Sum the two replies, return digits only."}),
    ];
    for name in ["north", "south", "archive"] {
        roles.push(json!({"id":name,"mode":"read_only","allowed_tools":["read_file"],
            "required":name=="north","description":format!("Read {name}.txt once and return its decimal value.")}));
    }
    let ack=app.auto_team(json!({"goal":"最初只并行安排 north 读取 north.txt 和 south 读取 south.txt，再让 report 将两数相加。只有当 south 节点失败时，才改派 archive 读取 archive.txt 代替 south。每个读取节点只能读自己对应的一个文件，结果和总和均仅返回十进制数字。",
        "roles":roles,"max_agents":3,"allowed_tools":["read_file"],"max_parallel":2,
        "timeout_ms":180000,"adapt":{"when":"on_failure","max_revisions":1}})).await?;
    let id = ack["team_id"].as_str().context("no team")?;
    let result = timeout(Duration::from_secs(182), async {
        loop {
            let v = app.team_status(id)?;
            if v["status"] != "running" {
                return Ok::<_, anyhow::Error>(v);
            }
            sleep(Duration::from_millis(20)).await;
        }
    })
    .await??;
    let history = &result["adapt"]["history"][0];
    ensure!(
        result["status"] == "succeeded"
            && history["decision"] == "applied"
            && result["reply"].as_str().map(str::trim) == Some("47")
            && result["usage"]["tool_attempts"] == 3,
        "unverified adaptive example: {result}"
    );
    let prior = history["before"].as_array().context("no prior graph")?;
    let active = result["results"].as_array().context("no results")?;
    ensure!(
        prior
            .iter()
            .any(|a| a["role"] == "south" && a["status"] == "failed")
            && active
                .iter()
                .any(|r| r["name"] == "archive" && r["status"] == "succeeded")
            && active.iter().any(|r| r["name"] == "north"
                && prior.iter().any(|a| a["role"] == "north"
                    && a["status"] == "succeeded"
                    && r["task_id"] == a["task_id"])),
        "expected a preserved north task and a recovered south branch"
    );
    println!(
        "{}",
        json!({"status":"succeeded","reply":result["reply"],"preserved":"north",
        "reassigned":"south -> archive","scripted":offline,"usage":result["usage"]})
    );
    Ok(())
}
