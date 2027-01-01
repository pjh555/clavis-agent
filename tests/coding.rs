use anyhow::Result;
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{fs, sync::Arc};

fn config() -> Value {
    json!({"permissions":{"files_read":true,"files_write":true,"commands":true},
           "execution":{"enabled":true,"sandbox":"trusted","commands":{
               "check":{"program":"/usr/bin/grep","args":["-Fxq","ready","a"],"check_only":true},
               "other":{"program":"/usr/bin/true","args":[]}}}})
}

fn batch(steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"batch","function":{
        "name":"submit_plan","arguments":json!({"steps":steps}).to_string()}}]})
}
fn text(r: &Value, k: &str) -> String {
    r[k].as_str().unwrap().to_owned()
}
async fn approve(app: &Harness, r: &Value) -> Result<Value> {
    assert_eq!(r["status"], "waiting_approval", "{r}");
    app.decide(&text(r, "task_id"), &text(r, "approval_id"), true, None)
        .await
}

#[tokio::test]
async fn patch_review_is_ticket_scoped_and_stale_base_does_not_write() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let app = Harness::open(&state, config(), vec![], None)?;
    fs::write(state.join("files/a"), "pending")?;
    fs::write(state.join("files/b"), "v1")?;
    let edits = json!([{"path":"a","old_text":"pending","new_text":"confidential"},
                     {"path":"b","old_text":"v1","new_text":"v2"}]);
    let r = app
        .run(json!({"name":"preview_patch_set","arguments":{"edits":edits}}))
        .await?;
    let args = json!({"base":r["output"]["base"],"edits":edits});
    let r = app
        .run(json!({"name":"apply_patch_set","arguments":args}))
        .await?;
    assert_eq!(r["preview"]["arguments"]["paths"], json!(["a", "b"]));
    assert!(!r.to_string().contains("confidential"));
    assert!(!json!(app.pending()?).to_string().contains("confidential"));
    let task = text(&r, "task_id");
    let ticket = text(&r, "approval_id");
    assert!(app.patch_review(&task, "wrong").is_err());
    assert_eq!(app.patch_review(&task, &ticket)?["arguments"], args);
    fs::write(state.join("files/b"), "v1 updated")?;
    let result = approve(&app, &r).await?;
    assert_eq!(result["status"], "needs_verification", "{result}");
    assert_eq!(result["output"]["status"], "stale");
    assert!(app.patch_review(&task, &ticket).is_err());
    assert_eq!(fs::read_to_string(state.join("files/a"))?, "pending");
    assert_eq!(fs::read_to_string(state.join("files/b"))?, "v1 updated");
    Ok(())
}

#[tokio::test]
async fn profile_scope_is_enforced_in_catalog_plan_and_dispatch() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let model = Arc::new(|r: ModelRequest| async move {
        let prompt = r.messages[0]["content"].as_str().unwrap();
        assert!(!prompt.contains("\"other\""));
        Ok(if r.messages.last().unwrap()["role"] == "tool" {
            json!({"role":"assistant","content":"done"})
        } else {
            batch(json!([{"id":"look","tool":"list_files","arguments":{}}]))
        })
    });
    let app = Harness::open(tmp.path().join("state"), config(), vec![], Some(model))?;
    for checks in [
        json!(["other"]),
        json!(["check", "check"]),
        json!([]),
        json!(["unknown"]),
    ] {
        assert!(
            app.submit(json!({"planning":true,"message":"test","required_commands":checks}))
                .is_err()
        );
    }
    assert!(
        app.submit(json!({"message":"x","required_commands":["check"]}))
            .is_err()
    );
    assert!(
        app.submit(
            json!({"name":"run_command","arguments":{"name":"other"},"allowed_commands":["check"]})
        )
        .is_err()
    );
    assert!(app.submit(json!({"name":"run_command","arguments":{"name":"check"},"allowed_commands":["check"],"options":{"allowed_commands":["other"]}})).is_err());
    let r=app.run(json!({"message":"verify checks","planning":true,"allowed_commands":["check"],"required_commands":["check"]})).await?;
    assert_eq!(r["status"], "needs_input", "{r}");
    assert_eq!(r["plan"]["pending_command_checks"], 1);
    assert!(app.pending()?.is_empty());
    Ok(())
}

#[tokio::test]
async fn a_new_write_invalidates_a_successful_required_command() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let model = Arc::new(|r: ModelRequest| async move {
        if r.messages.last().unwrap()["role"] == "tool" {
            return Ok(json!({"role":"assistant","content":"done"}));
        }
        Ok(batch(json!([
            {"id":"test","tool":"run_command","arguments":{"name":"check"}},
            {"id":"change","tool":"apply_patch","arguments":{"path":"a","old_text":"ready","new_text":"not ready"},"depends_on":["test"]},
            {"id":"verify","tool":"read_file","arguments":{"path":"a"},"depends_on":["change"]}
        ])))
    });
    let app = Harness::open(&state, config(), vec![], Some(model))?;
    fs::write(state.join("files/a"), "ready")?;
    let r=app.run(json!({"message":"test and change","planning":true,"required_commands":["check"],
        "required_checks":[{"tool":"read_file","arguments":{"path":"a"},"expect":{"/text":"not ready"}}]})).await?;
    let r = approve(&app, &r).await?;
    assert_eq!(r["plan"]["pending_command_checks"], 0);
    let r = approve(&app, &r).await?;
    assert_eq!(r["plan"]["checks"]["passed"], 1);
    assert_eq!(r["plan"]["pending_command_checks"], 1);
    assert_eq!(r["status"], "needs_input", "{r}");
    Ok(())
}

#[tokio::test]
async fn unsupported_report_only_gets_one_tool_free_revision_and_a_second_review() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let model = Arc::new(|r: ModelRequest| async move {
        let system = r.messages[0]["content"].as_str().unwrap();
        let last = r.messages.last().unwrap();
        if system.starts_with("CLAVIS_REWRITE_V1") {
            assert!(r.functions.is_empty());
            let data: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
            assert_eq!(data["report"], "ten files");
            return Ok(json!({"role":"assistant","content":"empty directory"}));
        }
        if system.starts_with("CLAVIS_GOAL_REVIEW_V1") {
            assert!(r.functions.is_empty());
            let data: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
            let decision = if data["proposed_answer"] == "ten files" {
                "rewrite"
            } else {
                "accept"
            };
            return Ok(
                json!({"role":"assistant","content":json!({"decision":decision,"evidence":["1:list"],"effect":"observe","reason":"folder empty"}).to_string()}),
            );
        }
        if last["role"] == "tool" {
            return Ok(json!({"role":"assistant","content":"ten files"}));
        }
        Ok(batch(
            json!([{"id":"list","tool":"list_files","arguments":{}}]),
        ))
    });
    let app = Harness::open(tmp.path().join("state"), config(), vec![], Some(model))?;
    let r = app
        .run(json!({"message":"list the workspace","planning":true}))
        .await?;
    assert_eq!(r["status"], "succeeded", "{r}");
    assert_eq!(r["reply"], "empty directory");
    assert_eq!(r["usage"], json!({"model_rounds":5,"tool_attempts":1}));
    Ok(())
}
#[tokio::test]
async fn all_host_required_writes_are_mandatory_even_when_a_read_passes() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let model = Arc::new(|r: ModelRequest| async move {
        if r.messages.last().unwrap()["role"] == "tool" {
            return Ok(json!({"role":"assistant","content":"done"}));
        }
        Ok(batch(json!([
            {"id":"a","tool":"write_file","arguments":{"path":"a","content":"done"}},
            {"id":"read","tool":"read_file","arguments":{"path":"a"},"depends_on":["a"]}
        ])))
    });
    let app = Harness::open(tmp.path().join("state"), config(), vec![], Some(model))?;
    for paths in [json!(["../file"]), json!(["a", "a"]), json!([])] {
        assert!(
            app.submit(json!({"message":"fix","planning":true,"required_changes":paths}))
                .is_err()
        );
    }
    let r=app.run(json!({"message":"fix both","planning":true,"required_changes":["a","b"],
        "required_checks":[{"tool":"read_file","arguments":{"path":"a"},"expect":{"/text":"done"}}]})).await?;
    let r = approve(&app, &r).await?;
    assert_eq!(r["plan"]["checks"]["passed"], 1);
    assert_eq!(r["plan"]["pending_changes"], 1);
    assert_eq!(r["status"], "needs_input", "{r}");
    Ok(())
}

#[tokio::test]
async fn failed_check_explains_a_repair_but_cannot_prove_its_own_success() -> Result<()> {
    for cite_success in [true, false] {
        let tmp = tempfile::tempdir()?;
        let state = tmp.path().join("state");
        let model = Arc::new(move |req: ModelRequest| async move {
            let last = req.messages.last().unwrap();
            if req.functions.is_empty() {
                let data: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
                assert_eq!(data["failed_checks"][0]["exit_code"], 1);
                assert_eq!(data["failed_checks"][0]["id"], "1:before");
                assert_eq!(data["receipts"].as_array().unwrap().len(), 2);
                let evidence = if cite_success {
                    json!(["1:before", "2:patch", "2:after"])
                } else {
                    json!(["1:before"])
                };
                return Ok(
                    json!({"role":"assistant","content":json!({"decision":"accept","effect":"mutate","reason":"test result","evidence":evidence}).to_string()}),
                );
            }
            if last["role"] == "user" {
                return Ok(batch(
                    json!([{"id":"before","tool":"run_command","arguments":{"name":"check"}}]),
                ));
            }
            if last["tool_call_id"] == "batch" {
                let mut plan = batch(json!([
                    {"id":"patch","tool":"apply_patch","arguments":{"path":"a","old_text":"pending","new_text":"ready"}},
                    {"id":"after","tool":"run_command","arguments":{"name":"check"},"depends_on":["patch"]}
                ]));
                plan["tool_calls"][0]["id"] = json!("repair");
                return Ok(plan);
            }
            Ok(json!({"role":"assistant","content":"First exit 1. Changed file and passed."}))
        });
        let app = Harness::open(&state, config(), vec![], Some(model))?;
        fs::write(state.join("files/a"), "pending")?;
        let mut r=app.run(json!({"message":"repair a","planning":true,"required_commands":["check"],"required_changes":["a"]})).await?;
        for _ in 0..3 {
            r = approve(&app, &r).await?;
        }
        assert_eq!(
            r["status"],
            if cite_success {
                "succeeded"
            } else {
                "needs_verification"
            },
            "{r}"
        );
        assert_eq!(r["plan"]["pending_changes"], 0);
        assert_eq!(r["plan"]["pending_command_checks"], 0);
    }
    Ok(())
}
