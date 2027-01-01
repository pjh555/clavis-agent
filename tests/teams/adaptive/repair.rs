//! A real missing input can be replaced without redrawing the edit graph.
use super::*;
mod diagnostic;

fn call(name: &str, args: Value) -> Value {
    json!({"choices":[{"message":{"role":"assistant","content":null,
        "tool_calls":[{"id":"call","type":"function","function":{"name":name,"arguments":args.to_string()}}]},
        "finish_reason":"tool_calls"}]})
}

pub(super) fn respond(b: &Value) -> Option<Value> {
    let messages = b["messages"].as_array()?;
    let content = messages.get(1)?["content"].as_str()?;
    let tool = b["tools"][0]["function"]["name"].as_str()?;
    if let Some(path) = content.lines().next()?.strip_prefix("read-source ") {
        if messages.len() == 2 {
            let target = if path == "from-index" {
                handoff(&messages[1]).as_array()?.last()?["reply"].clone()
            } else {
                json!(path)
            };
            return Some(call("read_file", json!({"path":target})));
        }
        let report: Value = serde_json::from_str(messages.last()?["content"].as_str()?).unwrap();
        return Some(
            json!({"choices":[{"message":{"role":"assistant","content":report["text"]},"finish_reason":"stop"}]}),
        );
    }
    if !matches!(tool, "submit_team_plan" | "replace_failed_reads") {
        return None;
    }
    let input: Value = serde_json::from_str(content).ok()?;
    let case = input["goal"].as_str()?.strip_prefix("adapt-repair-")?;
    if tool == "submit_team_plan" {
        let mut plan = json!({"result_id":"report","subagents":[
            {"id":"editor","role":"writer","task":"edit a","depends_on":["notes","source"]},
            {"id":"notes","role":"discuss","task":"private","depends_on":[]},
            {"id":"source","role":"primary","task":"read-source missing","depends_on":[]},
            {"id":"report","role":"discuss","task":"merge","depends_on":["editor"]}]});
        if matches!(case, "partial" | "batch" | "diag-batch") {
            plan["subagents"][1] = json!({"id":"notes","role":"primary","task":"read-source missing2","depends_on":[]});
        }
        if case == "diag-resume" {
            plan["subagents"][2]["depends_on"] = json!(["notes"]);
        }
        if case == "unrelated" {
            plan["subagents"][0]["depends_on"] = json!(["notes"]);
            plan["subagents"][3]["depends_on"] = json!(["editor", "source"]);
        }
        return Some(call(tool, plan));
    }
    let mut args = json!({"replacements":[{"failed_id":"source","id":"backup","role":"archive","task":"read-source fallback"}]});
    if let Some(case) = case.strip_prefix("diag-") {
        return Some(call(tool, diagnostic::proposal(case, &input, args)));
    }
    let read = &mut args["replacements"][0];
    match case {
        "escalate" => read["role"] = json!("writer"),
        "discussion" => read["role"] = json!("discuss"),
        "rewrite" => read["failed_id"] = json!("editor"),
        "edges" => read["depends_on"] = json!([]),
        "reuse" => read["id"] = json!("source"),
        "checks" => read["required_checks"] = json!([]),
        "same" => {
            read["role"] = json!("primary");
            read["task"] = json!("read-source missing");
        }
        "replace-all" => return Some(call("revise_team_plan", input["current_plan"].clone())),
        "keep" => return Some(call("keep_team_plan", json!({}))),
        "batch" => args["replacements"].as_array_mut()?.push(
            json!({"failed_id":"notes","id":"alt","role":"archive","task":"read-source second"}),
        ),
        _ => {}
    }
    Some(call(tool, args))
}

fn request(case: &str) -> Value {
    let mut req = auto::editing();
    req["goal"] = json!(format!("adapt-repair-{case}"));
    req["max_parallel"] = json!(2);
    req["adapt"] = json!({"when":"on_failure","max_revisions":1,"repair_before_edit":true});
    for role in ["primary", "archive"] {
        req["roles"]
            .as_array_mut()
            .unwrap()
            .push(json!({"id":role,"mode":"read_only","allowed_tools":["read_file"]}));
    }
    req
}
fn setup(f: &Fixture) {
    let root = f.dir.path().join("state/files");
    fs::write(root.join("a"), "before").unwrap();
    fs::write(root.join("fallback"), "use new value").unwrap();
    fs::write(root.join("second"), "also checked").unwrap();
}
async fn approve(f: &Fixture, yes: bool) {
    let ticket = approval(f).await;
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/a")).unwrap(),
        "before"
    );
    let action = if yes { "approve" } else { "reject" };
    f.send(
        &format!(
            "/v1/aif/approvals/{}/{action}",
            ticket["approval_id"].as_str().unwrap()
        ),
        json!({"task_id":ticket["task_id"]}),
    )
    .await;
}

#[tokio::test]
async fn restores_pending_writer_and_completed_evidence_after_repair_and_restart() {
    let (mut f, log) = fixture().await;
    setup(&f);
    let mut req = request("restart");
    req["yield_after_waves"] = json!(1);
    let path = submit(&f, req).await;
    let resume = format!("{path}/resume");
    let first = finished(&f, &path).await;
    assert_eq!(first["status"], "paused", "{first}");
    assert_eq!(first["results"][2]["status"], "failed", "{first}");
    assert_eq!(first["usage"]["revision_rounds"], 0);
    assert_eq!(f.send(&resume, json!({})).await["generation"], 2);
    let next = finished(&f, &path).await;
    assert_eq!(next["status"], "paused", "{next}");
    assert_eq!(
        next["adapt"]["history"][0]["repair_reads"],
        json!(["source"])
    );
    assert_eq!(next["adapt"]["history"][0]["decision"], "applied");
    assert_eq!(next["results"][2]["reply"], "use new value");
    let nodes = &next["decomposition"]["plan"]["subagents"];
    assert_eq!(
        nodes[0],
        json!({"id":"editor","role":"writer","task":"edit a","depends_on":["notes","backup"]})
    );
    assert_eq!(
        next["results"][1]["task_id"],
        first["results"][1]["task_id"]
    );
    assert_eq!(next["adapt"]["retired_usage"]["tool_attempts"], 1);
    f.restart().await;
    assert_eq!(f.send(&resume, json!({})).await["generation"], 3);
    approve(&f, true).await;
    let after = finished(&f, &path).await;
    assert_eq!(after["status"], "paused", "{after}");
    assert_eq!(
        after["results"][2]["task_id"],
        next["results"][2]["task_id"]
    );
    assert_eq!(after["results"][0]["status"], "succeeded");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 4);
    let done = finished(&f, &path).await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["usage"]["revision_rounds"], 1);
    assert_eq!(done["usage"]["tool_attempts"], 5);
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/a")).unwrap(),
        "after"
    );
    let calls = log.lock().unwrap();
    let repair = calls
        .iter()
        .find(|b| b["tools"][0]["function"]["name"] == "replace_failed_reads")
        .unwrap();
    let schema = &repair["tools"][0]["function"]["parameters"]["properties"]["replacements"]["items"]
        ["properties"];
    assert_eq!(schema["role"]["enum"], json!(["primary", "archive"]));
    assert_eq!(schema["failed_id"]["enum"], json!(["source"]));
    assert_eq!(repair["tools"][1]["function"]["name"], "keep_team_plan");
    assert_eq!(repair["tools"].as_array().unwrap().len(), 2);
    let patch = calls
        .iter()
        .find(|b| {
            b["messages"][1]["content"]
                .as_str()
                .is_some_and(|s| s.starts_with("edit a\n"))
        })
        .unwrap();
    assert_eq!(handoff(&patch["messages"][1])[1]["reply"], "use new value");
}

#[tokio::test]
async fn rejects_changes_to_locked_nodes_partial_replacements_and_undeclared_authority() {
    let (f, _) = fixture().await;
    setup(&f);
    for case in [
        "escalate",
        "discussion",
        "rewrite",
        "edges",
        "checks",
        "reuse",
        "same",
        "replace-all",
        "partial",
        "keep",
        "required",
        "disabled",
    ] {
        let mut req = request(case);
        if case == "required" {
            req["roles"][2]["required"] = json!(true);
        }
        if case == "disabled" {
            req["adapt"]
                .as_object_mut()
                .unwrap()
                .remove("repair_before_edit");
        }
        let path = submit(&f, req).await;
        let done = finished(&f, &path).await;
        assert_eq!(done["status"], "incomplete", "{case}: {done}");
        assert_eq!(done["results"][0]["status"], "skipped");
        if case == "disabled" {
            assert_eq!(done["usage"]["revision_rounds"], 0);
        } else {
            assert_eq!(
                done["adapt"]["history"][0]["decision"],
                if case == "keep" { "kept" } else { "rejected" },
                "{case}: {done}"
            );
        }
        assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    }
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/a")).unwrap(),
        "before"
    );
}

#[tokio::test]
async fn repairs_all_parallel_read_failures_together_and_never_replans_after_denial() {
    let (f, _) = fixture().await;
    setup(&f);
    let mut req = request("batch");
    req["adapt"]["max_revisions"] = json!(2);
    let path = submit(&f, req).await;
    approve(&f, false).await;
    let done = finished(&f, &path).await;
    assert_eq!(done["status"], "incomplete", "{done}");
    assert_eq!(done["usage"]["revision_rounds"], 1);
    assert_eq!(
        done["adapt"]["history"][0]["repair_reads"],
        json!(["notes", "source"])
    );
    assert_eq!(done["adapt"]["retired_usage"]["tool_attempts"], 2);
    assert_eq!(done["results"][1]["reply"], "also checked");
    assert_eq!(done["results"][2]["reply"], "use new value");
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/a")).unwrap(),
        "before"
    );
}

#[tokio::test]
async fn unrelated_failures_and_rejected_reads_never_trigger_replacement() {
    let (f, calls) = fixture().await;
    setup(&f);
    // This failure only blocks the final report. The independent writer
    // reaches its usual approval gate without an extra planning request.
    let path = submit(&f, request("unrelated")).await;
    approve(&f, false).await;
    let done = finished(&f, &path).await;
    assert_eq!(done["results"][2]["status"], "failed", "{done}");
    assert_eq!(done["usage"]["revision_rounds"], 0);
    assert_eq!(
        f.send(
            "/v1/aif/tool-permissions",
            json!({"tool":"read_file","mode":"ask_every_time"})
        )
        .await["ok"],
        true
    );
    let path = submit(&f, request("refused")).await;
    approve(&f, false).await;
    let done = finished(&f, &path).await;
    assert_eq!(done["results"][0]["status"], "skipped", "{done}");
    assert_eq!(done["usage"]["revision_rounds"], 0);
    assert!(
        calls
            .lock()
            .unwrap()
            .iter()
            .all(|r| r["tools"][0]["function"]["name"] != "replace_failed_reads")
    );
}
