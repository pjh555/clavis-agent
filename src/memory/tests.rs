use super::*;

fn prepare(config: Value) -> Result<(tempfile::TempDir, crate::runtime::App)> {
    let dir = tempfile::tempdir()?;
    let rt = Runtime::new(config, dir.path(), &dir.path().join("files"))?;
    Ok((dir, rt))
}

#[test]
fn live_policy_and_agent_scope_gate_tools_and_implicit_recall() -> Result<()> {
    let (_dir, rt) = prepare(json!({"memory":{"auto_recall":true}}))?;
    rt.db.put(
        "agent",
        "worker",
        &json!({"enabled":true,"memory_namespace":"work"}),
    )?;
    for (agent, value) in [
        ("", "root data"),
        ("other", "foreign data"),
        ("worker", "my data"),
    ] {
        rt.memory_request(
            "write",
            &json!({"agent_id":agent,"namespace":"work","key":"Rust","value":value}),
        )?;
    }
    let base = json!({"agent_id":"worker","message":"Rust"});
    let mut request = base.clone();
    request["memory_namespace"] = json!("work");
    let w = rt.prepare(&request, Default::default())?;
    let visible = |w: &Work| -> Result<bool> {
        let mut messages = w.messages.clone();
        rt.project_memory(w, &mut messages, &[])?;
        assert!(!json!(messages).to_string().contains("foreign data"));
        assert!(!json!(messages).to_string().contains("root data"));
        Ok(json!(messages).to_string().contains("my data"))
    };
    assert!(visible(&w)?);
    assert!(!visible(&rt.prepare(&base, Default::default())?)?);
    let read = Action::parse(&json!({"name":"recall_memory","args":{"query":"Rust"}}))?;
    assert!(rt.can_run_now(&w, &read)?);
    assert_eq!(rt.memory_tool(&w, &read)?["items"][0]["value"], "my data");
    for violation in [
        json!({"name":"recall_memory","args":{"query":"Rust","namespace":"knowledge"}}),
        json!({"name":"recall_memory","args":{"query":"Rust","agent_id":"other"}}),
        json!({"name":"remember","args":{"key":"k","value":"password: fake"}}),
    ] {
        assert!(rt.checked(&w, &Action::parse(&violation)?).is_err());
    }
    request["memory_namespace"] = json!("other");
    assert!(rt.prepare(&request, Default::default()).is_err());
    rt.set_permission(&json!({"tool":"remember","mode":"always_allow"}))?;
    let write = Action::parse(&json!({"name":"remember","args":{"key":"k","value":"fact"}}))?;
    assert!(!rt.can_run_now(&w, &write)?);
    for (policy, allowed) in [
        ("ask_every_time", false),
        ("deny", false),
        ("always_allow", true),
    ] {
        rt.set_permission(&json!({"tool":"recall_memory","mode":policy}))?;
        assert_eq!(visible(&w)?, allowed);
    }
    rt.db.put(
        "agent",
        "worker",
        &json!({"denied_tools":["recall_memory"]}),
    )?;
    assert!(!visible(&w)?);
    Ok(())
}

#[test]
fn no_implicit_recall_when_off_or_budget_exhausted() -> Result<()> {
    for cfg in [
        json!({}),
        json!({"memory":{"auto_recall":true},"permissions":{"memory":false}}),
        json!({"memory":{"auto_recall":true},"context":{"max_bytes":1024}}),
    ] {
        let (_dir, rt) = prepare(cfg)?;
        rt.memory_request("write", &json!({"key":"Rust","value":"cargo build"}))?;
        let w = rt.prepare(
            &json!({"memory_namespace":"knowledge","message":"Rust"}),
            Default::default(),
        )?;
        let mut messages = w.messages.clone();
        rt.project_memory(
            &w,
            &mut messages,
            &[json!({"placeholder":"x".repeat(1024)})],
        )?;
        assert_eq!(messages, w.messages);
    }
    for cfg in [
        json!({"memory":{"max_bytes":127}}),
        json!({"memory":{"max_items":17}}),
        json!({"memory":{"auto_recall":"true"}}),
    ] {
        assert!(validate_config(&cfg).is_err());
    }
    Ok(())
}

#[test]
fn legacy_rows_get_an_editable_version_and_credentials_never_surface() -> Result<()> {
    let (_dir, rt) = prepare(json!({}))?;
    for (key, value) in [("ok", "visible"), ("bad", "Bearer fake")] {
        let record =
            json!({"key":key,"namespace":"knowledge","value":value,"expires_at":0,"updated_at":10});
        rt.db.exec(
            "INSERT INTO memory(ns,key,body,expires) VALUES('knowledge',?,?,0)",
            rusqlite::params![key, record.to_string()],
        )?;
    }
    let rows = rt.memory_request("recall", &json!({}))?;
    assert_eq!(rows["items"].as_array().unwrap().len(), 1);
    assert_eq!(rows["items"][0]["version"], "legacy");
    let pinned = rt.memory_request("pin", &json!({"key":"ok","expected_version":"legacy"}))?;
    assert_ne!(pinned["record"]["version"], "legacy");
    assert!(
        !rt.memory_request("export", &json!({}))?
            .to_string()
            .contains("Bearer fake")
    );
    assert_eq!(
        rt.memory_request("expire", &json!({"ttl_days":1}))?["removed"],
        1
    );
    Ok(())
}

#[test]
fn default_namespace_cannot_be_redirected_after_admission() -> Result<()> {
    let (_dir, rt) = prepare(json!({}))?;
    rt.db.put("agent", "owner", &json!({"enabled":true}))?;
    let request = json!({"agent_id":"owner","message":"remember this"});
    let w = rt.prepare(&request, Default::default())?;
    assert_eq!(w.scope.memory_namespace.as_deref(), Some("knowledge"));
    assert!(!w.scope.recall_requested);
    rt.db
        .put("agent", "owner", &json!({"memory_namespace":"project"}))?;
    let action = Action::parse(&json!({"name":"remember","args":{"key":"key","value":"fact"}}))?;
    assert!(rt.checked(&w, &action).is_err());
    assert!(rt.memory_tool(&w, &action).is_err());
    let next = rt.prepare(&request, Default::default())?;
    assert_eq!(next.scope.memory_namespace.as_deref(), Some("project"));
    assert!(!next.scope.recall_requested);
    Ok(())
}
