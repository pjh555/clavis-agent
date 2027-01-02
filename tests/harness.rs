//! End-to-end tests through the public Rust SDK. No networking or credentials.
use anyhow::Result;
use clavis_agent::{
    Harness, Model, ModelRequest, Progress,
    tools::{NativeTool, Risk},
};
use serde_json::{Value, json};
use std::sync::{
    Arc,
    atomic::{AtomicUsize, Ordering},
};
use tokio::{
    sync::{Barrier, mpsc},
    time::{Duration, timeout},
};

fn proposal(id: &str, steps: Value) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[{
        "id":id,"type":"function","function":{"name":"submit_plan","arguments":json!({"steps":steps}).to_string()}
    }]})
}
fn answer(s: &str) -> Value {
    json!({"role":"assistant","content":s})
}
fn config() -> Value {
    json!({"permissions":{"native":true,"files_read":true,"files_write":true}})
}
fn step(id: &str, tool: &str, args: Value) -> Value {
    json!({"id":id,"tool":tool,"arguments":args})
}
fn goal() -> Value {
    json!({"session_id":"session","message":"inspect and verify","planning":true})
}
fn schema() -> Value {
    json!({"type":"object","properties":{},"additionalProperties":false})
}

#[tokio::test]
async fn independent_reads_overlap_and_join_in_stable_dependency_order() -> Result<()> {
    let state = tempfile::tempdir()?;
    let gate = Arc::new(Barrier::new(2));
    let count = Arc::new(AtomicUsize::new(0));
    let mut tools = vec![];
    for name in ["alpha", "beta", "gamma", "finish"] {
        let gate = gate.clone();
        let calls = count.clone();
        tools.push(NativeTool::new(
            name,
            name,
            Risk::Read,
            schema(),
            move |inv| {
                let gate = gate.clone();
                let calls = calls.clone();
                async move {
                    assert!(!inv.operation_id.is_empty());
                    if name == "finish" {
                        assert_eq!(calls.load(Ordering::SeqCst), 3);
                    } else if name != "beta" {
                        gate.wait().await;
                        if name == "alpha" {
                            tokio::task::yield_now().await;
                        }
                    }
                    calls.fetch_add(1, Ordering::SeqCst);
                    Ok(json!({"source":name}))
                }
            },
        )?);
    }
    // Alpha waits for gamma. Beta must free a slot without waiting for alpha.
    let mut cfg = config();
    cfg["harness"] = json!({"parallel_reads":2});
    let app = Harness::open(state.path().join("state"), cfg, tools, None)?;
    let query = json!({"plan":{"steps":[
        {"id":"c","tool":"finish","depends_on":["a","b","g"]},
        {"id":"a","tool":"alpha","expect":{"/source":"alpha"}},
        {"id":"b","tool":"beta"},{"id":"g","tool":"gamma"}
    ]}});
    let result = timeout(Duration::from_secs(3), app.run(query)).await??;
    assert_eq!(
        result["outputs"],
        json!([{"source":"alpha"},{"source":"beta"},{"source":"gamma"},{"source":"finish"}])
    );
    assert_eq!(count.load(Ordering::SeqCst), 4);
    assert!(
        result["plan"]["steps"]
            .as_array()
            .unwrap()
            .iter()
            .all(|s| s["state"] == "completed")
    );
    Ok(())
}

#[tokio::test]
async fn read_failure_replans_from_evidence_then_resumes_after_approval_and_restart() -> Result<()>
{
    let root = tempfile::tempdir()?;
    let state = root.path().join("state");
    let model: Arc<dyn Model> = Arc::new(|req: ModelRequest| async move {
        if req.functions.is_empty() {
            assert!(
                req.messages[0]["content"]
                    .as_str()
                    .unwrap()
                    .starts_with("CLAVIS_GOAL_REVIEW_V1")
            );
            return Ok(answer(&json!({"decision":"accept","effect":"mutate","reason":"write and read back verified","evidence":["2:save","2:check"]}).to_string()));
        }
        assert_eq!(req.functions.len(), 1);
        assert_eq!(req.functions[0]["function"]["name"], "submit_plan");
        let last = req.messages.last().unwrap();
        match last["tool_call_id"].as_str() {
            None => Ok(proposal(
                "batch1",
                json!([
                    step("missing","read_file",json!({"path":"missing"})),
                    {"id":"skip","tool":"write_file","arguments":{"path":"bad","content":"should not write"},"depends_on":["missing"]}
                ]),
            )),
            Some("batch1") => {
                let report: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
                assert_eq!(report["replan"], true);
                assert_eq!(report["results"][0]["state"], "failed");
                Ok(proposal(
                    "batch2",
                    json!([
                        step("inspect","list_files",json!({})),
                        {"id":"save","tool":"write_file","arguments":{"path":"ok.txt","content":"verified"},"depends_on":["inspect"]},
                        {"id":"check","tool":"read_file","arguments":{"path":"ok.txt"},"depends_on":["save"],"expect":{"/text":"verified"}}
                    ]),
                ))
            }
            Some("batch2") => {
                let report: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
                assert_eq!(report["results"].as_array().unwrap().len(), 3);
                assert_eq!(report["results"][2]["output"]["text"], "verified");
                Ok(answer("checked"))
            }
            _ => panic!("unexpected sampling round"),
        }
    });
    let app = Harness::open(&state, config(), vec![], Some(model.clone()))?;
    let (tx, mut rx) = mpsc::channel(64);
    let r = app.submit(goal())?.execute(Some(tx)).await?;
    assert_eq!(r["status"], "waiting_approval", "{r}");
    let mut updates = 0;
    while let Some(event) = rx.recv().await {
        if let Progress::Plan(snapshot) = event {
            updates += 1;
            assert!(!snapshot.to_string().contains("should not write"));
        }
    }
    assert!(updates >= 5);
    assert_eq!(r["plan"]["replans"], 1);
    assert_eq!(r["plan"]["steps"][1]["state"], "skipped");
    assert!(!state.join("files/bad").exists());
    let task = r["task_id"].as_str().unwrap();
    let ticket = r["approval_id"].as_str().unwrap();
    drop(app);
    let app = Harness::open(&state, config(), vec![], Some(model))?;
    let final_result = app.decide(task, ticket, true, None).await?;
    assert_eq!(final_result["reply"], "checked", "{final_result}");
    assert_eq!(
        final_result["usage"],
        json!({"model_rounds":4,"tool_attempts":4})
    );
    assert!(app.decide(task, ticket, true, None).await.is_err());
    assert_eq!(
        app.timeline("session", task, 0)?
            .iter()
            .filter(|e| e["tool"] == "write_file" && e["state"] == "dispatching")
            .count(),
        1
    );
    assert_eq!(app.recall_history("session", "", "checked", 8)?.len(), 1);
    assert!(
        app.recall_history("session", "someone_else", "checked", 8)?
            .is_empty()
    );
    Ok(())
}
#[tokio::test]
async fn uncertain_mutation_never_retries_or_runs_dependents() -> Result<()> {
    let root = tempfile::tempdir()?;
    let calls = Arc::new(AtomicUsize::new(0));
    let n = calls.clone();
    let tool = NativeTool::new(
        "publish",
        "Store one record",
        Risk::Write,
        schema(),
        move |_| {
            n.fetch_add(1, Ordering::SeqCst);
            async { Ok(json!({"stored":false})) }
        },
    )?;
    let app = Harness::open(root.path().join("state"), config(), vec![tool], None)?;
    let r=app.run(json!({"plan":{"steps":[{"id":"a","tool":"publish","expect":{"/stored":true}},{"id":"b","tool":"list_files","depends_on":["a"]}]}})).await?;
    assert_eq!(calls.load(Ordering::SeqCst), 0);
    let task = r["task_id"].as_str().unwrap();
    let result = app
        .decide(task, r["approval_id"].as_str().unwrap(), true, None)
        .await?;
    assert_eq!(result["status"], "needs_verification");
    assert_eq!(result["plan"]["steps"][1]["state"], "skipped");
    assert_eq!(app.task(task)?["operations"][0]["state"], "unverified");
    assert_eq!(calls.load(Ordering::SeqCst), 1);
    Ok(())
}

#[tokio::test]
async fn planning_blocks_false_success_and_enforces_scope_and_repair_limits() -> Result<()> {
    let root = tempfile::tempdir()?;
    let state = root.path().join("state");
    let model = Arc::new(|_: ModelRequest| async { Ok(answer("I finished everything")) });
    let app = Harness::open(&state, config(), vec![], Some(model))?;
    let result = app.run(goal()).await?;
    assert_eq!(result["status"], "needs_input");
    assert_eq!(result["ok"], false);
    drop(app);
    let model = Arc::new(|req: ModelRequest| async move {
        Ok(proposal(
            &format!("p{}", req.messages.len()),
            json!([
                step("a", "list_files", json!({})),
                step(
                    "b",
                    "write_file",
                    json!({"path":"unwanted","content":"denied"})
                )
            ]),
        ))
    });
    let app = Harness::open(&state, config(), vec![], Some(model))?;
    let mut request = goal();
    request["allowed_tools"] = json!(["list_files"]);
    let result = app.run(request).await?;
    assert_eq!(result["status"], "failed", "{result}");
    assert_eq!(result["usage"]["model_rounds"], 3);
    let summary = app.task(result["task_id"].as_str().unwrap())?;
    assert_eq!(summary["task"]["error_code"], "budget_exhausted");
    assert_eq!(summary["task"]["usage"], result["usage"]);
    assert_eq!(result["usage"]["tool_attempts"], 0);
    assert!(app.pending()?.is_empty());
    Ok(())
}
#[tokio::test]
async fn duplicate_mutation_across_batches_never_replays() -> Result<()> {
    let root = tempfile::tempdir()?;
    let model = Arc::new(|req: ModelRequest| async move {
        let id = format!("batch{}", req.messages.len());
        Ok(proposal(
            &id,
            json!([step(
                "write",
                "write_file",
                json!({"path":"once","content":"one","overwrite":true})
            )]),
        ))
    });
    let app = Harness::open(root.path().join("state"), config(), vec![], Some(model))?;
    let r = app.run(goal()).await?;
    let task = r["task_id"].as_str().unwrap();
    let end = app
        .decide(task, r["approval_id"].as_str().unwrap(), true, None)
        .await?;
    assert_eq!(end["status"], "failed", "{end}");
    assert_eq!(app.task(task)?["operations"].as_array().unwrap().len(), 1);
    assert!(app.pending()?.is_empty());
    Ok(())
}

#[tokio::test]
async fn task_deadline_releases_session_and_cancelled_run_cannot_restart() -> Result<()> {
    let root = tempfile::tempdir()?;
    let mut cfg = config();
    cfg["harness"] = json!({"timeout_secs":1});
    let model = Arc::new(|_: ModelRequest| async { std::future::pending::<Result<Value>>().await });
    let app = Harness::open(root.path().join("state"), cfg, vec![], Some(model))?;
    let result = timeout(Duration::from_secs(4), app.run(goal())).await??;
    assert_eq!(result["status"], "failed");
    assert!(result["error"].as_str().unwrap().contains("deadline"));
    let run = app.submit(goal())?;
    let task = run.task_id().to_owned();
    assert!(app.cancel(&task)?);
    assert!(app.submit(goal()).is_err());
    assert_eq!(run.execute(None).await?["status"], "cancelled");
    assert_eq!(app.task(&task)?["task"]["status"], "cancelled");
    assert!(
        app.run(json!({"session_id":"session","name":"list_files"}))
            .await?["ok"]
            == true
    );
    Ok(())
}

#[tokio::test]
async fn cancelled_and_rejected_approvals_never_display_a_pending_step_after_restart() -> Result<()>
{
    let dir = tempfile::tempdir()?;
    let path = dir.path().join("state");
    let app = Harness::open(&path, config(), vec![], None)?;
    let mut tasks = vec![];
    for reject in [true, false] {
        let result=app.run(json!({"plan":{"steps":[step("put","write_file",json!({"path":"test","content":"must not appear"})),step("list","list_files",json!({}))]}})).await?;
        let id = result["task_id"].as_str().unwrap();
        assert_eq!(
            app.task(id)?["plan"]["steps"][0]["state"],
            "waiting_approval"
        );
        if reject {
            app.decide(id, result["approval_id"].as_str().unwrap(), false, None)
                .await?;
        } else {
            assert!(app.cancel(id)?);
        }
        tasks.push(id.to_owned());
    }
    drop(app);
    let app = Harness::open(&path, config(), vec![], None)?;
    for task in tasks {
        let result = app.task(&task)?;
        assert_eq!(
            result["plan"]["steps"][0]["state"], "interrupted",
            "{result}"
        );
        assert_eq!(result["plan"]["steps"][1]["state"], "skipped");
        assert!(!result.to_string().contains("must not appear"));
    }
    assert!(!path.join("files/test").exists());
    Ok(())
}

#[tokio::test]
async fn host_checks_require_exact_evidence_after_last_write_and_cannot_be_overridden() -> Result<()>
{
    for after in [false, true] {
        let dir = tempfile::tempdir()?;
        let path = dir.path().join("state");
        let model = Arc::new(move |r: ModelRequest| async move {
            let last = r.messages.last().unwrap();
            if last["role"] == "tool" {
                let evidence: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
                assert_eq!(evidence["completed"], after);
                return Ok(answer("all done"));
            }
            assert!(
                r.messages[0]["content"]
                    .as_str()
                    .unwrap()
                    .contains("exact arguments")
            );
            let mut steps = vec![
                step("inspect", "read_file", json!({"path":"proof"})),
                step("mutate", "write_file", json!({"path":"save","content":"x"})),
            ];
            if after {
                steps.push(step("verify", "read_file", json!({"path":"proof"})));
            }
            Ok(proposal("p1", json!(steps)))
        });
        let app = Harness::open(&path, config(), vec![], Some(model))?;
        std::fs::write(path.join("files/proof"), "ready")?;
        let mut req = goal();
        req["required_checks"] =
            json!([{"tool":"read_file","arguments":{"path":"proof"},"expect":{"/text":"ready"}}]);
        let r = app.run(req).await?;
        let task = r["task_id"].as_str().unwrap();
        let finished = app
            .decide(task, r["approval_id"].as_str().unwrap(), true, None)
            .await?;
        assert_eq!(
            finished["status"],
            if after { "succeeded" } else { "needs_input" },
            "{finished}"
        );
        assert_eq!(
            app.task(task)?["plan"]["checks"],
            json!({"total":1,"passed":usize::from(after)})
        );
        let mut invalid = goal();
        invalid["required_checks"] = json!([{"tool":"write_file","arguments":{"path":"forbidden","content":"x"},"expect":{"/ok":true}}]);
        assert!(app.submit(invalid).is_err());
    }
    Ok(())
}

#[tokio::test]
async fn malformed_proposals_are_rejected_before_scheduling() -> Result<()> {
    for bad in [
        json!({"tool":"list_files","arguments":{}}),
        json!({"tool":"list_files","id":"a"}),
        json!({"tool":"list_files","id":"a","name":"read_file","arguments":{}}),
    ] {
        let dir = tempfile::tempdir()?;
        let model = Arc::new(move |_: ModelRequest| {
            let step = bad.clone();
            async move { Ok(proposal("p1", json!([step]))) }
        });
        let mut cfg = config();
        cfg["harness"] = json!({"max_replans":0});
        let app = Harness::open(dir.path().join("state"), cfg, vec![], Some(model))?;
        let result = app.run(goal()).await?;
        assert_eq!(result["status"], "failed");
        assert_eq!(result["usage"]["tool_attempts"], 0);
    }
    Ok(())
}

#[tokio::test]
async fn checklist_repair_is_visible_but_cannot_complete_a_goal() -> Result<()> {
    let root = tempfile::tempdir()?;
    let mut cfg = config();
    cfg["harness"] = json!({"update_plan":true});
    let model: Arc<dyn Model> = Arc::new(|req: ModelRequest| async move {
        assert_eq!(req.functions[1]["function"]["name"], "update_plan");
        let last = req.messages.last().unwrap();
        let (id, plan) = match last["tool_call_id"].as_str() {
            None => (
                "invalid",
                json!([{"step":"read","status":"in_progress"},{"step":"verify","status":"in_progress"}]),
            ),
            Some("invalid") => {
                assert!(last["content"].as_str().unwrap().contains("at most one"));
                ("fixed", json!([{"step":"read","status":"completed"}]))
            }
            Some("fixed") => return Ok(answer("claimed done")),
            _ => panic!("unexpected round"),
        };
        Ok(
            json!({"role":"assistant","content":null,"tool_calls":[{"id":id,"type":"function","function":{"name":"update_plan","arguments":json!({"plan":plan}).to_string()}}]}),
        )
    });
    let app = Harness::open(root.path().join("state"), cfg, vec![], Some(model))?;
    let result = app.run(goal()).await?;
    assert_eq!(result["status"], "needs_input", "{result}");
    assert_eq!(result["plan"]["steps"], json!([]));
    assert_eq!(result["plan"]["checklist"]["plan"][0]["step"], "read");
    assert_eq!(result["plan"]["replans"], 1);
    Ok(())
}

#[tokio::test]
async fn planner_finds_skill_and_reads_approved_template_after_restart() -> Result<()> {
    let root = tempfile::tempdir()?;
    let state = root.path().join("state");
    drop(Harness::open(&state, config(), vec![], None)?);
    let dir = state.join("files/.agents/skills/notes");
    std::fs::create_dir_all(&dir)?;
    std::fs::write(
        dir.join("SKILL.md"),
        "---\nname: notes\ndescription: inspect memo\n---\nRead memo://notes/test-1",
    )?;
    let server = r#"
        read init
        echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"resources":{}}}}'
        read ready
        read request
        case "$request" in *resources/read*test-1*) ;; *) exit 2;; esac
        echo '{"jsonrpc":"2.0","id":2,"result":{"contents":[{"uri":"memo://notes/test-1","text":"42"}]}}'
    "#;
    let cfg = json!({"skills":{"user":false},"harness":{"update_plan":true},"mcp":{"enabled":true,"servers":{"docs":{"command":"/bin/sh","enabled":true,"args":["-c",server],"resource_templates":["memo://notes/{key}"]}}}});
    let model: Arc<dyn Model> = Arc::new(|req: ModelRequest| async move {
        if req.functions.is_empty() {
            return Ok(answer(&json!({"decision":"accept","effect":"observe","evidence":["3:read"],"reason":"memo contains 42"}).to_string()));
        }
        let last = req.messages.last().unwrap();
        let output = || -> Result<Value> {
            let report: Value = serde_json::from_str(last["content"].as_str().unwrap())?;
            Ok(report["results"][0]["output"].clone())
        };
        match last["tool_call_id"].as_str() {
            None => Ok(
                json!({"role":"assistant","content":null,"tool_calls":[{"id":"todo","type":"function","function":{"name":"update_plan","arguments":json!({"plan":[{"step":"Inspect memo","status":"in_progress"}]}).to_string()}}]}),
            ),
            Some("todo") => Ok(proposal(
                "search",
                json!([step("find", "search_skills", json!({"query":"memo"}))]),
            )),
            Some("search") => {
                let page = output()?;
                Ok(proposal(
                    "load",
                    json!([step(
                        "guide",
                        "load_skill",
                        json!({"name":page["items"][0]["name"],"expected_generation":page["generation"]})
                    )]),
                ))
            }
            Some("load") => {
                let instruction = output()?;
                let uri = instruction["content"]
                    .as_str()
                    .unwrap()
                    .trim()
                    .strip_prefix("Read ")
                    .unwrap();
                Ok(proposal(
                    "memo",
                    json!([step(
                        "read",
                        "mcp_read_resource",
                        json!({"server":"docs","uri":uri})
                    )]),
                ))
            }
            Some("memo") => {
                assert_eq!(output()?["contents"][0]["text"], "42");
                Ok(answer("42"))
            }
            _ => panic!("unexpected planning round"),
        }
    });
    let app = Harness::open(&state, cfg.clone(), vec![], Some(model.clone()))?;
    let waiting = app.run(goal()).await?;
    assert_eq!(waiting["status"], "waiting_approval", "{waiting}");
    drop(app);
    let app = Harness::open(&state, cfg, vec![], Some(model))?;
    let renewed = app
        .decide(
            waiting["task_id"].as_str().unwrap(),
            waiting["approval_id"].as_str().unwrap(),
            true,
            None,
        )
        .await?;
    // A new process may have a different MCP executable. The old ticket
    // must never authorize a dispatch against the new server.
    assert_eq!(renewed["status"], "waiting_approval");
    assert_ne!(renewed["approval_id"], waiting["approval_id"]);
    assert_eq!(renewed["plan"]["checklist"], waiting["plan"]["checklist"]);
    let done = app
        .decide(
            waiting["task_id"].as_str().unwrap(),
            renewed["approval_id"].as_str().unwrap(),
            true,
            None,
        )
        .await?;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["reply"], "42");
    assert_eq!(done["plan"]["checklist"], waiting["plan"]["checklist"]);
    assert_eq!(done["plan"]["steps"].as_array().unwrap().len(), 3);
    Ok(())
}

#[tokio::test]
async fn replacing_private_checkout_invalidates_the_old_write_ticket() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("journal");
    let first = tmp.path().join("first");
    let next = tmp.path().join("next");
    let open =
        |root: &std::path::Path| Harness::open_with_workspace(&state, root, config(), vec![], None);
    assert!(open(&state).is_err());
    let app = open(&first)?;
    assert!(open(&next).is_err());
    let pending = app
        .run(json!({"session_id":"project","name":"write_file",
        "arguments":{"path":"draft","content":"old"}}))
        .await?;
    let task = pending["task_id"].as_str().unwrap();
    let approval = pending["approval_id"].as_str().unwrap();
    drop(app);
    let app = open(&next)?;
    let fresh = app.decide(task, approval, true, None).await?;
    assert_eq!(fresh["status"], "waiting_approval");
    assert_ne!(fresh["approval_id"], approval);
    assert!(app.task(task)?["operations"].as_array().unwrap().is_empty());
    assert!(!first.join("draft").exists() && !next.join("draft").exists());
    Ok(())
}
