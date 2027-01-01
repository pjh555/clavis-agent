use anyhow::Result;
use clavis_local::Local;
use serde_json::{Value, json};
use tempfile::tempdir;

fn configured(script: &str) -> Value {
    json!({"mcp":{"enabled":true,"servers":{"demo":{
        "enabled":true,"tools":["echo"],"command":"/bin/sh","args":["-c",script],
        "env":{"MARKER":"local-only"}
    }}}})
}

#[tokio::test]
async fn no_mcp_without_both_switches_and_explicit_allowlist() -> Result<()> {
    let root = tempdir()?;
    for pointer in [
        "/mcp/enabled",
        "/mcp/servers/demo/enabled",
        "/mcp/servers/demo/tools",
    ] {
        let mut config = configured("exit 1");
        *config.pointer_mut(pointer).unwrap() = Value::Null;
        let local = Local::new(root.path().into(), &config)?;
        assert_eq!(local.mcp_status(), json!([]));
        assert!(local.call("s", "mcp__demo__echo", json!({})).await.is_err());
    }
    let mut bad = configured("exit 1");
    bad["mcp"]["servers"]["demo"]["command"] = json!("sh");
    assert!(Local::new(root.path().into(), &bad).is_err());
    Ok(())
}

#[tokio::test]
async fn mcp_initialize_ping_discovery_and_call_over_real_stdio() -> Result<()> {
    let root = tempdir()?;
    let script = r#"
        set -e
        test "$MARKER" = "local-only"
        test -z "$HOME"
        IFS= read -r init
        case "$init" in *'"method":"initialize"'*) ;; *) exit 1;; esac
        echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{}}}}'
        IFS= read -r notification
        case "$notification" in *'"method":"notifications/initialized"'*) ;; *) exit 2;; esac
        IFS= read -r request
        echo '{"jsonrpc":"2.0","id":7,"method":"ping"}'
        IFS= read -r pong
        case "$pong" in *'"id":7'*'"result":{}'*) ;; *) exit 3;; esac
        echo '{"jsonrpc":"2.0","method":"notifications/message","params":{"data":"ignore"}}'
        case "$request" in
        *'"method":"tools/list"'*)
            echo '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object"}},{"name":"secret"}]}}';;
        *'"method":"tools/call"'*'"text":"hi"'*'"name":"echo"'*)
            echo '{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"hi"}]}}';;
        *) exit 4;;
        esac
    "#;
    let local = Local::new(root.path().into(), &configured(script))?;
    let tools = local.tools();
    assert!(!local.mcp_status().to_string().contains("local-only"));
    assert!(!json!(&tools).to_string().contains("local-only"));
    let mut exposed = tools.iter().filter(|spec| spec["permission"] == "mcp");
    assert_eq!(exposed.clone().count(), 2);
    assert!(exposed.all(|spec| spec["risk"] == "write"));
    let result = local
        .call("s", "mcp_list_tools", json!({"server":"demo"}))
        .await?;
    assert_eq!(result["tools"].as_array().unwrap().len(), 1);
    assert_eq!(result["tools"][0]["name"], "echo");
    let result = local
        .call("s", "mcp__demo__echo", json!({"text":"hi"}))
        .await?;
    assert_eq!(result["content"][0]["text"], "hi");
    assert!(
        local
            .call("s", "mcp__demo__secret", json!({}))
            .await
            .is_err()
    );
    Ok(())
}

#[tokio::test]
async fn protocol_limits_and_errors_do_not_echo_private_server_data() -> Result<()> {
    let root = tempdir()?;
    for script in [
        "read init; echo '{\"jsonrpc\":\"2.0\",\"id\":42,\"result\":{\"data\":\"private\"}}'",
        "read init; echo '{\"jsonrpc\":\"2.0\",\"id\":1,\"error\":{\"message\":\"private\"}}'",
        "read init; head -c 600000 /dev/zero",
        "read init; echo 'private'",
    ] {
        let local = Local::new(root.path().into(), &configured(script))?;
        let error = local
            .call("s", "mcp__demo__echo", json!({}))
            .await
            .unwrap_err();
        assert!(!format!("{error:#}").contains("private"));
    }
    Ok(())
}

#[tokio::test]
async fn cancelling_a_pending_server_kills_child_processes() -> Result<()> {
    let root = tempdir()?;
    let mut cfg = configured("read init; echo $$ > \"$PIDFILE\"; sleep 20");
    let path = root.path().join("child.pid");
    cfg["mcp"]["servers"]["demo"]["env"]["PIDFILE"] = json!(path);
    let local = Local::new(root.path().join("workspace"), &cfg)?;
    let handle = tokio::spawn(async move { local.call("s", "mcp__demo__echo", json!({})).await });
    let pid = tokio::time::timeout(std::time::Duration::from_secs(3), async {
        loop {
            if let Ok(pid) = std::fs::read_to_string(&path)
                && !pid.trim().is_empty()
            {
                break pid;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
    })
    .await?;
    handle.abort();
    assert!(handle.await.unwrap_err().is_cancelled());
    let proc = std::path::PathBuf::from(format!("/proc/{}", pid.trim()));
    for _ in 0..100 {
        if !proc.exists() {
            return Ok(());
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!("MCP server remained alive");
}

#[tokio::test]
async fn paginated_discovery_respects_local_schemas_and_never_registers_new_tools() -> Result<()> {
    let root = tempdir()?;
    let script = r#"
        set -e
        read init
        echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{}}}}'
        read ready
        read page
        echo '{"jsonrpc":"2.0","id":2,"result":{"tools":[{"name":"hidden"}],"nextCursor":"second"}}'
        read page
        case "$page" in *'"cursor":"second"'*) ;; *) exit 4;; esac
        echo '{"jsonrpc":"2.0","id":3,"result":{"tools":[{"name":"echo","inputSchema":{"type":"object","additionalProperties":true}}]}}'
    "#;
    let mut cfg = configured(script);
    let schema = json!({"type":"object","properties":{"text":{"type":"string"}},"required":["text"],"additionalProperties":false});
    cfg["mcp"]["servers"]["demo"]["inputSchemas"] = json!({"echo":schema});
    let local = Local::new(root.path().into(), &cfg)?;
    let result = local
        .call("s", "mcp_list_tools", json!({"server":"demo"}))
        .await?;
    assert_eq!(result["tools"].as_array().unwrap().len(), 1);
    assert_eq!(result["tools"][0]["inputSchema"], schema);
    assert_eq!(result["truncated"], false);
    assert_eq!(
        local
            .tools()
            .iter()
            .find(|t| t["name"] == "mcp__demo__echo")
            .unwrap()["parameters"],
        schema
    );
    assert!(
        local
            .call("s", "mcp__demo__hidden", json!({}))
            .await
            .is_err()
    );
    cfg["mcp"]["servers"]["demo"]["inputSchemas"]["hidden"] = schema;
    assert!(Local::new(root.path().into(), &cfg).is_err());
    Ok(())
}

#[tokio::test]
async fn cyclic_pagination_and_malformed_call_responses_fail_closed() -> Result<()> {
    let root = tempdir()?;
    let init = r#"
        read init
        echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{}}}}'
        read ready
        read req
    "#;
    let cycle = r#"
        echo '{"jsonrpc":"2.0","id":2,"result":{"tools":[],"nextCursor":"again"}}'
        read next
        echo '{"jsonrpc":"2.0","id":3,"result":{"tools":[],"nextCursor":"again"}}'
    "#;
    let local = Local::new(root.path().into(), &configured(&format!("{init}{cycle}")))?;
    let err = local
        .call("s", "mcp_list_tools", json!({"server":"demo"}))
        .await
        .unwrap_err();
    assert!(err.to_string().contains("repeated MCP cursor"));
    for bad in [
        json!({}),
        json!({"content":[],"isError":"false"}),
        json!({"content":[{"type":"text"}]}),
        json!({"content":[],"isError":true}),
    ] {
        let answer = json!({"jsonrpc":"2.0","id":2,"result":bad});
        let local = Local::new(
            root.path().into(),
            &configured(&format!("{init}echo '{answer}'")),
        )?;
        assert!(local.call("s", "mcp__demo__echo", json!({})).await.is_err());
    }
    Ok(())
}

#[path = "mcp/persistent.rs"]
mod persistent;

#[tokio::test]
async fn template_discovery_filters_pages_and_binds_one_path_segment() -> Result<()> {
    let root = tempdir()?;
    let mut cfg = configured(
        r#"
        set -e
        read init
        echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"resources":{}}}}'
        read ready
        read request
        case "$request" in
          *resources/templates/list*)
            echo '{"jsonrpc":"2.0","id":2,"result":{"resourceTemplates":[{"uriTemplate":"file://private/{key}"}],"nextCursor":"two"}}'
            read request
            case "$request" in *two*) ;; *) exit 2;; esac
            echo '{"jsonrpc":"2.0","id":3,"result":{"resourceTemplates":[{"uriTemplate":"memo://notes/{key}","name":"note"}]}}';;
          *resources/read*test-1*)
            echo '{"jsonrpc":"2.0","id":2,"result":{"contents":[{"uri":"memo://notes/test-1","text":"hello"}]}}';;
          *) exit 1;;
        esac
    "#,
    );
    let server = &mut cfg["mcp"]["servers"]["demo"];
    server["tools"] = json!([]);
    server["resource_templates"] = json!(["memo://notes/{key}"]);
    server["persistent"] = json!(false);
    let local = Local::new(root.path().into(), &cfg)?;
    let list = local
        .call("s", "mcp_list_resource_templates", json!({"server":"demo"}))
        .await?;
    assert_eq!(list["resourceTemplates"].as_array().unwrap().len(), 1);
    assert!(!list.to_string().contains("private"));
    for suffix in ["", "..", "a/b", "%2f", "x?bad", "a#frag", "a.b"] {
        assert!(
            local
                .validate_mcp_call(
                    "mcp_read_resource",
                    &json!({"server":"demo","uri":format!("memo://notes/{suffix}")})
                )
                .is_err()
        );
    }
    let result = local
        .call(
            "s",
            "mcp_read_resource",
            json!({"server":"demo","uri":"memo://notes/test-1"}),
        )
        .await?;
    assert_eq!(result["contents"][0]["text"], "hello");
    cfg["mcp"]["servers"]["demo"]["resource_templates"] = json!(["memo://{key}/notes"]);
    assert!(Local::new(root.path().into(), &cfg).is_err());
    Ok(())
}
