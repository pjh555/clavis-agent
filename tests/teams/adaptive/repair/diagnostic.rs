//! Live file reads, approvals, checkpoints and authenticated HTTP. The model
//! is scripted and can only discover the alternate path from its handoff.
use super::*;

pub(super) fn proposal(case: &str, input: &Value, mut args: Value) -> Value {
    let item = &mut args["replacements"][0];
    if input["current_plan"]["subagents"][2]["id"] == "backup" {
        *item = json!({"failed_id":"backup","id":"retry","role":"primary","task":"read-source missing"});
        if case == "exhausted" {
            item["task"] = json!("read-source fallback");
            item["diagnostic"] =
                json!({"id":"extra","role":"primary","task":"read-source another"});
        }
        return args;
    }
    item["diagnostic"] = json!({"id":"index","role":"primary","task":"read-source index"});
    match case {
        "resume" => item["task"] = json!("read-source from-index"),
        "repeat" | "exhausted" => item["task"] = json!("read-source unavailable"),
        "failed" => item["diagnostic"]["task"] = json!("read-source absent"),
        "grant" => item["diagnostic"]["allowed_tools"] = json!(["write_file"]),
        "edge" => item["diagnostic"]["depends_on"] = json!(["editor"]),
        "writer" => item["diagnostic"]["role"] = json!("writer"),
        "discuss" => item["diagnostic"]["role"] = json!("discuss"),
        "collision" => item["diagnostic"]["id"] = json!("backup"),
        "retired" => item["diagnostic"]["id"] = json!("source"),
        "null" => item["diagnostic"] = Value::Null,
        "batch" => args["replacements"].as_array_mut().unwrap().push(json!({
            "failed_id":"notes","id":"other","role":"archive","task":"read-source second",
            "diagnostic":{"id":"second-index","role":"primary","task":"read-source another"}
        })),
        _ => {}
    }
    args
}

fn job(case: &str) -> Value {
    let mut r = request(&format!("diag-{case}"));
    r["adapt"]["max_diagnostics"] = json!(1);
    r["adapt"]["max_revisions"] = json!(2);
    r
}

fn slots(call: &Value) -> &Value {
    &call["tools"][0]["function"]["parameters"]["properties"]["replacements"]["items"]["properties"]
        ["diagnostic"]
}

#[tokio::test]
async fn discovers_alternate_input_preserves_dependencies_and_survives_restart() {
    let (mut f, calls) = fixture().await;
    setup(&f);
    let index = f.dir.path().join("state/files/index");
    fs::write(&index, "fallback").unwrap();
    let mut r = job("resume");
    r["max_agents"] = json!(5);
    r["yield_after_waves"] = json!(1);
    let path = submit(&f, r).await;
    let resume = format!("{path}/resume");
    let notes = finished(&f, &path).await;
    assert_eq!(notes["status"], "paused", "{notes}");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 2);
    let failed = finished(&f, &path).await;
    assert_eq!(failed["results"][2]["status"], "failed", "{failed}");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 3);
    let diagnosed = finished(&f, &path).await;
    assert_eq!(diagnosed["status"], "paused", "{diagnosed}");
    assert_eq!(diagnosed["adapt"]["max_diagnostics"], 1);
    assert_eq!(
        diagnosed["adapt"]["history"][0]["diagnostics"],
        json!(["index"])
    );
    assert_eq!(diagnosed["results"][4]["reply"], "fallback");
    assert_eq!(diagnosed["results"][2]["status"], "pending");
    let plan = &diagnosed["decomposition"]["plan"]["subagents"];
    assert_eq!(plan[0]["depends_on"], json!(["notes", "backup"]));
    assert_eq!(plan[2]["depends_on"], json!(["notes", "index"]));
    assert_eq!(plan[4]["depends_on"], json!([]));
    // A replay would now fail. A missing remap would lose the filename.
    fs::remove_file(&index).unwrap();
    f.restart().await;
    assert_eq!(f.send(&resume, json!({})).await["generation"], 4);
    let read = finished(&f, &path).await;
    assert_eq!(read["results"][2]["reply"], "use new value", "{read}");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 5);
    approve(&f, true).await;
    let edited = finished(&f, &path).await;
    assert_eq!(edited["results"][0]["status"], "succeeded", "{edited}");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 6);
    let done = finished(&f, &path).await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(
        done["results"][1]["task_id"],
        notes["results"][1]["task_id"]
    );
    assert_eq!(
        done["results"][4]["task_id"],
        diagnosed["results"][4]["task_id"]
    );
    assert_eq!(done["usage"]["tool_attempts"], 6);
    assert_eq!(done["usage"]["revision_rounds"], 1);
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/a")).unwrap(),
        "after"
    );
    let calls = calls.lock().unwrap();
    let repair = calls
        .iter()
        .find(|r| r["tools"][0]["function"]["name"] == "replace_failed_reads")
        .unwrap();
    assert_eq!(
        slots(repair)["properties"]["role"]["enum"],
        json!(["primary", "archive"])
    );
    let first = |task: &str| {
        calls
            .iter()
            .find(|r| {
                r["messages"][1]["content"]
                    .as_str()
                    .is_some_and(|s| s.starts_with(task))
            })
            .unwrap()
    };
    assert!(
        !first("read-source index\n")
            .to_string()
            .contains("unrelated-private")
    );
    assert_eq!(
        handoff(&first("read-source from-index\n")["messages"][1])[1]["reply"],
        "fallback"
    );
    let inputs = handoff(&first("edit a\n")["messages"][1]);
    assert_eq!(inputs.as_array().unwrap().len(), 2);
    assert_eq!(inputs[1]["id"], "backup");
}

#[tokio::test]
async fn rejects_untrusted_diagnostic_fields_roles_ids_and_oversized_batches_atomically() {
    let (f, calls) = fixture().await;
    setup(&f);
    for (n, enabled) in [(4, true), (1, false)] {
        let mut r = job("config");
        r["adapt"]["max_diagnostics"] = json!(n);
        r["adapt"]["repair_before_edit"] = json!(enabled);
        assert_eq!(f.send(AUTO, r).await["ok"], false);
    }
    assert!(calls.lock().unwrap().is_empty());
    for case in [
        "disabled",
        "full",
        "batch",
        "grant",
        "writer",
        "edge",
        "discuss",
        "collision",
        "retired",
        "null",
    ] {
        let mut r = job(case);
        if case == "disabled" {
            r["adapt"]
                .as_object_mut()
                .unwrap()
                .remove("max_diagnostics");
        }
        if case == "full" {
            r["max_agents"] = json!(4);
        }
        let path = submit(&f, r).await;
        let done = finished(&f, &path).await;
        assert_eq!(done["status"], "incomplete", "{case}: {done}");
        assert_eq!(
            done["adapt"]["history"][0]["decision"], "rejected",
            "{case}: {done}"
        );
        assert_eq!(done["results"].as_array().unwrap().len(), 4);
        assert_eq!(done["results"][2]["id"], "source");
        assert_eq!(done["results"][0]["status"], "skipped");
        assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
        let calls = calls.lock().unwrap();
        assert_eq!(
            slots(calls.last().unwrap()).is_null(),
            matches!(case, "disabled" | "full")
        );
    }
}

#[tokio::test]
async fn no_recursive_diagnostics_spent_budget_or_replay_under_a_new_name() {
    let (f, calls) = fixture().await;
    setup(&f);
    fs::write(f.dir.path().join("state/files/index"), "fallback").unwrap();
    for case in ["failed", "exhausted", "repeat"] {
        let path = submit(&f, job(case)).await;
        let done = finished(&f, &path).await;
        assert_eq!(done["status"], "incomplete", "{case}: {done}");
        assert_eq!(done["adapt"]["history"][0]["decision"], "applied");
        if case == "failed" {
            assert_eq!(done["usage"]["revision_rounds"], 1, "{done}");
            assert_eq!(done["results"][4]["status"], "failed");
            assert_eq!(done["results"][2]["status"], "skipped");
        } else {
            assert_eq!(done["usage"]["revision_rounds"], 2, "{done}");
            assert_eq!(done["adapt"]["history"][1]["decision"], "rejected");
            let calls = calls.lock().unwrap();
            let last = calls.last().unwrap();
            assert_eq!(last["tools"][0]["function"]["name"], "replace_failed_reads");
            assert!(slots(last).is_null());
        }
        assert_eq!(done["results"][0]["status"], "skipped");
        assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    }
}
