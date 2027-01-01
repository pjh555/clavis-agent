//! All protocol checks cross the real daemon, WebSocket and SQLite boundaries.
use super::*;
use tokio_tungstenite::{MaybeTlsStream, WebSocketStream};
struct Peer(WebSocketStream<MaybeTlsStream<tokio::net::TcpStream>>);
impl Peer {
    async fn connect(f: &Fixture) -> Self {
        let mut req = format!("ws://127.0.0.1:{}/v1/app-server", f.port)
            .into_client_request()
            .unwrap();
        req.headers_mut()
            .insert("x-clavis-token", f.key.parse().unwrap());
        Self(connect_async(req).await.unwrap().0)
    }
    async fn recv(&mut self) -> Value {
        let packet = timeout(Duration::from_secs(4), self.0.next())
            .await
            .expect("no response")
            .unwrap()
            .unwrap();
        serde_json::from_str(packet.to_text().unwrap()).unwrap()
    }
    async fn send(&mut self, v: Value) {
        self.0
            .send(Message::Text(v.to_string().into()))
            .await
            .unwrap();
    }
    async fn request(&mut self, id: i64, method: &str, params: Value) -> Value {
        self.send(json!({"id":id,"method":method,"params":params}))
            .await;
        loop {
            let v = self.recv().await;
            if v["id"] == id {
                return v;
            }
            assert!(
                v["method"].as_str().is_some_and(|s| s.starts_with("item/")),
                "{v}"
            );
        }
    }
    async fn ready(f: &Fixture) -> Self {
        let mut p = Self::connect(f).await;
        assert!(p.request(0, "thread/start", json!({})).await["error"].is_object());
        let v = p
            .request(1, "initialize", json!({"clientInfo":{"name":"test"}}))
            .await;
        assert_eq!(v["result"]["protocol"], "clavis/2");
        p.send(json!({"method":"initialized"})).await;
        p
    }
    async fn thread(&mut self) -> Value {
        let r = self.request(2, "thread/start", json!({})).await;
        let sid = r["result"]["thread"]["id"].clone();
        assert!(sid.is_string(), "{r}");
        let v = self.recv().await;
        assert_eq!(v["method"], "thread/started");
        assert_eq!(v["params"]["thread"]["id"], sid);
        sid
    }
    async fn start(&mut self, sid: &Value, input: &str) -> Value {
        let r = self
            .request(
                3,
                "turn/start",
                json!({"threadId":sid,"input":[{"type":"text","text":input}]}),
            )
            .await;
        let task = r["result"]["turn"]["id"].clone();
        assert!(task.is_string(), "{r}");
        let started = self.recv().await;
        assert_eq!(started["method"], "turn/started");
        assert_eq!(started["params"]["turn"]["id"], task);
        task
    }
    async fn through(&mut self, method: &str) -> Vec<Value> {
        let mut all = Vec::new();
        for _ in 0..40 {
            let v = self.recv().await;
            assert!(v["error"].is_null(), "{v}");
            let done = v["method"] == method;
            all.push(v);
            if done {
                return all;
            }
        }
        panic!("missing notification {method}");
    }
}

#[tokio::test]
async fn approve_after_restart_and_read_durable_items() {
    let mut f = Fixture::start().await;
    let mut p = Peer::ready(&f).await;
    let sid = p.thread().await;
    let task = p.start(&sid, "save").await;
    let events = p.through("item/tool/requestApproval").await;
    let req = events.last().unwrap();
    assert_eq!(req["params"]["turnId"], task);
    assert!(!req.to_string().contains("private value"));
    drop(p);
    f.restart().await;
    let mut p = Peer::ready(&f).await;
    let r = p.request(4, "thread/resume", json!({"threadId":sid})).await;
    assert_eq!(
        r["result"]["thread"]["turns"][0]["status"], "waitingApproval",
        "{r}"
    );
    assert_eq!(p.recv().await["id"], req["id"]);
    let answer = json!({"id":req["id"],"result":{"decision":"accept"}});
    p.send(answer.clone()).await;
    let ev = p.through("turn/completed").await;
    let tool = ev
        .iter()
        .find(|e| e["method"] == "item/started" && e["params"]["item"]["name"] == "write_file")
        .unwrap();
    let tool_id = &tool["params"]["item"]["id"];
    assert!(
        ev.iter()
            .any(|e| e["method"] == "item/completed" && e["params"]["item"]["id"] == *tool_id)
    );
    assert!(
        ev.iter()
            .any(|e| e["method"] == "item/agentMessage/delta" && e["params"]["delta"] == "saved")
    );
    assert_eq!(ev.last().unwrap()["params"]["turn"]["status"], "completed");
    p.send(answer).await;
    assert!(p.recv().await["error"].is_object());
    let r = p.request(5, "thread/read", json!({"threadId":sid})).await;
    assert_eq!(
        r["result"]["thread"]["turns"][0]["items"][1]["id"],
        *tool_id
    );
    assert!(!r.to_string().contains("private value"));
    assert!(!r.to_string().contains("approval:"));
    assert_eq!(
        fs::read_to_string(f.dir.path().join("state/files/result.txt")).unwrap(),
        "private value"
    );
}
#[tokio::test]
async fn steer_abandons_slow_proposal_and_persists_new_input() {
    let f = Fixture::start().await;
    let mut p = Peer::ready(&f).await;
    let sid = p.thread().await;
    let turn = p.start(&sid, "slow").await;
    let steer = |task: &Value| json!({"threadId":sid,"expectedTurnId":task,"input":[{"type":"text","text":"new direction"}]});
    assert!(p.request(5, "turn/steer", steer(&json!("wrong"))).await["error"].is_object());
    let ack = p.request(6, "turn/steer", steer(&turn)).await;
    assert_eq!(ack["result"]["turnId"], turn, "{ack}");
    let ev = p.through("turn/completed").await;
    assert!(
        ev.iter()
            .any(|e| e["params"]["item"]["text"] == "你好，Clavis")
    );
    assert!(!json!(ev).to_string().contains("late result"));
    assert!(p.request(7, "turn/steer", steer(&turn)).await["error"].is_object());
    let r = f
        .send(
            "/v1/chat",
            json!({"session_id":sid,"message":"history after steer"}),
        )
        .await;
    assert_eq!(r["reply"], "retained", "{r}");
}
#[tokio::test]
async fn interrupt_requires_matching_thread_and_turn_and_disconnect_retires() {
    let f = Fixture::start().await;
    let mut p = Peer::ready(&f).await;
    let a = p.thread().await;
    let b = p.thread().await;
    let task = p.start(&a, "slow").await;
    let r = p
        .request(4, "turn/interrupt", json!({"threadId":b,"turnId":task}))
        .await;
    assert!(r["error"].is_object(), "{r}");
    assert_eq!(
        f.post("/v1/chat", json!({"session_id":a,"message":"second"}))
            .send()
            .await
            .unwrap()
            .status(),
        409
    );
    let ack = p
        .request(5, "turn/interrupt", json!({"threadId":a,"turnId":task}))
        .await;
    assert_eq!(ack["result"], json!({}));
    let ev = p.through("turn/completed").await;
    assert_eq!(
        ev.last().unwrap()["params"]["turn"]["status"],
        "interrupted"
    );
    let new_id = p.start(&a, "slow").await;
    assert_ne!(task, new_id);
    assert!(
        p.request(6, "turn/interrupt", json!({"threadId":a,"turnId":task}))
            .await["error"]
            .is_object()
    );
    p.0.close(None).await.unwrap();
    for _ in 0..70 {
        let answer = f
            .get(&format!(
                "/v1/aif/execution-runs?task_id={}",
                new_id.as_str().unwrap()
            ))
            .await;
        if answer["runs"][0]["status"] == "cancelled" {
            return;
        }
        sleep(Duration::from_millis(5)).await;
    }
    panic!("disconnected task still active")
}
#[tokio::test]
async fn reject_and_interrupt_suspended_work_are_terminal() {
    let f = Fixture::start().await;
    let mut p = Peer::ready(&f).await;
    let sid = p.thread().await;
    for reject in [true, false] {
        let t = p.start(&sid, "save").await;
        let ev = p.through("item/tool/requestApproval").await;
        let ticket = &ev.last().unwrap()["id"];
        if reject {
            p.send(json!({"id":ticket,"result":{"decision":"decline"}}))
                .await;
        } else {
            let ack = p
                .request(4, "turn/interrupt", json!({"threadId":sid,"turnId":t}))
                .await;
            assert_eq!(ack["result"], json!({}));
        }
        let done = p.recv().await;
        assert_eq!(done["method"], "turn/completed");
        assert_eq!(
            done["params"]["turn"]["status"],
            if reject { "rejected" } else { "interrupted" }
        );
        p.send(json!({"id":ticket,"result":{"decision":"accept"}}))
            .await;
        assert!(p.recv().await["error"].is_object());
        assert!(!f.dir.path().join("state/files/result.txt").exists());
    }
}

#[tokio::test]
async fn cli_negotiates_protocol_and_exposes_notifications() {
    use std::io::Write;
    let f = Fixture::start().await;
    let mut child = Command::new(env!("CARGO_BIN_EXE_clavisctl"))
        .arg("app-server")
        .env("CLAVIS_AGENT_CONFIG", f.dir.path().join("test.json"))
        .env("CLAVIS_AGENT_STATE", f.dir.path().join("state"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    writeln!(
        child.stdin.take().unwrap(),
        "{}",
        json!({"id":1,"method":"thread/start","params":{}})
    )
    .unwrap();
    let result = child.wait_with_output().unwrap();
    assert!(result.status.success());
    let lines = String::from_utf8(result.stdout).unwrap();
    let events: Vec<Value> = lines
        .lines()
        .map(|v| serde_json::from_str(v).unwrap())
        .collect();
    assert_eq!(events[0]["result"]["protocol"], "clavis/2");
    assert_eq!(
        events[1]["result"]["thread"]["id"],
        events[2]["params"]["thread"]["id"]
    );
    assert!(!lines.contains(&f.key));
}

#[tokio::test]
async fn harness_app_server_plan_updates_are_bound_to_the_live_turn() {
    let f = Fixture::start().await;
    let mut peer = Peer::ready(&f).await;
    let sid = peer.thread().await;
    let answer=peer.request(3,"turn/start",json!({"threadId":sid,"input":[{"type":"text","text":"inspect workspace"}],"planning":true})).await;
    let id = &answer["result"]["turn"]["id"];
    assert!(id.is_string(), "{answer}");
    let events = peer.through("turn/completed").await;
    let steps: Vec<_> = events
        .iter()
        .filter(|v| v["method"] == "turn/plan/updated")
        .filter_map(|v| {
            assert_eq!(v["params"]["threadId"], sid);
            assert_eq!(&v["params"]["turnId"], id);
            v["params"]["plan"]["steps"][0]["state"].as_str()
        })
        .collect();
    assert_eq!(steps, ["pending", "running", "completed"]);
    assert_eq!(
        events.last().unwrap()["params"]["turn"]["status"],
        "completed"
    );
}

#[tokio::test]
async fn rpc_pipe_eof_does_not_cancel_slow_turn_or_hang_on_approval() {
    use std::io::Write;
    let f = Fixture::start().await;
    for (message, event) in [
        ("slow", "turn/completed"),
        ("save", "item/tool/requestApproval"),
    ] {
        let sid = Peer::ready(&f).await.thread().await;
        let mut child = Command::new(env!("CARGO_BIN_EXE_clavisctl"))
            .arg("app-server")
            .env("CLAVIS_AGENT_CONFIG", f.dir.path().join("test.json"))
            .env("CLAVIS_AGENT_STATE", f.dir.path().join("state"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        let mut input = child.stdin.take().unwrap();
        writeln!(
            input,
            "{}",
            json!({"id":1,"method":"thread/resume","params":{"threadId":sid}})
        )
        .unwrap();
        writeln!(input,"{}",json!({"id":2,"method":"turn/start","params":{"threadId":sid,"input":[{"type":"text","text":message}]}})).unwrap();
        drop(input);
        let deadline = std::time::Instant::now() + Duration::from_secs(6);
        while child.try_wait().unwrap().is_none() {
            if std::time::Instant::now() > deadline {
                let _ = child.kill();
                let _ = child.wait();
                panic!("CLI did not exit on {event}");
            }
            sleep(Duration::from_millis(10)).await;
        }
        let output = child.wait_with_output().unwrap();
        let lines = String::from_utf8(output.stdout).unwrap();
        assert!(
            output.status.success()
                && lines
                    .lines()
                    .any(|l| serde_json::from_str::<Value>(l).unwrap()["method"] == event),
            "{lines}"
        );
        if message == "slow" {
            assert!(lines.contains("late result"), "{lines}");
        }
    }
}
