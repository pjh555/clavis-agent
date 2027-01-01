use super::*;

const HELLO: &str = r#"
    set -e
    read init
    echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"prompts":{"listChanged":true}}}}'
    read ready
    read request
"#;

fn prompts(script: &str) -> Value {
    json!({"mcp":{"enabled":true,"servers":{"templates":{
        "enabled":true,"command":"/bin/sh","args":["-c",script],"persistent":true,
        "prompts":{"review":{"required":["code"],"optional":["locale"]},"help":{}}
    }}}})
}

#[test]
fn closed_prompt_rules_are_checked_before_any_connection() -> Result<()> {
    let root = tempdir()?;
    let mut cfg = prompts("exit 2");
    cfg["mcp"]["servers"]["other"] = json!({"enabled":true,"command":"/bin/false",
        "prompts":{"review":{"optional":["note"]}}});
    let local = Local::new(root.path().into(), &cfg)?;
    assert_eq!(
        local
            .tools()
            .iter()
            .filter(|s| s["permission"] == "mcp")
            .count(),
        2
    );
    local.validate_mcp_call(
        "mcp_get_prompt",
        &json!({"server":"templates","name":"help"}),
    )?;
    local.validate_mcp_call(
        "mcp_get_prompt",
        &json!({"server":"templates","name":"review","arguments":{"code":"中文","locale":"zh"}}),
    )?;
    for args in [
        json!({"server":"templates","name":"review"}),
        json!({"server":"templates","name":"missing"}),
        json!({"server":"templates","name":"help","arguments":{"code":"x"}}),
        json!({"server":"other","name":"review","arguments":{"code":"x"}}),
        json!({"server":"templates","name":"review","arguments":{"code":"x","note":"y"}}),
        json!({"server":"templates","name":"review","arguments":{"code":true}}),
        json!({"server":"templates","name":"review","arguments":{"code":"x".repeat(4097)}}),
        json!({"server":"templates","name":"review","arguments":{"code":"a\0b"}}),
        json!({"server":"templates","name":"help","unknown":true}),
        json!({"server":"templates","name":"help","arguments":null}),
    ] {
        assert!(local.validate_mcp_call("mcp_get_prompt", &args).is_err());
    }
    for name in [
        "mcp_list_tools",
        "mcp_list_resources",
        "mcp__templates__review",
    ] {
        assert!(
            local
                .validate_mcp_call(name, &json!({"server":"templates"}))
                .is_err()
        );
    }
    for bad in [
        json!({"bad name":{}}),
        json!({"ok":{"required":["k","k"]}}),
        json!({"ok":{"required":["k"],"optional":["k"]}}),
        json!({"ok":{"extra":"x"}}),
        json!({"ok":{"required":(0..33).map(|i|i.to_string()).collect::<Vec<_>>()}}),
    ] {
        cfg["mcp"]["servers"]["templates"]["prompts"] = bad;
        assert!(Local::new(root.path().into(), &cfg).is_err());
    }
    Ok(())
}

#[tokio::test]
async fn stdio_filters_prompt_pages_and_tracks_list_changes() -> Result<()> {
    let root = tempdir()?;
    let script = format!(
        "{HELLO}{}",
        r#"
        case "$request" in *'"method":"prompts/list"'*) ;; *) exit 2 ;; esac
        echo '{"jsonrpc":"2.0","id":2,"result":{"prompts":[{"name":"hidden"},{"name":"help"}],"nextCursor":"continue"}}'
        read request
        case "$request" in *'"cursor":"continue"'*) ;; *) exit 3 ;; esac
        echo '{"jsonrpc":"2.0","method":"notifications/prompts/list_changed"}'
        echo '{"jsonrpc":"2.0","id":3,"result":{"prompts":[{"name":"review","arguments":[{"name":"code","required":true},{"name":"locale"},{"name":"hidden"}]}]}}'
        read request
        echo '{"jsonrpc":"2.0","id":4,"result":{"prompts":[{"name":"help"}]}}'
        read request
        case "$request" in *'"method":"prompts/get"'*'"name":"help"'*) ;; *) exit 4 ;; esac
        echo '{"jsonrpc":"2.0","id":5,"result":{"_meta":{"hidden":true},"messages":[{"role":"user","content":{"type":"text","text":"Review.","_meta":{"hidden":1}}},{"role":"assistant","content":{"type":"text","text":"OK"}}]}}'
        read done
    "#
    );
    let local = Local::new(root.path().into(), &prompts(&script))?;
    assert_eq!(local.mcp_status()[0]["prompt_count"], 2);
    let query = json!({"server":"templates"});
    let list = local.call("s", "mcp_list_prompts", query.clone()).await?;
    assert_eq!(list["untrusted"], true);
    assert_eq!(list["stale"], true);
    assert_eq!(list["prompts"].as_array().unwrap().len(), 2);
    assert_eq!(list["prompts"][1]["arguments"][0]["required"], true);
    assert!(!list.to_string().contains("hidden"));
    let info = &local.mcp_sessions()["sessions"][0]["discovery"];
    assert_eq!(info["prompts"]["changes"], 1);
    assert_eq!(info["prompts"]["stale"], true);
    assert_eq!(info["tools"]["stale"], false);
    local.call("s", "mcp_list_prompts", query).await?;
    let result = local
        .call(
            "s",
            "mcp_get_prompt",
            json!({"server":"templates","name":"help"}),
        )
        .await?;
    assert_eq!(result["messages"][1]["content"]["text"], "OK");
    assert_eq!(result["untrusted"], true);
    assert!(!result.to_string().contains("hidden"));
    let info = &local.mcp_sessions()["sessions"][0]["discovery"]["prompts"];
    assert_eq!(
        *info,
        json!({"changes":1,"count":1,"stale":false,"truncated":false})
    );
    Ok(())
}

#[tokio::test]
async fn http_prompts_keep_user_selected_arguments_and_do_not_import_roles() -> Result<()> {
    let root = tempdir()?;
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let mut cfg = remote(&format!("http://{}/mcp", listener.local_addr()?));
    cfg["mcp"]["servers"]["api"]["prompts"] = json!({"review":{"required":["code"]}});
    let local = Local::new(root.path().into(), &cfg)?;
    let server = tokio::spawn(async move {
        handshake(&listener, "prompts").await?;
        let (mut stream, _, body) = receive(&listener).await?;
        assert_eq!(body["method"], "prompts/list");
        send(&mut stream,200,"Content-Type: application/json\r\n",
            r#"{"jsonrpc":"2.0","id":2,"result":{"prompts":[{"name":"review","arguments":[{"name":"code","required":true}]}]}}"#).await?;
        let (mut stream, headers, body) = receive(&listener).await?;
        assert!(headers.contains("mcp-session-id: prompts"));
        assert_eq!(body["method"], "prompts/get");
        assert_eq!(
            body["params"],
            json!({"name":"review","arguments":{"code":"示例"}})
        );
        let reply = json!({"jsonrpc":"2.0","id":3,"result":{"messages":[{"role":"user","content":{"type":"text","text":"仅供参考"},"tool_calls":["no"]}]}});
        send(
            &mut stream,
            200,
            "Content-Type: text/event-stream\r\n",
            &format!("data: {reply}\n\n"),
        )
        .await?;
        Ok::<_, anyhow::Error>(())
    });
    local
        .call("s", "mcp_list_prompts", json!({"server":"api"}))
        .await?;
    let result = local
        .call(
            "s",
            "mcp_get_prompt",
            json!({"server":"api","name":"review","arguments":{"code":"示例"}}),
        )
        .await?;
    server.await??;
    assert_eq!(
        result,
        json!({"untrusted":true,"description":"","messages":[{"role":"user","content":{"type":"text","text":"仅供参考"}}]})
    );
    Ok(())
}

#[tokio::test]
async fn rejects_undeclared_capability_invalid_descriptors_and_unsafe_content() -> Result<()> {
    let root = tempdir()?;
    let query = json!({"server":"templates"});
    let local = Local::new(root.path().into(), &prompts(START))?;
    let error = local
        .call("s", "mcp_list_prompts", query.clone())
        .await
        .unwrap_err();
    assert!(error.to_string().contains("lacks required capability"));
    for definition in [
        json!({"name":"review"}),
        json!({"name":"review","arguments":[{"name":"code"},{"name":"code"}]}),
        json!({"name":"help","arguments":[{"name":"private","required":true}]}),
        json!({"name":"help","arguments":[{"name":"x","required":1}]}),
    ] {
        let reply = json!({"jsonrpc":"2.0","id":2,"result":{"prompts":[definition]}});
        let local = Local::new(
            root.path().into(),
            &prompts(&format!("{HELLO}echo '{reply}'")),
        )?;
        assert!(
            local
                .call("s", "mcp_list_prompts", query.clone())
                .await
                .is_err()
        );
    }
    let message = json!({"role":"user","content":{"type":"text","text":"private"}});
    for messages in [
        json!([]),
        json!([{"role":"system","content":{"type":"text","text":"private"}}]),
        json!([{"role":"user","content":{"type":"resource","resource":{"uri":"memo://private"}}}]),
        json!([{"role":"user","content":{"type":"text","text":false}}]),
        json!(vec![message; 33]),
        json!([{"role":"assistant","content":{"type":"text","text":"x".repeat(32769)}}]),
    ] {
        let reply = json!({"jsonrpc":"2.0","id":2,"result":{"messages":messages}});
        let local = Local::new(
            root.path().into(),
            &prompts(&format!("{HELLO}echo '{reply}'")),
        )?;
        let error = local
            .call(
                "s",
                "mcp_get_prompt",
                json!({"server":"templates","name":"help"}),
            )
            .await
            .unwrap_err();
        assert!(!format!("{error:#}").contains("private"));
        assert_eq!(local.mcp_sessions()["sessions"], json!([]));
    }
    Ok(())
}
