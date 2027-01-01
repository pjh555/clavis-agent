//! Black-box tests. Run the actual binary with a private workspace and loopback-only model.
use axum::{Json, Router, routing::post};
use futures_util::{SinkExt, StreamExt};
use reqwest::Client;
use serde_json::{Value, json};
use std::{
    fs,
    os::unix::fs::PermissionsExt,
    process::{Child, Command, Stdio},
    time::Duration,
};
use tokio::{
    net::TcpListener,
    time::{sleep, timeout},
};
use tokio_tungstenite::{
    connect_async,
    tungstenite::{Message, client::IntoClientRequest},
};

struct Fixture {
    dir: tempfile::TempDir,
    client: Client,
    port: u16,
    key: String,
    daemon: Child,
}
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = self.daemon.kill();
        let _ = self.daemon.wait();
    }
}
fn spawn(path: &std::path::Path) -> Child {
    Command::new(env!("CARGO_BIN_EXE_clavis-agentd"))
        .env("CLAVIS_AGENT_CONFIG", path.join("test.json"))
        .env("CLAVIS_AGENT_STATE", path.join("state"))
        .env("NO_PROXY", "*")
        .env("no_proxy", "*")
        .env("TOKIO_WORKER_THREADS", "2")
        .stdout(Stdio::null())
        .spawn()
        .unwrap()
}
fn review_reply(b: &Value) -> Option<Json<Value>> {
    if !b["messages"][0]["content"]
        .as_str()?
        .starts_with("CLAVIS_GOAL_REVIEW_V1")
    {
        return None;
    }
    assert!(b["tools"].as_array().is_none_or(Vec::is_empty));
    let q: Value = serde_json::from_str(b["messages"][1]["content"].as_str()?).unwrap();
    assert_eq!(q["receipts"][0]["tool"], "list_files");
    let v = json!({"decision":"accept","effect":"observe","reason":"workspace listing observed","evidence":[q["receipts"][0]["id"]]});
    Some(Json(
        json!({"choices":[{"message":{"role":"assistant","content":v.to_string()},"finish_reason":"stop"}]}),
    ))
}
async fn model(Json(b): Json<Value>) -> Json<Value> {
    if let Some(reply) = review_reply(&b) {
        return reply;
    }
    let last = b["messages"].as_array().unwrap().last().unwrap();
    let content = last["content"].as_str().unwrap_or("");
    if content == "pause me" {
        sleep(Duration::from_millis(550)).await;
    }
    let mut msg = json!({"role":"assistant","content":"你好，Clavis"});
    if content == "one two three four five" {
        msg["content"] = json!("The meeting is at ten.");
    }
    if b["tools"][0]["function"]["name"] == "submit_plan" {
        let response = if last["role"] == "tool" {
            let messages = b["messages"].as_array().unwrap();
            assert_eq!(
                last["tool_call_id"],
                messages[messages.len() - 2]["tool_calls"][0]["id"]
            );
            let report: Value = serde_json::from_str(content).unwrap();
            assert_eq!(report["completed"], true);
            assert_eq!(report["results"][0]["state"], "completed");
            json!({"role":"assistant","content":"Workspace checked"})
        } else {
            json!({"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"p1","function":{"name":"submit_plan","arguments":json!({"steps":[{"id":"one","tool":"list_files","arguments":{}}]}).to_string()}}]})
        };
        return Json(json!({"choices":[{"message":response,"finish_reason":"stop"}]}));
    }
    if content.contains("worker-read-check") && last["role"] == "user" {
        let names: Vec<_> = b["tools"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v["function"]["name"].clone())
            .collect();
        assert_eq!(names, vec!["list_files"]);
        return Json(
            json!({"choices":[{"message":{"role":"assistant","content":null,"tool_calls":[{"type":"function","id":"read-worker","function":{"name":"list_files","arguments":"{}"}}]},"finish_reason":"tool_calls"}]}),
        );
    }
    if last["tool_call_id"] == "read-worker" {
        return Json(
            json!({"choices":[{"message":{"role":"assistant","content":"inspected"},"finish_reason":"stop"}]}),
        );
    }
    if content == "check history" {
        msg["content"] = json!(if b.to_string().contains("private-on-disk") {
            "leak"
        } else {
            "clean"
        });
    }
    if content == "history after steer" {
        msg["content"] = json!(if b["messages"].to_string().contains("new direction") {
            "retained"
        } else {
            "missing"
        });
    }
    if content == "slow" {
        sleep(Duration::from_millis(650)).await;
        msg["content"] = json!("late result");
    }
    if content == "save" || content == "leak" {
        msg = json!({"role":"assistant","content":null,"tool_calls":[{"id":"write-1","type":"function","function":{"name":"write_file","arguments":json!({"path":"result.txt","content":"private value"}).to_string()}}]});
    } else if last["role"] == "tool" {
        assert_eq!(last["tool_call_id"], "write-1");
        msg["content"] = json!("saved");
    }
    Json(json!({"choices":[{"message":msg,"finish_reason":"stop"}]}))
}
// An ephemeral listener can be reused by a concurrent model or HTTP
// client between releasing it and a daemon restart. Give each fixture a
// distinct port outside the usual Linux ephemeral range, including restarts.
async fn daemon_port() -> u16 {
    use std::sync::atomic::{AtomicU32, Ordering};
    static NEXT: AtomicU32 = AtomicU32::new(0);
    for _ in 0..12_000 {
        let slot = (std::process::id()
            .wrapping_mul(137)
            .wrapping_add(NEXT.fetch_add(1, Ordering::Relaxed)))
            % 12_000;
        let port = 20_000 + slot as u16;
        if TcpListener::bind(("127.0.0.1", port)).await.is_ok() {
            return port;
        }
    }
    panic!("no test port available")
}
impl Fixture {
    async fn start() -> Self {
        Self::with_unix(false).await
    }
    async fn with_unix(unix: bool) -> Self {
        let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = server.local_addr().unwrap();
        tokio::spawn(async move {
            axum::serve(
                server,
                Router::new().route("/v1/chat/completions", post(model)),
            )
            .await
            .unwrap();
        });
        let dir = tempfile::tempdir().unwrap();
        let port = daemon_port().await;
        let cfg = json!({"port":port,"realtime":{"enabled":true,"port":port},"model":"unit","api_key":"secret-provider-key","base_url":format!("http://{addr}/v1"),"unix_socket":unix,"permissions":{"files_read":true,"files_write":true}});
        fs::write(dir.path().join("test.json"), cfg.to_string()).unwrap();
        let daemon = spawn(dir.path());
        let mut f = Self {
            dir,
            port,
            key: String::new(),
            client: Client::builder()
                .timeout(Duration::from_secs(5))
                .no_proxy()
                .build()
                .unwrap(),
            daemon,
        };
        f.ready().await;
        f
    }
    async fn ready(&mut self) {
        for _ in 0..150 {
            if self.client.get(self.url("/health")).send().await.is_ok() {
                self.key = fs::read_to_string(self.dir.path().join("state/api-token"))
                    .unwrap()
                    .trim()
                    .to_owned();
                return;
            }
            assert!(
                self.daemon.try_wait().unwrap().is_none(),
                "agent exited before ready"
            );
            sleep(Duration::from_millis(30)).await;
        }
        panic!("startup timeout");
    }
    async fn restart(&mut self) {
        self.daemon.kill().unwrap();
        self.daemon.wait().unwrap();
        self.daemon = spawn(self.dir.path());
        self.ready().await;
    }
    fn url(&self, path: &str) -> String {
        format!("http://127.0.0.1:{}{path}", self.port)
    }
    fn post(&self, path: &str, b: Value) -> reqwest::RequestBuilder {
        self.client
            .post(self.url(path))
            .header("X-Clavis-Token", &self.key)
            .json(&b)
    }
    async fn send(&self, path: &str, b: Value) -> Value {
        self.post(path, b)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap()
    }
    async fn get(&self, path: &str) -> Value {
        self.client
            .get(self.url(path))
            .bearer_auth(&self.key)
            .send()
            .await
            .unwrap()
            .json()
            .await
            .unwrap()
    }
}
#[tokio::test]
async fn auth_origin_and_config() {
    let f = Fixture::start().await;
    let url = f.url("/v1/config");
    assert_eq!(f.client.get(&url).send().await.unwrap().status(), 401);
    assert_eq!(
        f.client
            .get(url)
            .bearer_auth(&f.key)
            .header("Origin", "https://example.invalid")
            .send()
            .await
            .unwrap()
            .status(),
        403
    );
    assert!(
        !f.get("/v1/config")
            .await
            .to_string()
            .contains("secret-provider-key")
    );
    assert_eq!(
        fs::metadata(f.dir.path().join("state/api-token"))
            .unwrap()
            .permissions()
            .mode()
            & 0o777,
        0o600
    );
    let tools = f.get("/v1/aif/capabilities").await;
    assert!(
        tools["names"]
            .as_array()
            .unwrap()
            .iter()
            .any(|x| x == "read_file")
    );
    assert!(
        !tools["names"]
            .as_array()
            .unwrap()
            .iter()
            .any(|x| x == "undeclared_tool")
    );
    assert_eq!(
        f.post("/v1/tools/call", json!({"name":"undeclared_tool"}))
            .send()
            .await
            .unwrap()
            .status(),
        400
    );
}
#[tokio::test]
async fn model_to_tool_restart_and_single_use() {
    let mut f = Fixture::start().await;
    let result = f
        .send(
            "/v1/chat",
            json!({"session_id":"one","message":"save","confirmed":true}),
        )
        .await;
    assert_eq!(result["status"], "waiting_approval", "{result}");
    assert!(!f.dir.path().join("state/files/result.txt").exists());
    assert!(
        !f.get("/v1/aif/approvals")
            .await
            .to_string()
            .contains("private value")
    );
    f.restart().await;
    let p = format!(
        "/v1/aif/approvals/{}/approve",
        result["approval_id"].as_str().unwrap()
    );
    let b = json!({"task_id":result["task_id"]});
    assert_eq!(
        f.post(&p, json!({"task_id":"other"}))
            .send()
            .await
            .unwrap()
            .status(),
        409
    );
    let (x, y) = tokio::join!(f.send(&p, b.clone()), f.send(&p, b));
    assert!((x["reply"] == "saved") ^ (y["reply"] == "saved"), "{x} {y}");
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/result.txt")).unwrap(),
        "private value"
    );
    let log = f.get("/v1/aif/operations").await;
    assert_eq!(log["operations"].as_array().unwrap().len(), 1);
    assert!(!log.to_string().contains("private value"));
}
#[tokio::test]
async fn denied_and_revoked_scope() {
    let f = Fixture::start().await;
    let r = f
        .send("/v1/chat", json!({"message":"leak","discussion_only":true}))
        .await;
    assert_eq!(r["status"], "failed", "{r}");
    let p = f.send("/v1/chat", json!({"message":"save"})).await;
    let a = f
        .send(
            "/v1/aif/tool-permissions",
            json!({"tool":"write_file","mode":"deny"}),
        )
        .await;
    assert_eq!(a["ok"], true);
    let r = f
        .send(
            &format!(
                "/v1/aif/approvals/{}/approve",
                p["approval_id"].as_str().unwrap()
            ),
            json!({"task_id":p["task_id"]}),
        )
        .await;
    assert_eq!(r["status"], "failed");
    assert!(!f.dir.path().join("state/files/result.txt").exists());
}
#[tokio::test]
async fn simulation_has_no_side_effects_and_each_step_is_checked() {
    let f = Fixture::start().await;
    let b = json!({"plan":{"steps":[{"id":"two","depends_on":["one"],"tool":"read_file","args":{"path":"hello.txt"}},{"id":"one","tool":"write_file","arguments":{"path":"hello.txt","content":"world"}}]}});
    let sim = f.send("/v1/aif/plan/simulate", b.clone()).await;
    assert_eq!(sim["steps"][0]["name"], "write_file", "{sim}");
    assert!(!f.dir.path().join("state/files/hello.txt").exists());
    let p = f.send("/v1/aif/plan/execute", b).await;
    let r = f
        .send(
            &format!("/v1/aif/tasks/{}/resume", p["task_id"].as_str().unwrap()),
            json!({"approval_id":p["approval_id"]}),
        )
        .await;
    assert_eq!(r["outputs"][1]["text"], "world", "{r}");
}
#[tokio::test]
async fn sse_and_cursor_replay() {
    let f = Fixture::start().await;
    let s = f
        .post("/v1/chat/stream", json!({"message":"hi"}))
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    assert!(
        s.contains("event: delta") && s.contains("你好") && s.contains("event: done"),
        "{s}"
    );
    let snap = f.get("/v1/interaction/snapshot").await;
    let event = f
        .send(
            "/v1/interaction/event",
            json!({"kind":"host_job","payload":{"id":8}}),
        )
        .await;
    assert_eq!(event["ok"], true);
    let mut r = f
        .client
        .get(f.url("/v1/interaction/stream"))
        .bearer_auth(&f.key)
        .header("Last-Event-ID", snap["cursor"].to_string())
        .send()
        .await
        .unwrap();
    let chunk = r.chunk().await.unwrap().unwrap();
    assert!(std::str::from_utf8(&chunk).unwrap().contains("host_job"));
}
#[tokio::test]
async fn memory_ttl_and_conflicts() {
    let f = Fixture::start().await;
    for val in ["Rust", "Python"] {
        let a = f
            .send(
                "/v1/aif/memory/write",
                json!({"key":"language","value":val}),
            )
            .await;
        assert_eq!(a["conflict"], val == "Python", "{a}");
    }
    f.send(
        "/v1/aif/memory/write",
        json!({"key":"expired","value":"Rust","ttl_days":0}),
    )
    .await;
    let v = f.get("/v1/aif/memory/recall?query=rust").await;
    assert_eq!(v["hits"].as_array().unwrap().len(), 1);
    assert_eq!(v["hits"][0]["key"], "language");
}
#[tokio::test]
async fn full_duplex_interrupt_discards_late_result() {
    let f = Fixture::start().await;
    let mut req = format!("ws://127.0.0.1:{}/v1/realtime", f.port)
        .into_client_request()
        .unwrap();
    req.headers_mut()
        .insert("x-clavis-token", f.key.parse().unwrap());
    let (mut ws, _) = connect_async(req).await.unwrap();
    macro_rules! recv {
        () => {{
            let frame = timeout(Duration::from_secs(3), ws.next())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            serde_json::from_str::<Value>(frame.to_text().unwrap()).unwrap()
        }};
    }
    macro_rules! send {
        ($v:expr) => {
            ws.send(Message::Text($v.to_string().into())).await.unwrap()
        };
    }
    assert_eq!(recv!()["type"], "session.ready");
    let rounds = std::env::var("CLAVIS_BENCH_ROUNDS")
        .ok()
        .and_then(|s| s.parse::<usize>().ok())
        .unwrap_or(1)
        .clamp(1, 10000);
    let warmup = if rounds > 1 { 5 } else { 0 };
    let mut samples = Vec::with_capacity(rounds);
    for i in 0..(rounds + warmup) {
        send!(json!({"type":"text","text":"slow"}));
        assert_eq!(recv!()["type"], "turn.started");
        if i == 0 {
            send!(json!({"type":"ping"}));
            assert_eq!(recv!()["type"], "pong");
        }
        sleep(Duration::from_millis(10)).await;
        let started = std::time::Instant::now();
        send!(json!({"type":"stop"}));
        assert_eq!(recv!()["type"], "turn.cancelled");
        assert_eq!(recv!()["type"], "stopped");
        let elapsed = started.elapsed();
        assert!(elapsed < Duration::from_millis(600));
        if i >= warmup {
            samples.push(elapsed);
        }
    }
    if rounds > 1 {
        samples.sort();
        eprintln!(
            "stop acknowledgement n={rounds} p50={:?} p95={:?} max={:?}",
            samples[(rounds - 1) / 2],
            samples[(rounds * 95).div_ceil(100) - 1],
            samples[rounds - 1]
        );
    }
    send!(json!({"type":"text","text":"new"}));
    let mut seen = false;
    loop {
        let v = recv!();
        assert_eq!(v["turn_id"], rounds + warmup + 1, "{v}");
        if v["type"] == "response.done" {
            assert_eq!(v["text"], "你好，Clavis");
            seen = true;
        }
        if v["type"] == "turn.done" {
            break;
        }
    }
    assert!(seen);
    sleep(Duration::from_millis(700)).await;
    send!(json!({"type":"ping"}));
    assert_eq!(recv!()["type"], "pong");
    let tasks = f.get("/v1/aif/tasks").await;
    assert_eq!(tasks["tasks"][1]["status"], "cancelled");
}

#[tokio::test]
#[ignore = "requires permission to bind AF_UNIX sockets"]
async fn unix_listener_auth() {
    let f = Fixture::with_unix(true).await;
    let client = Client::builder()
        .unix_socket(f.dir.path().join("state/clavis-rust.sock"))
        .no_proxy()
        .build()
        .unwrap();
    assert_eq!(
        client
            .get("http://localhost/v1/health")
            .bearer_auth(&f.key)
            .send()
            .await
            .unwrap()
            .status(),
        200
    );
}

#[tokio::test]
async fn busy_session_does_not_consume_approval() {
    let f = Fixture::start().await;
    let ticket = f
        .send(
            "/v1/tools/call",
            json!({"session_id":"a","name":"remember","arguments":{"key":"later","value":"later"}}),
        )
        .await;
    let p = format!(
        "/v1/aif/approvals/{}/approve",
        ticket["approval_id"].as_str().unwrap()
    );
    let body = json!({"task_id":ticket["task_id"]});
    // A pending approval owns the same conversation until resolved.
    let slow = f.post("/v1/chat", json!({"session_id":"a","message":"slow"}));
    assert_eq!(slow.send().await.unwrap().status(), 409);
    assert_eq!(
        f.send("/v1/chat", json!({"session_id":"b","message":"hello"}))
            .await["status"],
        "succeeded"
    );
    assert_eq!(f.send(&p, body.clone()).await["status"], "succeeded");
    assert_eq!(f.post(&p, body).send().await.unwrap().status(), 409);
}
#[tokio::test]
async fn local_tool_results_stay_out_of_model_history() {
    let f = Fixture::start().await;
    fs::write(
        f.dir.path().join("state/files/private.txt"),
        "private-on-disk",
    )
    .unwrap();
    let v = f
        .send(
            "/v1/chat",
            json!({"session_id":"one","message":r#"/tool read_file {"path":"private.txt"}"#}),
        )
        .await;
    assert_eq!(v["output"]["text"], "private-on-disk", "{v}");
    let answer = f
        .send(
            "/v1/chat",
            json!({"session_id":"one","message":"check history"}),
        )
        .await;
    assert_eq!(answer["reply"], "clean", "{answer}");
}
#[tokio::test]
async fn normalized_modes_and_intersection_of_scopes() {
    let f = Fixture::start().await;
    let post = f
        .send(
            "/v1/aif/tool-permissions",
            json!({"tool":"write_file","mode":" deny "}),
        )
        .await;
    assert_eq!(post["permission"]["mode"], "deny");
    let req = json!({"allowed_tools":["read_file"],"tool_allowlist":[],"plan":{"steps":[{"name":"read_file","args":{"path":"example"}}]}});
    assert_eq!(
        f.post("/v1/aif/plan/simulate", req)
            .send()
            .await
            .unwrap()
            .status(),
        403
    );
    let request = json!({"files":["hello.txt"],"options":{"allowed_tools":[]}});
    assert_eq!(
        f.post("/v1/files/analyze", request)
            .send()
            .await
            .unwrap()
            .status(),
        403
    );
}
#[tokio::test]
async fn realtime_cannot_expand_scope_and_stop_revokes_ticket() {
    let f = Fixture::start().await;
    let mut req = format!("ws://127.0.0.1:{}/v1/realtime", f.port)
        .into_client_request()
        .unwrap();
    req.headers_mut()
        .insert("x-clavis-token", f.key.parse().unwrap());
    let (mut socket, _) = connect_async(req).await.unwrap();
    macro_rules! recv {
        () => {{
            let frame = timeout(Duration::from_secs(4), socket.next())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            serde_json::from_str::<Value>(frame.to_text().unwrap()).unwrap()
        }};
    }
    assert_eq!(recv!()["type"], "session.ready");
    for limit in [true, false] {
        let mut frame = json!({"type":"text","text":"save"});
        if limit {
            frame["options"] = json!({"allowed_tools":[]});
        }
        socket
            .send(Message::Text(frame.to_string().into()))
            .await
            .unwrap();
        let mut done = false;
        loop {
            let v = recv!();
            if v["type"] == "response.done" {
                assert_eq!(
                    v["status"],
                    if limit { "failed" } else { "waiting_approval" }
                );
                done = true;
            }
            if v["type"] == "turn.done" {
                break;
            }
        }
        assert!(done);
    }
    socket
        .send(Message::Text(json!({"type":"stop"}).to_string().into()))
        .await
        .unwrap();
    assert_eq!(recv!()["type"], "approval.revoked");
    assert_eq!(recv!()["type"], "stopped");
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

#[tokio::test]
async fn agent_chat_and_multi_agent_isolation() {
    let f = Fixture::start().await;
    let agent = f
        .send(
            "/v1/agent-os/agents",
            json!({"name":"restricted","allowed_tools":[]}),
        )
        .await;
    let id = agent["agent"]["agent_id"].as_str().unwrap();
    let result = f
        .send(
            &format!("/v1/agent-os/agents/{id}/chat"),
            json!({"message":"leak"}),
        )
        .await;
    assert_eq!(result["status"], "failed");
    let r = f
        .send(
            "/v1/agent/subagents",
            json!({"goal":"hello","subagents":[{"name":"a","agent_id":id},{"name":"b"}]}),
        )
        .await;
    assert_eq!(r["ok"], true, "{r}");
    assert_ne!(r["results"][0]["session_id"], r["results"][1]["session_id"]);
}
#[tokio::test]
async fn bad_late_step_prevents_earlier_mutation() {
    let f = Fixture::start().await;
    let plan = json!({"plan":{"steps":[
        {"name":"write_file","arguments":{"path":"unwanted","content":"x"}},
        {"name":"read_file","arguments":{"path":123}}
    ]}});
    let r = f.post("/v1/aif/plan/execute", plan).send().await.unwrap();
    assert_eq!(r.status(), 400);
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert!(!f.dir.path().join("state/files/unwanted").exists());
}

mod app_server;
mod duplex;
mod missions;
mod recovery;
mod teams;

#[tokio::test]
async fn app_server_requires_token_and_rejects_browser_origins() {
    let f = Fixture::start().await;
    for origin in [true, false] {
        let mut req = format!("ws://127.0.0.1:{}/v1/app-server", f.port)
            .into_client_request()
            .unwrap();
        if origin {
            req.headers_mut()
                .insert("x-clavis-token", f.key.parse().unwrap());
            req.headers_mut()
                .insert("origin", "https://example.test".parse().unwrap());
        }
        let err = connect_async(req).await.unwrap_err();
        let tokio_tungstenite::tungstenite::Error::Http(r) = err else {
            panic!("{err}")
        };
        assert_eq!(r.status().as_u16(), if origin { 403 } else { 401 });
    }
}

#[tokio::test]
async fn a_one_shot_ticket_cannot_turn_into_a_reusable_grant_on_restart() {
    let mut f = Fixture::start().await;
    let req =
        json!({"session_id":"held","name":"write_file","arguments":{"path":"first","content":"a"}});
    let first = f.send("/v1/tools/call", req).await;
    let changed = f
        .send(
            "/v1/aif/tool-permissions",
            json!({"tool":"write_file","mode":"ask_first_time"}),
        )
        .await;
    assert_eq!(changed["permission"]["granted"], false);
    f.restart().await;
    let url = format!(
        "/v1/aif/tasks/{}/resume",
        first["task_id"].as_str().unwrap()
    );
    let second = f
        .send(&url, json!({"approval_id":first["approval_id"]}))
        .await;
    assert_eq!(second["status"], "waiting_approval", "{second}");
    assert_ne!(second["approval_id"], first["approval_id"]);
    assert!(!f.dir.path().join("state/files/first").exists());
    let other = f
        .send(
            "/v1/tools/call",
            json!({"name":"write_file","arguments":{"path":"other","content":"b"}}),
        )
        .await;
    assert_eq!(other["status"], "waiting_approval");
    let done = f
        .send(&url, json!({"approval_id":second["approval_id"]}))
        .await;
    assert_eq!(done["status"], "succeeded", "{done}");
}

#[tokio::test]
async fn harness_http_task_acknowledges_admission_and_persists_results() {
    let f = Fixture::start().await;
    let ack = f
        .post(
            "/v1/harness/tasks",
            json!({"message":"inspect workspace","session_id":"runner"}),
        )
        .send()
        .await
        .unwrap();
    assert_eq!(ack.status(), 202);
    let ack: Value = ack.json().await.unwrap();
    assert_eq!(ack["session_id"], "runner");
    let task = ack["task_id"].as_str().unwrap();
    let uri = format!("/v1/harness/tasks/{task}");
    let result = timeout(Duration::from_secs(5), async {
        loop {
            let r = f.get(&uri).await;
            if r["task"]["status"] != "running" {
                break r;
            }
            sleep(Duration::from_millis(20)).await;
        }
    })
    .await
    .unwrap();
    assert_eq!(result["task"]["status"], "succeeded", "{result}");
    assert_eq!(result["task"]["reply"], "Workspace checked");
    assert_eq!(result["plan"]["steps"][0]["state"], "completed");
    assert!(!result["plan"].to_string().contains("arguments"));
    let timeline = f
        .get(&format!(
            "/v1/harness/timeline?session_id=runner&task_id={task}&after=0"
        ))
        .await;
    assert!(
        timeline["events"].as_array().unwrap().len() >= 4,
        "{timeline}"
    );
    let history = f
        .get("/v1/harness/history?session_id=runner&q=workspace")
        .await;
    assert_eq!(history["matches"].as_array().unwrap().len(), 1);
    assert_eq!(
        f.get("/v1/harness/history?session_id=another&q=workspace")
            .await["matches"],
        json!([])
    );
}

#[tokio::test]
async fn harness_http_interrupt_requires_task_and_session() {
    let f = Fixture::start().await;
    let ack = f
        .send(
            "/v1/harness/tasks",
            json!({"message":"slow","planning":false,"session_id":"reader"}),
        )
        .await;
    let task = ack["task_id"].as_str().unwrap();
    let uri = format!("/v1/harness/tasks/{task}");
    assert_ne!(
        f.send(&format!("{uri}/interrupt"), json!({"session_id":"other"}))
            .await["ok"],
        true
    );
    assert_eq!(
        f.send(&format!("{uri}/interrupt"), json!({"session_id":"reader"}))
            .await["ok"],
        true
    );
    let state = f.get(&uri).await;
    assert_eq!(state["task"]["status"], "cancelled", "{state}");
}

#[tokio::test]
async fn changing_the_workspace_requires_a_fresh_file_approval() {
    let mut f = Fixture::start().await;
    let pending = f
        .send(
            "/v1/tools/call",
            json!({"name":"write_file","arguments":{"path":"note","content":"hello"}}),
        )
        .await;
    assert_eq!(pending["status"], "waiting_approval");
    let old = f.dir.path().join("state/files/note");
    let other = f.dir.path().join("other");
    fs::create_dir(&other).unwrap();
    let config = f.dir.path().join("test.json");
    let mut settings: Value = serde_json::from_slice(&fs::read(&config).unwrap()).unwrap();
    settings["workspace"] = json!(other);
    fs::write(config, settings.to_string()).unwrap();
    f.restart().await;

    let task = pending["task_id"].as_str().unwrap();
    let url = format!("/v1/aif/tasks/{task}/resume");
    let ticket = json!({"approval_id":pending["approval_id"]});
    let again = f.send(&url, ticket.clone()).await;
    assert_eq!(again["status"], "waiting_approval", "{again}");
    assert_ne!(again["approval_id"], pending["approval_id"]);
    assert_eq!(f.post(&url, ticket).send().await.unwrap().status(), 409);
    assert!(!old.exists() && !other.join("note").exists());
    let report = format!("/v1/harness/tasks/{task}");
    assert_eq!(f.get(&report).await["operations"], json!([]));
    let done = f
        .send(&url, json!({"approval_id":again["approval_id"]}))
        .await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(fs::read_to_string(other.join("note")).unwrap(), "hello");
    assert!(!old.exists());
    assert_eq!(
        f.get(&report).await["operations"].as_array().unwrap().len(),
        1
    );
}

#[tokio::test]
async fn read_only_delegation_enforces_both_scopes_and_executes_real_file_reads() {
    let f = Fixture::start().await;
    let mut req = json!({"goal":"worker-read-check","allowed_tools":["list_files","write_file"],"subagents":[{"name":"investigator","mode":"read_only","allowed_tools":["list_files"]}]});
    let result = f.send("/v1/agent/subagents", req.clone()).await;
    assert_eq!(result["results"][0]["reply"], "inspected", "{result}");
    assert_eq!(result["results"][0]["usage"]["tool_attempts"], 1);
    req["allowed_tools"] = json!(["write_file"]);
    assert_ne!(f.send("/v1/agent/subagents", req.clone()).await["ok"], true);
    req["subagents"][0]["allowed_tools"] = json!(["write_file"]);
    assert_ne!(f.send("/v1/agent/subagents", req.clone()).await["ok"], true);
    req["allowed_tools"] = json!(["list_files"]);
    req["subagents"][0]["allowed_tools"] = json!(["list_files"]);
    req["discussion_only"] = json!(true);
    assert_ne!(f.send("/v1/agent/subagents", req).await["ok"], true);
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

#[tokio::test]
async fn pause_resume_via_http_keeps_goal_id_and_stops_other_sessions() {
    let mut f = Fixture::start().await;
    let ack = f
        .send(
            "/v1/harness/tasks",
            json!({"message":"pause me","session_id":"held"}),
        )
        .await;
    let task = ack["task_id"].as_str().unwrap();
    let uri = format!("/v1/harness/tasks/{task}");
    let pause = timeout(Duration::from_secs(3), async {
        loop {
            let r = f
                .send(&format!("{uri}/pause"), json!({"session_id":"held"}))
                .await;
            if r["ok"] == true {
                break r;
            }
            sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .unwrap();
    assert_eq!(pause["status"], "pause_requested");
    timeout(Duration::from_secs(3), async {
        while f.get(&uri).await["task"]["status"] != "paused" {
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    f.restart().await;
    assert_eq!(f.get(&uri).await["task"]["status"], "paused");
    assert_ne!(
        f.send(&format!("{uri}/resume"), json!({"session_id":"other"}))
            .await["ok"],
        true
    );
    let r = f
        .send(&format!("{uri}/resume"), json!({"session_id":"held"}))
        .await;
    assert_eq!(r["status"], "succeeded", "{r}");
    assert_eq!(r["task_id"], task);
    assert_eq!(r["plan"]["verification"], "model_reviewed");
    let report = f.get(&uri).await;
    assert_eq!(report["operations"].as_array().unwrap().len(), 1);
}

#[tokio::test]
async fn inspect_pending_patch_after_restart_then_consume_once() {
    let mut f = Fixture::start().await;
    let root = f.dir.path().join("state/files");
    for name in ["a", "b"] {
        fs::write(root.join(name), "old").unwrap();
    }
    let changes = json!([{"path":"a","old_text":"old","new_text":"new-a"},{"path":"b","old_text":"old","new_text":"new-b"}]);
    let preview = f
        .send(
            "/v1/tools/call",
            json!({"name":"preview_patch_set","arguments":{"edits":changes}}),
        )
        .await;
    let args = json!({"base":preview["output"]["base"],"edits":changes});
    let run = f
        .send(
            "/v1/tools/call",
            json!({"name":"apply_patch_set","arguments":args}),
        )
        .await;
    assert_eq!(run["status"], "waiting_approval", "{run}");
    assert!(!run.to_string().contains("new-a"));
    f.restart().await;
    let path = format!("/v1/aif/approvals/{}", run["approval_id"].as_str().unwrap());
    let task = json!({"task_id":run["task_id"]});
    assert_ne!(
        f.send(&format!("{path}/patch"), json!({"task_id":"other"}))
            .await["ok"],
        true
    );
    let review = f.send(&format!("{path}/patch"), task.clone()).await;
    assert_eq!(review["arguments"], args, "{review}");
    assert_eq!(fs::read_to_string(root.join("a")).unwrap(), "old");
    let result = f.send(&format!("{path}/approve"), task.clone()).await;
    assert_eq!(result["status"], "succeeded", "{result}");
    assert_eq!(result["output"]["changed"], 2);
    assert_eq!(fs::read_to_string(root.join("b")).unwrap(), "new-b");
    let expired = f.send(&format!("{path}/patch"), task).await;
    assert!(!expired.to_string().contains("new-a"));
}

#[tokio::test]
async fn mcp_prompt_catalog_is_local_and_restart_requires_a_fresh_approval() {
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let markers = f.dir.path().join("starts");
    let mut config: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    let script = r#"
        set -e
        echo started >> "$MARKER"
        read init
        echo '{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25","capabilities":{"prompts":{}}}}'
        read ready
        read request
        echo '{"jsonrpc":"2.0","id":2,"result":{"messages":[{"role":"user","content":{"type":"text","text":"reference"}}]}}'
    "#;
    config["mcp"] = json!({"enabled":true,"servers":{"templates":{
        "enabled":true,"command":"/bin/sh","args":["-c",script],"env":{"MARKER":markers},"prompts":{"help":{}}
    }}});
    fs::write(path, config.to_string()).unwrap();
    f.restart().await;
    let catalog = f.get("/v1/mcp/tools").await;
    let names: Vec<_> = catalog["tools"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v["name"].as_str().unwrap())
        .collect();
    assert_eq!(names, ["mcp_list_prompts", "mcp_get_prompt"]);
    assert_eq!(f.get("/v1/mcp").await["servers"][0]["prompt_count"], 1);
    assert!(!markers.exists());
    let first = f
        .send(
            "/v1/mcp/call",
            json!({"name":"mcp_get_prompt","arguments":{"server":"templates","name":"help"}}),
        )
        .await;
    assert_eq!(first["status"], "waiting_approval", "{first}");
    f.restart().await;
    let url = format!(
        "/v1/aif/tasks/{}/resume",
        first["task_id"].as_str().unwrap()
    );
    let second = f
        .send(&url, json!({"approval_id":first["approval_id"]}))
        .await;
    assert_eq!(second["status"], "waiting_approval", "{second}");
    assert_ne!(first["approval_id"], second["approval_id"]);
    assert!(!markers.exists());
    let done = f
        .send(&url, json!({"approval_id":second["approval_id"]}))
        .await;
    assert_eq!(done["status"], "succeeded", "{done}");
    assert_eq!(done["output"]["untrusted"], true);
    assert_eq!(fs::read_to_string(markers).unwrap(), "started\n");
}
