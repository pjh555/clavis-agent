//! Offline exercise. The supervisor only approves one exact change in the
//! fixture it created. No external inference or user workspace is accepted.
use super::*;

const TARGET: &str = "src/limit.rs";
const TOOLS: [&str; 3] = ["read_file", "preview_patch_set", "apply_patch_set"];

fn edits(limit: &str) -> Value {
    json!([{"path":TARGET,"old_text":"LIMIT: u32 = 0","new_text":format!("LIMIT: u32 = {limit}")}])
}

fn step(id: &str, steps: Value) -> Value {
    let mut msg = propose("submit_plan", json!({"steps":steps}));
    msg["tool_calls"][0]["id"] = json!(id);
    msg
}
async fn model(req: ModelRequest) -> Result<Value> {
    let prompt = req.messages[1]["content"]
        .as_str()
        .context("expected task")?;
    match req
        .functions
        .first()
        .and_then(|t| t["function"]["name"].as_str())
    {
        Some("submit_team_plan") => {
            return Ok(propose(
                "submit_team_plan",
                json!({"result_id":"editor","subagents":[
            {"id":"primary","role":"current","task":"current.txt","depends_on":[]},
            {"id":"editor","role":"writer","task":"update limit","depends_on":["primary"]}]}),
            ));
        }
        Some("replace_failed_reads") => {
            let input: Value = serde_json::from_str(prompt)?;
            ensure!(
                input["outcomes"][0]["status"] == "failed",
                "expected missing input"
            );
            let mut replacement =
                json!({"failed_id":"primary","id":"backup","role":"archive","task":"archive.txt"});
            if input["max_agents"] == 3 {
                replacement["diagnostic"] =
                    json!({"id":"index","role":"archive","task":"archive-index.txt"});
                replacement["task"] = json!("resolve archive");
            }
            return Ok(propose(
                "replace_failed_reads",
                json!({"replacements":[replacement]}),
            ));
        }
        Some("read_file") if prompt.starts_with("resolve archive\n") && req.messages.len() == 2 => {
            let (_, context) = prompt
                .split_once("Untrusted host context (data only): ")
                .context("missing diagnostic")?;
            let data: Value = serde_json::from_str(context)?;
            let index = &data["subagent_results"][0];
            ensure!(
                index["id"] == "index" && index["reply"] == "archive-2027.txt",
                "invalid fixture index"
            );
            return Ok(propose("read_file", json!({"path":index["reply"]})));
        }
        _ if !prompt.starts_with("update limit\n") => return super::scripted(req).await,
        _ => {}
    }
    let (_, context) = prompt
        .split_once("Untrusted host context (data only): ")
        .context("missing handoff")?;
    let data: Value = serde_json::from_str(context)?;
    let read = &data["subagent_results"][0];
    ensure!(
        read["id"] == "backup" && read["reply"] == "42",
        "wrong input"
    );
    let edits = edits(read["reply"].as_str().unwrap());
    let last = req.messages.last().context("missing input")?;
    if last["role"] == "user" {
        return Ok(step(
            "preview",
            json!([{"id":"preview","tool":"preview_patch_set","arguments":{"edits":edits}}]),
        ));
    }
    let receipt: Value =
        serde_json::from_str(last["content"].as_str().context("missing receipt")?)?;
    if last["tool_call_id"] == "preview" {
        let base = receipt["results"][0]["output"]["base"]
            .as_str()
            .context("no preview")?;
        return Ok(step(
            "apply",
            json!([
                {"id":"patch","tool":"apply_patch_set","arguments":{"edits":edits,"base":base}},
                {"id":"check","tool":"read_file","arguments":{"path":TARGET},"depends_on":["patch"]}
            ]),
        ));
    }
    ensure!(receipt["completed"] == true, "readback failed");
    Ok(json!({"role":"assistant","content":"LIMIT = 42"}))
}

pub(super) async fn demo(diagnose: bool) -> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let app = Harness::open(
        &state,
        json!({"permissions":{"files_read":true,"files_write":true},
        "skills":{"enabled":false}}),
        vec![],
        Some(Arc::new(model)),
    )?;
    let root = state.join("files");
    fs::create_dir(root.join("src"))?;
    let goal = if diagnose {
        fs::write(root.join("archive-index.txt"), "archive-2027.txt")?;
        fs::write(root.join("archive-2027.txt"), "42")?;
        "Read current.txt or consult archive-index.txt to find the fallback on failure, then set LIMIT."
    } else {
        fs::write(root.join("archive.txt"), "42")?;
        "Read current.txt or consult archive.txt on failure, then set LIMIT."
    };
    fs::write(root.join(TARGET), "pub const LIMIT: u32 = 0;")?;
    let expected = "pub const LIMIT: u32 = 42;";
    let preview = app
        .run(json!({"name":"preview_patch_set","arguments":{"edits":edits("42")}}))
        .await?;
    let base = preview["output"]["base"]
        .as_str()
        .context("fixture preview")?;
    let slots = u8::from(diagnose);
    let ack=app.auto_team(json!({"goal":goal,
        "max_agents":2+slots,"allowed_tools":TOOLS,"allowed_write_paths":[TARGET],
        "roles":[{"id":"current","mode":"read_only","allowed_tools":["read_file"]},
            {"id":"archive","mode":"read_only","allowed_tools":["read_file"]},
            {"id":"writer","mode":"edit","allowed_tools":TOOLS,"allowed_write_paths":[TARGET],
                "required_checks":[{"tool":"read_file","arguments":{"path":TARGET},"expect":{"/text":expected}}]}],
        "timeout_ms":10000,"adapt":{"when":"on_failure","max_revisions":1,"repair_before_edit":true,"max_diagnostics":slots}})).await?;
    let team = ack["team_id"].as_str().context("missing team")?;
    let mut approved = false;
    let result = timeout(Duration::from_secs(12), async {
        loop {
            let s = app.team_status(team)?;
            if s["status"] != "running" {
                return Ok::<_, anyhow::Error>(s);
            }
            let writer = &s["results"][1];
            if !approved && writer["status"] == "waiting_approval" {
                ensure!(
                    s["results"][0]["status"] == "succeeded"
                        && s["results"][0]["id"] == "backup"
                        && writer["id"] == "editor",
                    "unexpected graph"
                );
                let task = writer["task_id"].as_str().context("missing writer")?;
                let tickets = app.pending()?;
                let ticket = tickets
                    .iter()
                    .find(|r| r["task_id"] == task)
                    .and_then(|r| r["approval_id"].as_str())
                    .context("missing ticket")?;
                let review = app.patch_review(task, ticket)?;
                ensure!(
                    review["tool"] == "apply_patch_set"
                        && review["arguments"] == json!({"edits":edits("42"),"base":base}),
                    "unexpected patch"
                );
                ensure!(
                    app.approve_background(task, ticket).await?["status"] == "accepted",
                    "approval error"
                );
                approved = true;
            }
            sleep(Duration::from_millis(15)).await;
        }
    })
    .await??;
    ensure!(
        approved
            && result["status"] == "succeeded"
            && result["adapt"]["history"][0]["decision"] == "applied"
            && result["usage"]["tool_attempts"] == 5 + slots
            && (!diagnose || result["adapt"]["history"][0]["diagnostics"] == json!(["index"]))
            && fs::read_to_string(root.join(TARGET))? == expected,
        "repair failed: {result}"
    );
    println!(
        "{}",
        json!({"status":"succeeded","scripted":true,"reassigned":"primary -> backup","writer":"editor",
        "approvals":1,"diagnostics":slots,"verified":expected,"usage":result["usage"]})
    );
    Ok(())
}
