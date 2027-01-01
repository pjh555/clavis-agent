//! Real stdio and loopback HTTP peers. Inventory and disconnect are
//! host operations, never tools and never sources of network requests.
use super::*;
use std::{fs, sync::Arc};

fn only(local: &Local) -> Value {
    let body = local.mcp_sessions();
    assert_eq!(body["ok"], true);
    assert_eq!(body["sessions"].as_array().unwrap().len(), 1, "{body}");
    body["sessions"][0].clone()
}

fn target(snapshot: &Value) -> Value {
    json!({"server":snapshot["server"],"session_id":snapshot["session_id"],"connection_id":snapshot["connection_id"]})
}

async fn until(condition: impl Fn() -> bool) -> Result<()> {
    timeout(Duration::from_secs(3), async {
        while !condition() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await?;
    Ok(())
}

#[tokio::test]
async fn idle_ping_and_list_changes_are_observed_without_automatic_rediscovery() -> Result<()> {
    let root = tempdir()?;
    let script = format!(
        r#"{START}
        read req
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"tools":[{{"name":"echo","inputSchema":{{"type":"object"}},"description":"private"}},{{"name":"new_tool"}}]}}}}'
        echo '{{"jsonrpc":"2.0","id":"alive","method":"ping"}}'
        read pong
        case "$pong" in *'"id":"alive"'*'"result":{{}}'*) ;; *) exit 9;; esac
        echo '{{"jsonrpc":"2.0","method":"notifications/tools/list_changed","params":{{"token":"private"}}}}'
        read req
        echo listed >> "$COUNT"
        echo '{{"jsonrpc":"2.0","id":3,"result":{{"tools":[{{"name":"echo","inputSchema":{{"type":"object"}}}},{{"name":"new_tool"}}]}}}}'
        printf '%s' '{{"jsonrpc":"2.0","method":"notifications/resources/'
        read req
        echo 'list_changed"}}'
        echo '{{"jsonrpc":"2.0","id":4,"result":{{"content":[]}}}}'
        read end
    "#
    );
    let counter = root.path().join("count");
    let mut cfg = pooled(&script);
    cfg["mcp"]["servers"]["demo"]["env"]["COUNT"] = json!(counter);
    let local = Local::new(root.path().into(), &cfg)?;
    assert_eq!(local.mcp_sessions()["sessions"], json!([]));
    let request = json!({"server":"demo"});
    let list = local.call("one", "mcp_list_tools", request.clone()).await?;
    assert_eq!(list["tools"].as_array().unwrap().len(), 1);
    until(|| local.mcp_sessions()["sessions"][0]["discovery"]["tools"]["stale"] == true).await?;
    let a = only(&local);
    assert_eq!(a["state"], "idle");
    assert_eq!(a["transport"], "stdio");
    assert_eq!(a["session_id"], "one");
    assert_eq!(a["discovery"]["protocol"], "2025-06-18");
    assert_eq!(a["discovery"]["tools"]["changes"], 1);
    assert!(a["discovery"]["tools"]["count"].is_null());
    for text in ["private", "new_tool", "local-only", "MARKER"] {
        assert!(!a.to_string().contains(text));
    }
    assert!(!counter.exists());
    assert!(
        local
            .call("one", "mcp__demo__new_tool", json!({}))
            .await
            .is_err()
    );
    assert!(!counter.exists());
    local.call("one", "mcp_list_tools", request).await?;
    let b = only(&local);
    assert_eq!(a["connection_id"], b["connection_id"]);
    assert_eq!(b["discovery"]["tools"]["count"], 1);
    assert_eq!(b["discovery"]["tools"]["stale"], false);
    assert_eq!(fs::read_to_string(&counter)?, "listed\n");
    // Split notification spans the handoff between idle and active readers.
    tokio::time::sleep(Duration::from_millis(20)).await;
    local.call("one", "mcp__demo__echo", json!({})).await?;
    assert_eq!(only(&local)["discovery"]["resources"]["changes"], 1);
    Ok(())
}

#[tokio::test]
async fn selective_close_uses_generation_and_owner_and_kills_idle_child() -> Result<()> {
    let root = tempdir()?;
    let pid = root.path().join("pid");
    let script = format!(
        r#"{START}
        echo $$ > "$PIDFILE"
        read req
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"content":[]}}}}'
        read end
    "#
    );
    let mut cfg = pooled(&script);
    cfg["mcp"]["servers"]["demo"]["env"]["PIDFILE"] = json!(pid);
    let local = Local::new(root.path().into(), &cfg)?;
    assert!(local.mcp_disconnect(&json!({})).is_err());
    local.call("owner", "mcp__demo__echo", json!({})).await?;
    let child = fs::read_to_string(&pid)?;
    let proc = std::path::PathBuf::from(format!("/proc/{}", child.trim()));
    let a = target(&only(&local));
    let mut bad = a.clone();
    bad["session_id"] = json!("other");
    assert_eq!(local.mcp_disconnect(&bad)?["disconnected"], false);
    bad["url"] = json!("http://127.0.0.1");
    assert!(local.mcp_disconnect(&bad).is_err());
    assert_eq!(local.mcp_disconnect(&a)?["disconnected"], true);
    assert_eq!(local.mcp_disconnect(&a)?["disconnected"], false);
    assert_eq!(local.mcp_sessions()["sessions"], json!([]));
    until(|| !proc.exists()).await?;
    local.call("owner", "mcp__demo__echo", json!({})).await?;
    let b = target(&only(&local));
    assert_ne!(a["connection_id"], b["connection_id"]);
    assert_eq!(local.mcp_disconnect(&a)?["disconnected"], false);
    assert_eq!(local.mcp_disconnect(&b)?["disconnected"], true);
    Ok(())
}

#[tokio::test]
async fn busy_call_can_be_inspected_and_cancelled_without_waiting_or_replay() -> Result<()> {
    let root = tempdir()?;
    let file = root.path().join("calls");
    let script = format!(
        r#"{START}
        read req
        echo called >> "$COUNT"
        if test "$(wc -l < "$COUNT")" = 1; then sleep 10; fi
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"content":[]}}}}'
        read end
    "#
    );
    let mut cfg = pooled(&script);
    cfg["mcp"]["servers"]["demo"]["env"]["COUNT"] = json!(file);
    let local = Arc::new(Local::new(root.path().into(), &cfg)?);
    let app = local.clone();
    let pending = tokio::spawn(async move { app.call("one", "mcp__demo__echo", json!({})).await });
    until(|| fs::read_to_string(&file).is_ok_and(|s| s == "called\n")).await?;
    let live = only(&local);
    assert_eq!(live["state"], "busy");
    assert_eq!(local.mcp_disconnect(&target(&live))?["disconnected"], true);
    let error = timeout(Duration::from_secs(2), pending)
        .await??
        .unwrap_err();
    assert!(error.to_string().contains("outcome unknown"));
    assert_eq!(fs::read_to_string(&file)?, "called\n");
    assert_eq!(local.mcp_sessions()["sessions"], json!([]));
    local.call("one", "mcp__demo__echo", json!({})).await?;
    assert_ne!(only(&local)["connection_id"], live["connection_id"]);
    assert_eq!(fs::read_to_string(&file)?, "called\ncalled\n");
    Ok(())
}

#[tokio::test]
async fn http_sse_change_during_pagination_invalidates_snapshot_and_disconnect_forces_handshake()
-> Result<()> {
    let root = tempdir()?;
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let local = Local::new(
        root.path().into(),
        &remote(&format!("http://{}/mcp", listener.local_addr()?)),
    )?;
    let server = tokio::spawn(async move {
        handshake(&listener, "private-peer").await?;
        let (mut s, _, q) = receive(&listener).await?;
        assert_eq!(q["method"], "resources/list");
        send(&mut s,200,"Content-Type: application/json\r\n",
            r#"{"jsonrpc":"2.0","id":2,"result":{"resources":[{"uri":"memo://allowed"}],"nextCursor":"p2"}}"#).await?;
        let (mut s, _, q) = receive(&listener).await?;
        assert_eq!(q["params"]["cursor"], "p2");
        send(&mut s,200,"Content-Type: text/event-stream\r\n",
            "data: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/resources/list_changed\"}\n\ndata: {\"jsonrpc\":\"2.0\",\"id\":3,\"result\":{\"resources\":[]}}\n\n").await?;
        handshake(&listener, "other-peer").await?;
        let (mut s, headers, q) = receive(&listener).await?;
        assert!(headers.contains("mcp-session-id: other-peer"));
        assert_eq!(q["id"], 2);
        send(&mut s,200,"Content-Type: application/json\r\n",
            r#"{"jsonrpc":"2.0","id":2,"result":{"resources":[{"uri":"memo://allowed"},{"uri":"memo://private"}]}}"#).await?;
        Ok::<_, anyhow::Error>(())
    });
    let request = json!({"server":"api"});
    let list = local
        .call("owner", "mcp_list_resources", request.clone())
        .await?;
    assert_eq!(list["stale"], true);
    let a = only(&local);
    assert!(!a.to_string().contains("private-peer"));
    assert_eq!(a["discovery"]["resources"]["changes"], 1);
    assert_eq!(a["discovery"]["resources"]["stale"], true);
    assert_eq!(a["discovery"]["tools"]["stale"], false);
    assert_eq!(local.mcp_disconnect(&target(&a))?["disconnected"], true);
    local.call("owner", "mcp_list_resources", request).await?;
    let b = only(&local);
    assert_ne!(a["connection_id"], b["connection_id"]);
    assert_eq!(b["discovery"]["resources"]["count"], 1);
    assert_eq!(b["discovery"]["resources"]["stale"], false);
    assert_eq!(b["discovery"]["resources"]["changes"], 0);
    assert!(!b.to_string().contains("other-peer"));
    server.await??;
    Ok(())
}

#[tokio::test]
async fn refused_handshake_and_aborted_caller_leave_no_pending_session() -> Result<()> {
    let root = tempdir()?;
    let marker = root.path().join("marker");
    let mut cfg = pooled(
        r#"
        read init
        echo pending >> "$MARKER"
        read ready
        echo unexpected >> "$MARKER"
    "#,
    );
    cfg["mcp"]["servers"]["demo"]["env"]["MARKER"] = json!(marker);
    let local = Arc::new(Local::new(root.path().into(), &cfg)?);
    for n in 1..=2 {
        let app = local.clone();
        let pending =
            tokio::spawn(async move { app.call("one", "mcp__demo__echo", json!({})).await });
        until(|| fs::read_to_string(&marker).is_ok_and(|s| s == "pending\n".repeat(n))).await?;
        let snapshot = only(&local);
        assert_eq!(snapshot["state"], "busy");
        if n == 1 {
            assert_eq!(
                local.mcp_disconnect(&target(&snapshot))?["disconnected"],
                true
            );
            let err = timeout(Duration::from_secs(2), pending)
                .await??
                .unwrap_err();
            assert!(err.to_string().contains("before dispatch"));
        } else {
            pending.abort();
            assert!(pending.await.unwrap_err().is_cancelled());
        }
        assert_eq!(local.mcp_sessions()["sessions"], json!([]));
    }
    Ok(())
}

#[tokio::test]
async fn idle_eof_retires_the_entry_even_without_another_call() -> Result<()> {
    let root = tempdir()?;
    let script = format!(
        r#"{START}
        read req
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"content":[]}}}}'
    "#
    );
    let local = Local::new(root.path().into(), &pooled(&script))?;
    local.call("owner", "mcp__demo__echo", json!({})).await?;
    until(|| local.mcp_sessions()["sessions"] == json!([])).await?;
    Ok(())
}
