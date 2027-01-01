//! Standalone decomposition and fan-in with real read checks. A deterministic
//! provider exercises a repair first. --provider uses a host-supplied model.
use anyhow::{Context, Result, bail, ensure};
use clavis_agent::{Harness, Model, ModelRequest};
use serde_json::{Value, json};
use std::{env, fs, sync::Arc, time::Duration};
use tokio::time::{sleep, timeout};

const COUNTERS: [(&str, &str); 2] = [("north", "17"), ("south", "25")];

fn call(name: &str, args: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"id":"proposal","type":"function",
        "function":{"name":name,"arguments":args.to_string()}}]})
}
async fn scripted(r: ModelRequest) -> Result<Value> {
    let user = r.messages[1]["content"].as_str().context("no prompt")?;
    if r.functions
        .first()
        .is_some_and(|f| f["function"]["name"] == "submit_team_plan")
    {
        let input: Value = serde_json::from_str(user)?;
        let mut graph = json!({"result_id":"total","subagents":[
            {"id":"n","role":"north","task":"north","depends_on":[]},
            {"id":"s","role":"south","task":"south","depends_on":[]},
            {"id":"total","role":"report","task":"total","depends_on":["n","s"]}]});
        if input["validation_error"].is_null() {
            graph["subagents"][0]["depends_on"] = json!(["total"]);
        }
        return Ok(call("submit_team_plan", graph));
    }
    let action = user.lines().next().context("missing task")?;
    if action == "total" {
        ensure!(r.functions.is_empty(), "report unexpectedly received tools");
        let (_, raw) = user
            .split_once("Untrusted host context (data only): ")
            .context("no handoff")?;
        let context: Value = serde_json::from_str(raw)?;
        let mut total = 0u64;
        for item in context["subagent_results"]
            .as_array()
            .context("no counters")?
        {
            total += item["reply"]
                .as_str()
                .context("missing counter")?
                .parse::<u64>()?;
        }
        return Ok(json!({"role":"assistant","content":total.to_string()}));
    }
    let last = r.messages.last().context("missing input")?;
    if last["role"] == "user" {
        return Ok(call(
            "submit_plan",
            json!({"steps":[{"id":"check","tool":"read_file","arguments":{"path":format!("{action}.txt")}}]}),
        ));
    }
    let receipt: Value = serde_json::from_str(last["content"].as_str().context("missing output")?)?;
    ensure!(receipt["completed"] == true, "counter check failed");
    Ok(json!({"role":"assistant","content":receipt["results"][0]["output"]["text"]}))
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let mut config = json!({"permissions":{"files_read":true},"skills":{"enabled":false}});
    let args: Vec<_> = env::args().skip(1).collect();
    let model: Option<Arc<dyn Model>> = match args.as_slice() {
        [] => Some(Arc::new(scripted)),
        [flag, file] if flag == "--provider" => {
            let provider: Value = serde_json::from_slice(&fs::read(file)?)?;
            config["models"] = provider
                .get("models")
                .context("missing models configuration")?
                .clone();
            None
        }
        _ => bail!("usage: clavis-auto-team [--provider config.json]"),
    };
    let embedded = model.is_some();
    let app = Harness::open(&state, config, vec![], model)?;
    let mut roles = vec![json!({"id":"report","mode":"discussion","required":true,
        "description":"Sum the two results. Return only the final decimal number."})];
    for (name, expected) in COUNTERS {
        let file = format!("{name}.txt");
        fs::write(state.join("files").join(&file), expected)?;
        roles.push(json!({"id":name,"description":format!("Read {file} and give only its number."),
            "mode":"read_only","planning":true,"allowed_tools":["read_file"],
            "required_checks":[{"tool":"read_file","arguments":{"path":file},"expect":{"/text":expected}}]}));
    }
    let ack=app.auto_team(json!({
        "goal":"分别并行读取 north.txt 和 south.txt 的整数，最后由 report 汇总。各节点仅返回各自的十进制数字。",
        "allowed_tools":["read_file"],"roles":roles,"max_agents":3,"max_parallel":2,"timeout_ms":180000
    })).await?;
    let team = ack["team_id"].as_str().context("missing team id")?;
    let result = timeout(Duration::from_secs(182), async {
        loop {
            let state = app.team_status(team)?;
            if state["status"] != "running" {
                return Ok::<_, anyhow::Error>(state);
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await??;
    ensure!(
        result["status"] == "succeeded" && result["reply"].as_str().map(str::trim) == Some("42"),
        "unexpected report: {result}"
    );
    if embedded {
        ensure!(
            result["usage"] == json!({"model_rounds":7,"planning_rounds":2,"tool_attempts":2}),
            "unexpected usage"
        );
    }
    println!(
        "{}",
        json!({"status":result["status"],"reply":result["reply"],"usage":result["usage"],
        "decomposition":result["decomposition"],"scripted":embedded})
    );
    Ok(())
}
