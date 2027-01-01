use super::*;
use std::time::Duration;
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream},
    time::timeout,
};

fn pooled(script: &str) -> Value {
    let mut cfg = configured(script);
    cfg["mcp"]["servers"]["demo"]["persistent"] = json!(true);
    cfg
}

const START: &str = r#"
    set -e
    read init
    echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{},"resources":{}}}}'
    read ready
"#;

#[tokio::test]
async fn long_lived_server_has_unique_request_ids_and_no_cross_session_reuse() -> Result<()> {
    let root = tempdir()?;
    let script = format!(
        r#"{START}
        for i in 2 3 4; do
            read request
            case "$request" in *'"id":'$i','*) ;; *) exit 8 ;; esac
            echo '{{"jsonrpc":"2.0","id":'$i',"result":{{"content":[{{"type":"text","text":"'$i'"}}]}}}}'
        done
    "#
    );
    let local = Local::new(root.path().into(), &pooled(&script))?;
    for (owner, response) in [("one", "2"), ("one", "3"), ("two", "2"), ("one", "2")] {
        let result = local.call(owner, "mcp__demo__echo", json!({})).await?;
        assert_eq!(result["content"][0]["text"], response);
    }
    Ok(())
}
#[tokio::test]
async fn error_discards_the_session_without_replaying_an_ambiguous_call() -> Result<()> {
    let root = tempdir()?;
    let counter = root.path().join("count");
    let script = format!(
        r#"{START}
        read req
        echo called >> "$COUNT"
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"content":[]}}}}'
        read req
        echo called >> "$COUNT"
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"content":[]}}}}'
        read req
    "#
    );
    let mut cfg = pooled(&script);
    cfg["mcp"]["servers"]["demo"]["env"]["COUNT"] = json!(counter);
    let local = Local::new(root.path().into(), &cfg)?;
    local.call("s", "mcp__demo__echo", json!({})).await?;
    assert!(local.call("s", "mcp__demo__echo", json!({})).await.is_err());
    assert_eq!(std::fs::read_to_string(&counter)?.lines().count(), 2);
    local.call("s", "mcp__demo__echo", json!({})).await?;
    assert_eq!(std::fs::read_to_string(&counter)?.lines().count(), 3);
    Ok(())
}

#[tokio::test]
async fn cancellation_of_reused_connection_kills_child_and_next_call_reinitializes() -> Result<()> {
    let root = tempdir()?;
    let pidpath = root.path().join("pid");
    let script = format!(
        r#"{START}
        echo $$ > "$PIDFILE"
        read req
        echo '{{"jsonrpc":"2.0","id":2,"result":{{"content":[]}}}}'
        read req
        sleep 10
    "#
    );
    let mut cfg = pooled(&script);
    cfg["mcp"]["servers"]["demo"]["env"]["PIDFILE"] = json!(pidpath);
    let local = Local::new(root.path().into(), &cfg)?;
    local.call("s", "mcp__demo__echo", json!({})).await?;
    let pid = std::fs::read_to_string(&pidpath)?;
    assert!(
        timeout(
            Duration::from_millis(100),
            local.call("s", "mcp__demo__echo", json!({}))
        )
        .await
        .is_err()
    );
    timeout(Duration::from_secs(3), async {
        while std::path::Path::new(&format!("/proc/{}", pid.trim())).exists() {
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    })
    .await?;
    local.call("s", "mcp__demo__echo", json!({})).await?;
    assert_ne!(pid, std::fs::read_to_string(&pidpath)?);
    Ok(())
}

async fn receive(listener: &TcpListener) -> Result<(TcpStream, String, Value)> {
    let (socket, headers, content) = receive_raw(listener).await?;
    Ok((socket, headers, serde_json::from_slice(&content)?))
}
async fn receive_raw(listener: &TcpListener) -> Result<(TcpStream, String, Vec<u8>)> {
    let (socket, _) = timeout(Duration::from_secs(6), listener.accept()).await??;
    let mut reader = BufReader::new(socket);
    let mut headers = String::new();
    let mut length = 0;
    loop {
        let mut line = String::new();
        anyhow::ensure!(reader.read_line(&mut line).await? > 0, "unexpected EOF");
        if line == "\r\n" {
            break;
        }
        let normalized = line.to_ascii_lowercase();
        if let Some(n) = normalized.strip_prefix("content-length:") {
            length = n.trim().parse::<usize>()?;
        }
        headers.push_str(&normalized);
    }
    let mut content = vec![0u8; length];
    reader.read_exact(&mut content).await?;
    Ok((reader.into_inner(), headers, content))
}
async fn send(socket: &mut TcpStream, code: u16, headers: &str, body: &str) -> Result<()> {
    let head = format!(
        "HTTP/1.1 {code} Status\r\nConnection: close\r\nContent-Length: {}\r\n{headers}\r\n",
        body.len()
    );
    socket.write_all(head.as_bytes()).await?;
    socket.write_all(body.as_bytes()).await?;
    Ok(())
}
fn remote(url: &str) -> Value {
    json!({"mcp":{"enabled":true,"servers":{"api":{"enabled":true,"url":url,"tools":["echo"],"resources":["memo://allowed"]}}}})
}
async fn handshake(listener: &TcpListener, session: &str) -> Result<()> {
    let (mut socket, headers, init) = receive(listener).await?;
    assert_eq!(init["id"], 1);
    assert_eq!(init["method"], "initialize");
    assert!(headers.contains("accept: application/json, text/event-stream"));
    assert!(!headers.contains("mcp-session-id:"));
    assert!(!headers.contains("mcp-protocol-version:"));
    send(&mut socket,200,&format!("Content-Type: application/json\r\nMCP-Session-Id: {session}\r\n"),
    r#"{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-06-18","capabilities":{"tools":{},"resources":{},"prompts":{"listChanged":true}}}}"#).await?;
    let (mut socket, headers, notify) = receive(listener).await?;
    assert_eq!(notify["method"], "notifications/initialized");
    assert!(headers.contains(&format!("mcp-session-id: {session}")));
    assert!(headers.contains("mcp-protocol-version: 2025-06-18"));
    send(&mut socket, 202, "", "").await?;
    Ok(())
}
#[tokio::test]
async fn http_json_and_fragmented_sse_reuse_headers_and_limit_resources() -> Result<()> {
    let root = tempdir()?;
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let mut cfg = remote(&format!("http://{}/mcp", listener.local_addr()?));
    // Use Cargo's non-sensitive package name as a throwaway token.
    let token = std::env::var("CARGO_PKG_NAME").ok();
    if token.is_some() {
        cfg["mcp"]["servers"]["api"]["bearer_token_env"] = json!("CARGO_PKG_NAME");
    }
    let local = Local::new(root.path().into(), &cfg)?;
    let server = tokio::spawn(async move {
        handshake(&listener, "only-session").await?;
        let (mut stream, headers, body) = receive(&listener).await?;
        if let Some(token) = token {
            assert!(headers.contains(&format!("authorization: bearer {token}")));
        }
        assert!(headers.contains("mcp-session-id: only-session"));
        assert!(headers.contains("mcp-protocol-version: 2025-06-18"));
        assert_eq!(body["method"], "resources/list");
        assert_eq!(body["id"], 2);
        send(&mut stream,200,"Content-Type: application/json; charset=utf-8\r\n",
            r#"{"jsonrpc":"2.0","id":2,"result":{"resources":[{"name":"demo","uri":"memo://allowed"},{"name":"hidden","uri":"memo://private"}]}}"#).await?;
        let (mut stream, headers, body) = receive(&listener).await?;
        assert!(headers.contains("mcp-session-id: only-session"));
        assert_eq!(body["method"], "resources/read");
        assert_eq!(body["params"]["uri"], "memo://allowed");
        assert_eq!(body["id"], 3);
        stream
            .write_all(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n",
            )
            .await?;
        stream.write_all(b": keepalive\r\n\r\ndata: {\"jsonrpc\":\"2.0\",\"method\":\"notifications/message\"}\n\ndata: {\"jsonrpc\":\"2.0\",\"id\":3,\r").await?;
        tokio::time::sleep(Duration::from_millis(5)).await;
        stream.write_all("\ndata: \"result\":{\"contents\":[{\"uri\":\"memo://allowed\",\"text\":\"你好\"}]}}\r\n\r\n".as_bytes()).await?;
        // Keep that SSE stream open until a subsequent request arrives.
        let (mut socket, headers, body) = receive(&listener).await?;
        assert!(headers.contains("mcp-session-id: only-session"));
        assert_eq!(body["method"], "tools/call");
        assert_eq!(body["id"], 4);
        send(
            &mut socket,
            200,
            "Content-Type: application/json\r\n",
            r#"{"jsonrpc":"2.0","id":4,"result":{"content":[{"type":"text","text":"ack"}]}}"#,
        )
        .await?;
        drop(stream);
        Ok::<_, anyhow::Error>(())
    });
    let names = local
        .call("s", "mcp_list_resources", json!({"server":"api"}))
        .await?;
    assert_eq!(names["resources"].as_array().unwrap().len(), 1);
    assert!(!names.to_string().contains("private"));
    assert!(
        local
            .call(
                "s",
                "mcp_read_resource",
                json!({"server":"api","uri":"memo://other"})
            )
            .await
            .is_err()
    );
    let v = local
        .call(
            "s",
            "mcp_read_resource",
            json!({"server":"api","uri":"memo://allowed"}),
        )
        .await?;
    assert_eq!(v["contents"][0]["text"], "你好");
    let v = local
        .call("s", "mcp__api__echo", json!({"note":"x"}))
        .await?;
    assert_eq!(v["content"][0]["text"], "ack");
    assert!(!local.mcp_status().to_string().contains("only-session"));
    server.await??;
    Ok(())
}

#[tokio::test]
async fn http_expired_session_is_reinitialized_only_for_next_caller() -> Result<()> {
    let root = tempdir()?;
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let cfg = remote(&format!("http://{}/mcp", listener.local_addr()?));
    let local = Local::new(root.path().into(), &cfg)?;
    let server = tokio::spawn(async move {
        handshake(&listener, "a").await?;
        let (mut socket, _, body) = receive(&listener).await?;
        assert_eq!(body["params"]["arguments"]["input"], "first");
        send(&mut socket, 404, "", "secret error payload").await?;
        handshake(&listener, "b").await?;
        let (mut socket, headers, body) = receive(&listener).await?;
        assert!(headers.contains("mcp-session-id: b"));
        assert_eq!(body["params"]["arguments"]["input"], "second");
        send(
            &mut socket,
            200,
            "Content-Type: application/json\r\n",
            r#"{"jsonrpc":"2.0","id":2,"result":{"content":[]}}"#,
        )
        .await?;
        Ok::<_, anyhow::Error>(())
    });
    let err = local
        .call("s", "mcp__api__echo", json!({"input":"first"}))
        .await
        .unwrap_err();
    assert!(err.to_string().contains("404"));
    assert!(!format!("{err:#}").contains("secret"));
    local
        .call("s", "mcp__api__echo", json!({"input":"second"}))
        .await?;
    server.await??;
    Ok(())
}

#[test]
fn http_rejects_external_plaintext_and_mixed_credential_transports() -> Result<()> {
    let root = tempdir()?;
    for url in [
        "http://machine.invalid/mcp",
        "https://user:token@example.invalid/mcp",
        "file:///tmp/file",
    ] {
        assert!(Local::new(root.path().into(), &remote(url)).is_err());
    }
    let mut cfg = remote("https://example.invalid/mcp");
    cfg["mcp"]["servers"]["api"]["command"] = json!("/bin/true");
    assert!(Local::new(root.path().into(), &cfg).is_err());
    Ok(())
}

#[test]
fn resource_allowlist_is_checked_before_any_connection_or_command() -> Result<()> {
    let root = tempdir()?;
    let cfg = json!({"mcp":{"enabled":true,"servers":{"documents":{
        "enabled":true,"resources":["memo://notes"],"command":"/no/such/executable"
    }}}});
    let local = Local::new(root.path().into(), &cfg)?;
    local.validate_mcp_call(
        "mcp_read_resource",
        &json!({"server":"documents","uri":"memo://notes"}),
    )?;
    assert!(
        local
            .validate_mcp_call(
                "mcp_read_resource",
                &json!({"server":"documents","uri":"memo://notes/extra"})
            )
            .is_err()
    );
    assert!(
        local
            .validate_mcp_call("mcp_list_tools", &json!({"server":"documents"}))
            .is_err()
    );
    assert!(
        local
            .validate_mcp_call("mcp__documents__echo", &json!({}))
            .is_err()
    );
    Ok(())
}

fn oauth_cfg(host: &str) -> Value {
    let mut cfg = remote(&format!("http://{host}/mcp"));
    cfg["mcp"]["servers"]["api"]["oauth"] = json!({
        "grant_type":"client_credentials",
        "token_endpoint":format!("http://{host}/token"),
        "client_id_env":"CLAVIS_OAUTH_TEST_ID","client_secret_env":"CLAVIS_OAUTH_TEST_SECRET",
        "scope":"notes.read docs.read"
    });
    cfg
}

#[test]
fn oauth_rejects_ambiguous_config_untrusted_endpoints_and_resource_overrides() -> Result<()> {
    let d = tempdir()?;
    for (field, value) in [
        ("grant_type", "password"),
        ("client_secret", "inline"),
        ("resource", "https://another.invalid"),
        ("client_secret_env", "BAD NAME"),
        ("token_endpoint", "http://not-loopback.invalid/token"),
        (
            "token_endpoint",
            "https://bad:credentials@example.invalid/token",
        ),
        ("token_endpoint", "http://127.0.0.1/mcp"),
        (
            "token_endpoint",
            "https://example.invalid/token?client_secret=oops",
        ),
    ] {
        let mut cfg = oauth_cfg("127.0.0.1");
        cfg["mcp"]["servers"]["api"]["oauth"][field] = json!(value);
        assert!(Local::new(d.path().into(), &cfg).is_err(), "{field}");
    }
    let mut cfg = oauth_cfg("127.0.0.1");
    cfg["mcp"]["servers"]["api"]["bearer_token_env"] = json!("MCP_TOKEN");
    assert!(Local::new(d.path().into(), &cfg).is_err());
    let mut cfg = configured("exit 6");
    cfg["mcp"]["servers"]["demo"]["oauth"] =
        oauth_cfg("127.0.0.1")["mcp"]["servers"]["api"]["oauth"].clone();
    assert!(Local::new(d.path().into(), &cfg).is_err());
    Ok(())
}
async fn token_request(listener: &TcpListener) -> Result<TcpStream> {
    let (socket, headers, body) = receive_raw(listener).await?;
    assert!(headers.starts_with("post /token "));
    assert!(headers.contains("content-type: application/x-www-form-urlencoded"));
    assert!(headers.contains(
        &"authorization: Basic Zml4dHVyZS1pZDpzZWNyZXQlM0ErdmFsdWU=".to_ascii_lowercase()
    ));
    assert!(!headers.contains("mcp-session-id"));
    assert!(!headers.contains("bearer"));
    let parsed = reqwest::Url::parse(&format!(
        "https://example.invalid/?{}",
        String::from_utf8(body)?
    ))?;
    let fields = parsed
        .query_pairs()
        .collect::<std::collections::BTreeMap<_, _>>();
    assert_eq!(fields.len(), 3);
    assert_eq!(fields["grant_type"], "client_credentials");
    assert_eq!(fields["scope"], "notes.read docs.read");
    assert_eq!(
        fields["resource"],
        format!("http://{}/mcp", listener.local_addr()?)
    );
    Ok(socket)
}
#[tokio::test]
async fn oauth_client_credentials_flow() -> Result<()> {
    // Give only this child synthetic credentials without mutating the global
    // environment of the concurrent test runner.
    if std::env::var("CLAVIS_OAUTH_TEST_ID").as_deref() != Ok("fixture-id") {
        let output = std::process::Command::new(std::env::current_exe()?)
            .args([
                "--exact",
                "persistent::oauth_client_credentials_flow",
                "--nocapture",
            ])
            .env("CLAVIS_OAUTH_TEST_ID", "fixture-id")
            .env("CLAVIS_OAUTH_TEST_SECRET", "secret: value")
            .output()?;
        assert!(
            output.status.success() && String::from_utf8_lossy(&output.stdout).contains("1 passed"),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        return Ok(());
    }
    let root = tempdir()?;
    let listener = TcpListener::bind("127.0.0.1:0").await?;
    let host = listener.local_addr()?.to_string();
    let cfg = oauth_cfg(&host);
    let local = Local::new(root.path().into(), &cfg)?;
    let server = tokio::spawn(async move {
        let mut token = token_request(&listener).await?;
        send(
            &mut token,
            200,
            "Content-Type: application/json\r\n",
            r#"{"access_token":"one","token_type":"Bearer","expires_in":1}"#,
        )
        .await?;
        handshake(&listener, "machine").await?;
        let (mut socket, headers, body) = receive(&listener).await?;
        assert!(headers.contains("authorization: bearer one"));
        assert!(!headers.contains("basic"));
        assert_eq!(body["id"], 2);
        send(
            &mut socket,
            200,
            "Content-Type: application/json\r\n",
            r#"{"jsonrpc":"2.0","id":2,"result":{"content":[]}}"#,
        )
        .await?;
        let mut token = token_request(&listener).await?;
        send(
            &mut token,
            200,
            "Content-Type: application/json\r\n",
            r#"{"access_token":"two","token_type":"bearer","expires_in":55}"#,
        )
        .await?;
        let (mut socket, headers, body) = receive(&listener).await?;
        assert!(headers.contains("authorization: bearer two"));
        assert!(headers.contains("mcp-session-id: machine"));
        assert_eq!(body["id"], 3);
        send(&mut socket, 401, "", "secret-resource-error").await?;
        let mut token = token_request(&listener).await?;
        send(
            &mut token,
            307,
            &format!("Location: http://{host}/wrong\r\n"),
            "secret-token-error",
        )
        .await?;
        let mut token = token_request(&listener).await?;
        send(
            &mut token,
            200,
            "Content-Type: application/json\r\n",
            r#"{"access_token":"key-with-spaces sensitive","token_type":"Bearer","expires_in":0}"#,
        )
        .await?;
        Ok::<_, anyhow::Error>(())
    });
    local.call("s", "mcp__api__echo", json!({})).await?;
    tokio::time::sleep(Duration::from_millis(1100)).await;
    for hint in ["401", "307", "invalid OAuth bearer token"] {
        let err = local
            .call("s", "mcp__api__echo", json!({}))
            .await
            .unwrap_err();
        let error = format!("{err:#}");
        assert!(error.contains(hint), "{error}");
        assert!(!error.contains("secret") && !error.contains("sensitive"));
    }
    assert!(!local.mcp_status().to_string().contains("CLAVIS_OAUTH"));
    server.await??;
    Ok(())
}

#[path = "lifecycle.rs"]
mod lifecycle;

#[path = "prompts.rs"]
mod prompts;
