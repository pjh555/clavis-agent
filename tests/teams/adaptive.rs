//! Exercise the real authenticated daemon and SQLite, including SIGKILL
//! during a revision and after a committed remap.
use super::{
    durable::{URI, approval, until},
    *,
};
mod repair;
const AUTO: &str = "/v1/harness/teams/auto";

pub(super) async fn respond(b: &Value) -> Option<Json<Value>> {
    if let Some(msg) = repair::respond(b) {
        return Some(Json(msg));
    }
    let mut tool = b["tools"][0]["function"]["name"].as_str()?;
    if !matches!(tool, "submit_team_plan" | "revise_team_plan") {
        return None;
    }
    let input: Value = serde_json::from_str(b["messages"][1]["content"].as_str()?).unwrap();
    let case = input["goal"].as_str()?;
    if tool == "submit_team_plan" && !case.starts_with("adapt-") {
        return None;
    }
    let mut plan = if case == "adapt-last" {
        if tool == "submit_team_plan" {
            json!({"result_id":"a","subagents":[{"id":"a","role":"discuss","task":"bad","depends_on":[]}]})
        } else {
            json!({"result_id":"new","subagents":[{"id":"new","role":"backup","task":"merge","depends_on":[]}]})
        }
    } else if tool == "submit_team_plan" {
        let second = if matches!(
            case,
            "adapt-expand" | "adapt-keep" | "adapt-busy" | "adapt-timeout"
        ) {
            "another"
        } else {
            "bad"
        };
        json!({"result_id":"report","subagents":[
            {"id":"report","role":"discuss","task":"merge","depends_on":["a","b"]},
            {"id":"a","role":"discuss","task":"private","depends_on":[]},
            {"id":"b","role":"discuss","task":second,"depends_on":[]}]})
    } else {
        assert_eq!(b["tools"][1]["function"]["name"], "keep_team_plan");
        assert_eq!(b["tools"].as_array()?.len(), 2);
        assert!(!input.to_string().contains("task_id"));
        assert!(!input.to_string().contains("session_id"));
        if case == "edit" {
            json!({"result_id":"report","subagents":[
                {"id":"write_again","role":"writer","task":"edit a","depends_on":["editor"]},
                {"id":"report","role":"discuss","task":"merge","depends_on":["write_again"]}]})
        } else {
            match case {
                "adapt-keep" => {
                    tool = "keep_team_plan";
                    json!({})
                }
                "adapt-busy" | "adapt-timeout" => {
                    sleep(Duration::from_secs(12)).await;
                    json!({})
                }
                "adapt-expand" => json!({"result_id":"new","subagents":[
                    {"id":"extra","role":"discuss","task":"read more","depends_on":["a","b"]},
                    {"id":"new","role":"discuss","task":"merge","depends_on":["extra"]}]}),
                _ => {
                    let task = match case {
                        "adapt-crash" => "once",
                        "adapt-loop" => "bad",
                        _ => "try alternate evidence",
                    };
                    json!({"result_id":"new","subagents":[
                        {"id":"alternate","role":"backup","task":task,"depends_on":["a"]},
                        {"id":"new","role":"discuss","task":"merge","depends_on":["alternate"]}]})
                }
            }
        }
    };
    if tool == "revise_team_plan" {
        let first = &mut plan["subagents"][0];
        match case {
            "adapt-fake" => first["id"] = json!("a"),
            "adapt-grant" => first["allowed_tools"] = json!(["write_file"]),
            "adapt-cycle" => first["depends_on"] = json!(["new"]),
            "adapt-orphan" => first["depends_on"] = json!([]),
            "adapt-reuse" => first["id"] = json!("b"),
            _ => {}
        }
    }
    Some(Json(
        json!({"choices":[{"message":{"role":"assistant","content":null,
        "tool_calls":[{"id":"call","type":"function","function":{"name":tool,"arguments":plan.to_string()}}]},
        "finish_reason":"tool_calls"}]}),
    ))
}

fn body(case: &str, mode: &str) -> Value {
    json!({"goal":format!("adapt-{case}"),"max_parallel":2,"timeout_ms":30000,
        "roles":[{"id":"discuss","mode":"discussion"},{"id":"backup","mode":"discussion"}],
        "adapt":{"when":mode,"max_revisions":1}})
}

async fn submit(f: &Fixture, body: Value) -> String {
    let ack = f.send(AUTO, body).await;
    assert_eq!(ack["adaptive"], true, "{ack}");
    format!("{URI}/{}", ack["team_id"].as_str().unwrap())
}
async fn finished(f: &Fixture, path: &str) -> Value {
    until(f, path, |v| v["status"] != "running").await
}

#[tokio::test]
async fn replaces_failed_branch_with_new_role_keeps_success_and_counts_old_cost() {
    let (f, calls) = fixture().await;
    let uri = submit(&f, body("recover", "on_failure")).await;
    let r = finished(&f, &uri).await;
    assert_eq!(r["status"], "succeeded", "{r}");
    assert_eq!(r["reply"], "summary");
    assert_eq!(
        r["usage"],
        json!({"model_rounds":6,"planning_rounds":2,"revision_rounds":1,"tool_attempts":0})
    );
    let h = &r["adapt"]["history"][0];
    assert_eq!(h["decision"], "applied");
    assert_eq!(h["before"][2]["status"], "failed");
    assert_eq!(r["results"][0]["task_id"], h["before"][1]["task_id"]);
    assert_eq!(r["results"][1]["name"], "backup");
    assert_eq!(r["adapt"]["retired_usage"]["model_rounds"], 1);
    let log = calls.lock().unwrap();
    assert_eq!(log.len(), 6);
    let input: Value =
        serde_json::from_str(log[3]["messages"][1]["content"].as_str().unwrap()).unwrap();
    assert_eq!(input["outcomes"][1]["answer"]["reply"], "unrelated-private");
    assert!(input["outcomes"][2].get("answer").is_none());
    assert_eq!(handoff(&log[4]["messages"][1])[0]["id"], "a");
    assert_eq!(handoff(&log[5]["messages"][1])[0]["id"], "alternate");
}

#[tokio::test]
async fn evidence_can_insert_a_step_or_keep_the_original_plan() {
    let (f, _) = fixture().await;
    for (case, decision, count) in [("expand", "applied", 4), ("keep", "kept", 3)] {
        let uri = submit(&f, body(case, "each_wave")).await;
        let r = finished(&f, &uri).await;
        assert_eq!(r["status"], "succeeded", "{r}");
        assert_eq!(r["adapt"]["history"][0]["decision"], decision);
        assert_eq!(r["results"].as_array().unwrap().len(), count);
        assert_eq!(r["usage"]["revision_rounds"], 1);
    }
    let uri = submit(&f, body("expand", "on_failure")).await;
    let r = finished(&f, &uri).await;
    assert_eq!(r["usage"]["revision_rounds"], 0);
}

#[tokio::test]
async fn rejects_attempts_to_invent_authority_discard_evidence_or_replay_ids() {
    let (f, _) = fixture().await;
    for case in ["fake", "grant", "cycle", "orphan", "reuse"] {
        let uri = submit(&f, body(case, "on_failure")).await;
        let r = finished(&f, &uri).await;
        assert_eq!(r["status"], "incomplete", "{case}: {r}");
        assert_eq!(r["adapt"]["history"][0]["decision"], "rejected");
        assert_eq!(r["results"][0]["status"], "skipped");
        assert_eq!(r["results"][1]["status"], "succeeded");
        assert_eq!(r["results"][2]["status"], "failed");
    }
}
#[tokio::test]
async fn revision_budget_and_initial_admission_are_enforced() {
    let (f, calls) = fixture().await;
    for v in [
        json!(true),
        json!({"when":"on_failure","max_revisions":0}),
        json!({"when":"each_wave","max_revisions":4}),
        json!({"when":"each_wave","max_revisions":1,"rewrite":true}),
    ] {
        let mut b = body("recover", "on_failure");
        b["adapt"] = v;
        assert_eq!(f.send(AUTO, b).await["ok"], false);
    }
    assert_eq!(
        f.send(&format!("{URI}/plan"), body("expand", "each_wave"))
            .await["ok"],
        false
    );
    assert!(calls.lock().unwrap().is_empty());
    let uri = submit(&f, body("loop", "on_failure")).await;
    let r = finished(&f, &uri).await;
    assert_eq!(r["status"], "incomplete", "{r}");
    assert_eq!(r["usage"]["revision_rounds"], 1);
    assert_eq!(r["adapt"]["history"][0]["decision"], "applied");
}

#[tokio::test]
async fn committed_remap_survives_crash_and_never_repeats_initial_reads() {
    let (mut f, calls) = fixture().await;
    let uri = submit(&f, body("crash", "on_failure")).await;
    let s = until(&f, &uri, |v| {
        v["results"][1]["id"] == "alternate" && calls.lock().unwrap().len() >= 5
    })
    .await;
    f.restart().await;
    assert_eq!(f.get(&uri).await["status"], "interrupted");
    assert_eq!(
        f.send(&format!("{uri}/resume"), json!({})).await["generation"],
        2
    );
    let end = finished(&f, &uri).await;
    assert_eq!(end["status"], "succeeded", "{end}");
    assert_eq!(s["adapt"], end["adapt"]);
    assert_eq!(end["results"][0]["task_id"], s["results"][0]["task_id"]);
    assert_eq!(calls.lock().unwrap().len(), 7);
}

#[tokio::test]
async fn crash_during_sampling_consumes_round_and_preserves_pending_graph() {
    let (mut f, calls) = fixture().await;
    let uri = submit(&f, body("busy", "each_wave")).await;
    until(&f, &uri, |v| {
        v["adapt"]["history"][0]["decision"] == "checking" && calls.lock().unwrap().len() == 4
    })
    .await;
    f.restart().await;
    assert_eq!(
        f.send(&format!("{uri}/resume"), json!({})).await["generation"],
        2
    );
    let end = finished(&f, &uri).await;
    assert_eq!(end["status"], "succeeded", "{end}");
    assert_eq!(end["adapt"]["history"][0]["decision"], "interrupted");
    assert_eq!(end["usage"]["revision_rounds"], 1);
    assert_eq!(calls.lock().unwrap().len(), 5);
}
#[tokio::test]
async fn cancellation_and_deadline_cover_revision_inference() {
    let (f, _) = fixture().await;
    let uri = submit(&f, body("busy", "each_wave")).await;
    until(&f, &uri, |v| {
        v["adapt"]["history"][0]["decision"] == "checking"
    })
    .await;
    assert_eq!(
        f.send(&format!("{uri}/cancel"), json!({})).await["cancelled"],
        true
    );
    assert_eq!(f.get(&uri).await["status"], "cancelled");
    let mut b = body("timeout", "each_wave");
    b["timeout_ms"] = json!(500);
    let uri = submit(&f, b).await;
    assert_eq!(finished(&f, &uri).await["status"], "expired");
}
#[tokio::test]
async fn writer_is_never_replayed_and_denials_disable_revision() {
    for approve in [true, false] {
        let (f, _) = fixture().await;
        let file = f.dir.path().join("state/files/a");
        fs::write(&file, "before").unwrap();
        let mut b = auto::editing();
        b["adapt"] = json!({"when":"each_wave","max_revisions":1});
        let uri = submit(&f, b).await;
        let ticket = approval(&f).await;
        let action = if approve { "approve" } else { "reject" };
        f.send(
            &format!(
                "/v1/aif/approvals/{}/{action}",
                ticket["approval_id"].as_str().unwrap()
            ),
            json!({"task_id":ticket["task_id"]}),
        )
        .await;
        let r = finished(&f, &uri).await;
        assert_eq!(
            r["status"],
            if approve { "succeeded" } else { "incomplete" },
            "{r}"
        );
        assert_eq!(r["usage"]["revision_rounds"], u64::from(approve));
        if approve {
            assert_eq!(r["adapt"]["history"][0]["decision"], "rejected");
        }
        assert_eq!(
            fs::read_to_string(file).unwrap(),
            if approve { "after" } else { "before" }
        );
    }
}

#[tokio::test]
async fn pause_between_waves_keeps_failed_branch_cost_and_revision_budget() {
    let (mut f, calls) = fixture().await;
    let mut request = body("recover", "on_failure");
    request["yield_after_waves"] = json!(1);
    let uri = submit(&f, request).await;
    let before = finished(&f, &uri).await;
    assert_eq!(before["status"], "paused", "{before}");
    assert_eq!(before["usage"]["model_rounds"], 3);
    assert_eq!(before["usage"]["revision_rounds"], 0);
    let resume = format!("{uri}/resume");
    assert_eq!(f.send(&resume, json!({})).await["generation"], 2);
    let next = finished(&f, &uri).await;
    assert_eq!(next["status"], "paused", "{next}");
    assert_eq!(
        next["results"][0]["task_id"],
        before["results"][1]["task_id"]
    );
    assert_eq!(next["results"][1]["id"], "alternate");
    assert_eq!(next["adapt"]["history"][0]["generation"], 2);
    assert_eq!(next["adapt"]["retired_usage"]["model_rounds"], 1);
    assert_eq!(next["usage"]["model_rounds"], 5);
    f.restart().await;
    assert_eq!(f.send(&resume, json!({})).await["generation"], 3);
    let done = finished(&f, &uri).await;
    assert_eq!(done["status"], "succeeded");
    assert_eq!(done["adapt"], next["adapt"]);
    assert_eq!(done["usage"]["model_rounds"], 6);
    assert_eq!(done["usage"]["revision_rounds"], 1);
    assert_eq!(calls.lock().unwrap().len(), 6);
}

#[tokio::test]
async fn failed_last_node_defers_eligible_replan_until_after_resume() {
    let (f, calls) = fixture().await;
    let mut request = body("last", "on_failure");
    request["yield_after_waves"] = json!(1);
    let uri = submit(&f, request).await;
    let before = finished(&f, &uri).await;
    assert_eq!(before["status"], "paused", "{before}");
    assert_eq!(before["results"][0]["status"], "failed");
    assert_eq!(before["usage"]["revision_rounds"], 0);
    assert_eq!(calls.lock().unwrap().len(), 2);
    assert_eq!(
        f.send(&format!("{uri}/resume"), json!({})).await["generation"],
        2
    );
    let done = finished(&f, &uri).await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["reply"], "summary");
    assert_eq!(done["usage"]["revision_rounds"], 1);
    assert_eq!(done["usage"]["model_rounds"], 4);
}

#[tokio::test]
async fn pause_lets_an_admitted_revision_settle_and_keeps_its_cost() {
    let (f, calls) = fixture().await;
    let mut request = body("busy", "each_wave");
    request["planning_timeout_ms"] = json!(850);
    let uri = submit(&f, request).await;
    until(&f, &uri, |v| {
        v["adapt"]["history"][0]["decision"] == "checking" && calls.lock().unwrap().len() == 4
    })
    .await;
    assert_eq!(
        f.send(&format!("{uri}/pause"), json!({})).await["status"],
        "pausing"
    );
    let pausing = f.get(&uri).await;
    assert_eq!(pausing["adapt"]["history"][0]["decision"], "checking");
    let paused = until(&f, &uri, |v| v["status"] == "paused").await;
    assert_eq!(paused["adapt"]["history"][0]["decision"], "timeout");
    assert_eq!(paused["results"][0]["status"], "pending");
    assert_eq!(paused["usage"]["revision_rounds"], 1);
    assert_eq!(calls.lock().unwrap().len(), 4);
    assert_eq!(
        f.send(&format!("{uri}/resume"), json!({})).await["generation"],
        2
    );
    let done = finished(&f, &uri).await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["adapt"], paused["adapt"]);
    assert_eq!(done["usage"]["model_rounds"], 5);
    assert_eq!(calls.lock().unwrap().len(), 5);
}
