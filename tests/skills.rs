//! Exercise the skill projection through the public SDK and the shipped daemon.
use anyhow::{Context, Result, ensure};
use clavis_agent::{Harness, ModelRequest};
use serde_json::{Value, json};
use std::{fs, path::Path, sync::Arc, time::Duration};

fn install(root: &Path, name: &str, marker: &str) -> Result<()> {
    let dir = root.join(".agents/skills").join(name);
    fs::create_dir_all(dir.join("references"))?;
    fs::write(
        dir.join("SKILL.md"),
        format!("---\nname: {name}\ndescription: Summarize weekly notes\n---\n{marker}"),
    )?;
    fs::write(dir.join("references/example.txt"), "an example")?;
    Ok(())
}

#[tokio::test]
async fn explicit_skill_text_is_scoped_to_authorized_requests_and_not_saved_in_history()
-> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let config = json!({"skills":{"user":false},"memory":{"enabled":false}});
    drop(Harness::open(&state, config.clone(), vec![], None)?);
    install(&state.join("files"), "weekly", "instruction-marker")?;
    let model = Arc::new(|req: ModelRequest| async move {
        let request = json!(req.messages).to_string();
        assert!(
            !req.messages[0]["content"]
                .as_str()
                .unwrap()
                .contains("instruction-marker")
        );
        let last = req.messages.last().unwrap()["content"].as_str().unwrap();
        if last.starts_with("explicit") {
            assert!(last.contains("instruction-marker"));
        } else if last.starts_with("summary") {
            assert!(last.contains("Summarize weekly notes"));
            assert!(!request.contains("instruction-marker"));
        } else {
            assert!(!request.contains("instruction-marker"));
            assert!(!request.contains("Summarize weekly notes"));
        }
        Ok(json!({"role":"assistant","content":"ok"}))
    });
    let app = Harness::open(state, config, vec![], Some(model))?;
    for req in [
        json!({"message":"explicit $weekly","session_id":"dialog"}),
        json!({"message":"summary","session_id":"dialog"}),
        json!({"message":"restricted $weekly","allowed_tools":[],"session_id":"dialog"}),
    ] {
        let reply = app.run(req).await?;
        assert_eq!(reply["status"], "succeeded", "{reply}");
    }
    let result=app.run(json!({"name":"read_skill_resource","arguments":{"name":"weekly","path":"references/example.txt"}})).await?;
    assert_eq!(result["output"]["content"], "an example");
    Ok(())
}

#[tokio::test]
async fn implicit_skill_request_gets_a_body_only_after_the_load_tool_call() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let config = json!({"skills":{"user":false}});
    drop(Harness::open(&state, config.clone(), vec![], None)?);
    install(&state.join("files"), "weekly", "instruction-marker")?;
    let model = Arc::new(|req: ModelRequest| async move {
        let last = req.messages.last().unwrap();
        if last["role"] == "tool" {
            assert_eq!(last["tool_call_id"], "get-weekly");
            assert!(
                last["content"]
                    .as_str()
                    .unwrap()
                    .contains("instruction-marker")
            );
            return Ok(json!({"role":"assistant","content":"selected weekly"}));
        }
        let input = last["content"].as_str().unwrap();
        assert!(input.contains("Summarize weekly notes"));
        assert!(!input.contains("instruction-marker"));
        Ok(json!({"role":"assistant","content":null,"tool_calls":[{
            "id":"get-weekly","type":"function","function":{"name":"load_skill","arguments":json!({"name":"weekly"}).to_string()}
        }]}))
    });
    let app = Harness::open(state, config, vec![], Some(model))?;
    let response = app
        .run(json!({"message":"summarize the last week"}))
        .await?;
    assert_eq!(response["reply"], "selected weekly");
    assert_eq!(response["usage"]["tool_attempts"], 1);
    Ok(())
}

#[tokio::test]
async fn daemon_lists_user_skill_metadata_and_preserves_template_fallback() -> Result<()> {
    let home = tempfile::tempdir()?;
    install(home.path(), "weekly", "private-body")?;
    let state = home.path().join("state");
    let cfg = home.path().join("config.json");
    let socket = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let port = socket.local_addr()?.port();
    fs::write(&cfg, json!({"port":port}).to_string())?;
    drop(socket);
    let mut daemon = tokio::process::Command::new(env!("CARGO_BIN_EXE_clavis-agentd"))
        .kill_on_drop(true)
        .env("CLAVIS_AGENT_CONFIG", cfg)
        .env("CLAVIS_AGENT_STATE", &state)
        .env("HOME", home.path())
        .env("TOKIO_WORKER_THREADS", "2")
        .stdout(std::process::Stdio::null())
        .spawn()?;
    let client = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(3))
        .build()?;
    let addr = format!("http://127.0.0.1:{port}");
    for _ in 0..150 {
        if client.get(format!("{addr}/health")).send().await.is_ok() {
            break;
        }
        ensure!(daemon.try_wait()?.is_none(), "daemon startup failed");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let token = fs::read_to_string(state.join("api-token"))?;
    let list: Value = client
        .get(format!("{addr}/v1/skills"))
        .bearer_auth(token.trim())
        .send()
        .await?
        .error_for_status()?
        .json()
        .await?;
    let entries = list["skills"].as_array().context("no catalog")?;
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["name"], "weekly");
    assert_eq!(entries[0]["source"], "user");
    assert!(!list.to_string().contains("private-body"));
    let post = |route: &str, body: Value| {
        client
            .post(format!("{addr}/v1/{route}"))
            .bearer_auth(token.trim())
            .json(&body)
            .send()
    };
    post(
        "skills/create",
        json!({"name":"db-note","content":"existing-template"}),
    )
    .await?
    .error_for_status()?;
    for (name, expected) in [("weekly", "private-body"), ("db-note", "existing-template")] {
        let value: Value = post(
            "tools/call",
            json!({"name":"load_skill","arguments":{"name":name}}),
        )
        .await?
        .error_for_status()?
        .json()
        .await?;
        assert_eq!(value["output"]["content"], expected);
    }
    assert_eq!(
        client
            .post(format!("{addr}/v1/skills/refresh"))
            .json(&json!({}))
            .send()
            .await?
            .status(),
        401
    );
    post(
        "aif/tool-permissions",
        json!({"tool":"load_skill","mode":"ask_first_time"}),
    )
    .await?
    .error_for_status()?;
    let body = json!({"name":"load_skill","arguments":{"name":"weekly"}});
    let pending: Value = post("tools/call", body.clone()).await?.json().await?;
    assert_eq!(pending["status"], "waiting_approval", "{pending}");
    install(home.path(), "weekly", "version-two")?;
    let refreshed: Value = post("skills/refresh", json!({}))
        .await?
        .error_for_status()?
        .json()
        .await?;
    assert_eq!(refreshed["updated"], json!(["weekly"]));
    let resume = format!("aif/tasks/{}/resume", pending["task_id"].as_str().unwrap());
    let second: Value = post(&resume, json!({"approval_id":pending["approval_id"]}))
        .await?
        .json()
        .await?;
    assert_eq!(second["status"], "waiting_approval", "{second}");
    assert_ne!(second["approval_id"], pending["approval_id"]);
    assert!(!second.to_string().contains("version-two"));
    let approved: Value = post(&resume, json!({"approval_id":second["approval_id"]}))
        .await?
        .json()
        .await?;
    assert_eq!(approved["output"]["content"], "version-two", "{approved}");
    assert_eq!(approved["output"]["generation"], refreshed["generation"]);
    let granted: Value = post("tools/call", body.clone()).await?.json().await?;
    assert_eq!(granted["status"], "succeeded");
    // Failed refresh preserves both the active generation and grants.
    install(home.path(), "bad", "")?;
    assert!(
        !post("skills/refresh", json!({}))
            .await?
            .status()
            .is_success()
    );
    let kept: Value = post("tools/call", body.clone()).await?.json().await?;
    assert_eq!(kept["output"]["generation"], refreshed["generation"]);
    fs::remove_dir_all(home.path().join(".agents/skills/bad"))?;
    install(home.path(), "weekly", "version-three")?;
    post("skills/refresh", json!({}))
        .await?
        .error_for_status()?;
    let changed: Value = post("tools/call", body).await?.json().await?;
    assert_eq!(changed["status"], "waiting_approval", "{changed}");
    assert!(!changed.to_string().contains("version-three"));
    daemon.kill().await?;
    Ok(())
}

#[tokio::test]
async fn refreshing_sdk_publishes_a_consistent_catalog_body_and_resource_version() -> Result<()> {
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let root = state.join("files");
    let app = Harness::open(
        &state,
        json!({"skills":{"user":false,"disabled_names":["hidden"]}}),
        vec![],
        None,
    )?;
    install(&root, "weekly", "first")?;
    install(&root, "hidden", "disabled")?;
    assert!(app.skills()?.is_empty());
    let added = app.refresh_skills().await?;
    assert_eq!(added["added"], json!(["weekly"]));
    assert_eq!(added["file_count"], 1);
    assert!(!added.to_string().contains("first"));
    let skill = root.join(".agents/skills/weekly");
    let load = json!({"name":"load_skill","arguments":{"name":"weekly"}});
    let resource = json!({"name":"read_skill_resource","arguments":{"name":"weekly","path":"references/example.txt"}});
    let package = app.run(load.clone()).await?;
    assert_eq!(package["output"]["content"], "first");
    assert_eq!(package["output"]["generation"], added["generation"]);
    assert_eq!(
        app.run(resource.clone()).await?["output"]["generation"],
        added["generation"]
    );
    install(&root, "weekly", "second")?;
    assert_ne!(app.run(load.clone()).await?["status"], "succeeded");
    let replaced = app.refresh_skills().await?;
    assert_eq!(replaced["updated"], json!(["weekly"]));
    assert_ne!(replaced["generation"], added["generation"]);
    assert_eq!(app.skills()?[0]["generation"], replaced["generation"]);
    assert_eq!(app.run(load.clone()).await?["output"]["content"], "second");

    for mut request in [load.clone(), resource.clone()] {
        request["arguments"]["expected_generation"] = added["generation"].clone();
        assert_ne!(app.run(request.clone()).await?["status"], "succeeded");
        request["arguments"]["expected_generation"] = replaced["generation"].clone();
        assert_eq!(app.run(request).await?["status"], "succeeded");
    }
    // The manifest's policy is part of the package generation too.
    fs::create_dir(skill.join("agents"))?;
    fs::write(
        skill.join("agents/openai.yaml"),
        "policy:\n  allow_implicit_invocation: false",
    )?;
    assert_ne!(app.run(resource).await?["status"], "succeeded");
    assert_eq!(app.refresh_skills().await?["updated"], json!(["weekly"]));
    assert_eq!(app.skills()?[0]["allow_implicit_invocation"], false);
    fs::remove_dir_all(skill)?;
    assert_eq!(app.refresh_skills().await?["removed"], json!(["weekly"]));
    assert!(app.skills()?.is_empty());
    assert_ne!(app.run(load).await?["status"], "succeeded");
    Ok(())
}

#[tokio::test]
async fn invalid_refresh_is_atomic_and_cannot_change_security_boundaries() -> Result<()> {
    use std::os::unix::fs::symlink;
    let tmp = tempfile::tempdir()?;
    let state = tmp.path().join("state");
    let workspace = state.join("files");
    let extra = tmp.path().join("configured");
    install(&extra, "trusted", "original")?;
    let path = extra.join(".agents/skills");
    let cfg = json!({"skills":{"roots":[path],"user":false}});
    let app = Harness::open(&state, cfg, vec![], None)?;
    let original = app.skills()?;
    install(&workspace, "new", "future")?;
    fs::create_dir(path.join("malformed"))?;
    fs::write(path.join("malformed/SKILL.md"), "invalid front matter")?;
    assert!(app.refresh_skills().await.is_err());
    assert_eq!(app.skills()?, original);
    fs::remove_dir_all(path.join("malformed"))?;
    fs::rename(&path, extra.join("moved"))?;
    assert!(app.refresh_skills().await.is_err());
    symlink(extra.join("moved"), &path)?;
    assert!(app.refresh_skills().await.is_err());
    assert_eq!(app.skills()?, original);
    fs::remove_file(&path)?;
    fs::rename(extra.join("moved"), &path)?;
    let link = path.join("untrusted");
    symlink(workspace.join(".agents/skills/new"), &link)?;
    assert!(app.refresh_skills().await.is_err());
    fs::remove_file(link)?;
    assert_eq!(app.refresh_skills().await?["added"], json!(["new"]));
    assert_eq!(app.skills()?.len(), 2);
    drop(app);
    let app = Harness::open(
        &state,
        json!({"permissions":{"skills":false}}),
        vec![],
        None,
    )?;
    assert!(app.refresh_skills().await.is_err());
    assert!(app.skills()?.is_empty());
    Ok(())
}

#[tokio::test]
async fn skill_browser_paginates_pinned_directories_without_loading_or_running_resources()
-> Result<()> {
    use std::os::unix::fs::symlink;
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let cfg = json!({"skills":{"user":false},"memory":{"enabled":false}});
    drop(Harness::open(&state, cfg.clone(), vec![], None)?);
    let root = state.join("files");
    install(&root, "weekly", "body-marker")?;
    let pkg = root.join(".agents/skills/weekly");
    let refs = pkg.join("references");
    fs::create_dir(refs.join("资料"))?;
    fs::write(refs.join("资料/规则.md"), "private-marker")?;
    fs::write(refs.join(".hidden"), "hidden-marker")?;
    fs::write(refs.join("huge"), vec![0u8; 65537])?;
    fs::write(pkg.join("unlisted"), "outside")?;
    fs::hard_link(pkg.join("unlisted"), refs.join("hard-link"))?;
    symlink(&root, refs.join("outside"))?;
    symlink(pkg.join("unlisted"), refs.join("link-file"))?;
    fs::create_dir(pkg.join("scripts"))?;
    fs::write(pkg.join("scripts/example.sh"), "exit 1")?;
    let app = Harness::open(state, cfg, vec![], None)?;
    let generation = app.skills()?[0]["generation"].clone();
    let list = |args: Value| json!({"name":"list_skill_resources","arguments":args});
    let mut args = json!({"name":"weekly","limit":1,"expected_generation":generation});
    let page = app.run(list(args.clone())).await?["output"].clone();
    assert_eq!(
        page["entries"],
        json!([{"name":"example.txt","kind":"file","bytes":10}])
    );
    assert_eq!(page["untrusted"], true);
    assert_eq!(page["generation"], generation);
    assert_eq!(page["next_after"], "example.txt");
    args["after"] = page["next_after"].clone();
    let next = app.run(list(args.clone())).await?["output"].clone();
    assert_eq!(
        next["entries"],
        json!([{"name":"资料","kind":"directory","bytes":null}])
    );
    assert!(next["next_after"].is_null());
    let nested = app
        .run(list(json!({"name":"weekly","directory":"references/资料"})))
        .await?;
    assert_eq!(nested["output"]["entries"][0]["name"], "规则.md");
    assert!(!nested.to_string().contains("private-marker"));
    let body=app.run(json!({"name":"read_skill_resource","arguments":{"name":"weekly","path":"references/资料/规则.md","expected_generation":generation}})).await?;
    assert_eq!(body["output"]["content"], "private-marker");
    let scripts = app
        .run(list(json!({"name":"weekly","directory":"scripts"})))
        .await?;
    assert_eq!(scripts["output"]["entries"][0]["name"], "example.sh");
    for bad in [
        "references/outside",
        "references/..",
        "references//资料",
        "/tmp",
        "agents",
        "references/.hidden",
    ] {
        let refused = app
            .run(list(json!({"name":"weekly","directory":bad})))
            .await?;
        assert_ne!(refused["status"], "succeeded", "{bad}: {refused}");
    }
    app.refresh_skills().await?;
    assert_ne!(app.run(list(args)).await?["status"], "succeeded");
    Ok(())
}

#[tokio::test]
async fn skill_interface_hints_stay_out_of_selected_prompt_and_resource_authority() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let cfg = json!({"skills":{"user":false}});
    drop(Harness::open(&state, cfg.clone(), vec![], None)?);
    let root = state.join("files");
    install(&root, "weekly", "body-marker")?;
    let agents = root.join(".agents/skills/weekly/agents");
    fs::create_dir(&agents)?;
    fs::write(
        agents.join("openai.yaml"),
        "interface:\n  display_name: 周报\n  default_prompt: untrusted-example\n",
    )?;
    let model = Arc::new(|req: ModelRequest| async move {
        let text = json!(req.messages).to_string();
        assert!(text.contains("body-marker"));
        assert!(!text.contains("untrusted-example"));
        Ok(json!({"role":"assistant","content":"ok"}))
    });
    let app = Harness::open(&state, cfg, vec![], Some(model))?;
    let skill = &app.skills()?[0];
    assert_eq!(skill["display_name"], "周报");
    assert_eq!(skill["default_prompt"], "untrusted-example");
    assert_eq!(
        app.run(json!({"message":"$weekly"})).await?["status"],
        "succeeded"
    );
    let denied=app.run(json!({"name":"list_skill_resources","arguments":{"name":"weekly"},"allowed_tools":["load_skill"]})).await;
    assert!(!denied.is_ok_and(|v| v["status"] == "succeeded"));
    let app = Harness::open(
        dir.path().join("other"),
        json!({"permissions":{"skills":false}}),
        vec![],
        None,
    )?;
    assert!(
        !app.tools()?
            .iter()
            .any(|t| t["name"] == "list_skill_resources")
    );
    Ok(())
}

#[tokio::test]
async fn search_then_load_is_generation_bound_and_scoped() -> Result<()> {
    let dir = tempfile::tempdir()?;
    let state = dir.path().join("state");
    let cfg = json!({"skills":{"user":false}});
    drop(Harness::open(&state, cfg.clone(), vec![], None)?);
    install(&state.join("files"), "weekly", "private-marker")?;
    let app = Harness::open(&state, cfg, vec![], None)?;
    let mut request = json!({"name":"search_skills","arguments":{"query":"NOTES"}});
    let found = app.run(request.clone()).await?;
    assert_eq!(found["output"]["items"][0]["name"], "weekly", "{found}");
    assert!(!found.to_string().contains("private-marker"));
    let load = json!({"name":"load_skill","arguments":{"name":"weekly","expected_generation":found["output"]["generation"]}});
    assert_eq!(
        app.run(load.clone()).await?["output"]["content"],
        "private-marker"
    );
    app.refresh_skills().await?;
    assert_ne!(app.run(load).await?["status"], "succeeded");
    request["allowed_tools"] = json!(["load_skill"]);
    assert!(
        !app.run(request)
            .await
            .is_ok_and(|v| v["status"] == "succeeded")
    );
    Ok(())
}
