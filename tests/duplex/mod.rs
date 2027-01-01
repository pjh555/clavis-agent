//! Exercise the authenticated socket against the loopback model in daemon.rs.
use super::*;
mod dates;
mod devices;
mod drafts;
mod mandarin;
mod native;
mod offline;
mod paraformer;
mod progressive;
mod schedule;
mod stream_tts;
mod voice_pipe;
mod vosk;

type Socket =
    tokio_tungstenite::WebSocketStream<tokio_tungstenite::MaybeTlsStream<tokio::net::TcpStream>>;

async fn send(socket: &mut Socket, body: Value) {
    socket
        .send(Message::Text(body.to_string().into()))
        .await
        .unwrap();
}

async fn receive(socket: &mut Socket) -> Value {
    receive_within(socket, Duration::from_secs(4)).await
}

async fn receive_within(socket: &mut Socket, wait: Duration) -> Value {
    let frame = timeout(wait, socket.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    serde_json::from_str(frame.to_text().unwrap()).unwrap()
}

#[tokio::test]
async fn steer_replaces_generation_in_the_same_turn_and_cannot_expand_scope() {
    let f = Fixture::start().await;
    let mut req = format!("ws://127.0.0.1:{}/v1/realtime", f.port)
        .into_client_request()
        .unwrap();
    req.headers_mut()
        .insert("x-clavis-token", f.key.parse().unwrap());
    let (mut ws, _) = connect_async(req).await.unwrap();
    let ready = receive(&mut ws).await;
    assert_eq!(ready["type"], "session.ready");
    let mut previous = json!("unknown");
    for replacement in ["chat", "save"] {
        send(
            &mut ws,
            json!({"type":"text","text":"slow","discussion_only":true}),
        )
        .await;
        let start = receive(&mut ws).await;
        assert_eq!(start["type"], "turn.started");
        send(
            &mut ws,
            json!({"type":"steer","task_id":previous,"text":"wrong"}),
        )
        .await;
        let stale = receive(&mut ws).await;
        assert_eq!(stale["type"], "error", "{stale}");
        let task = &start["task_id"];
        send(
            &mut ws,
            json!({
                "type":"steer","task_id":task,"text":replacement,
                "session_id":"spoofed","allowed_tools":["write_file"]
            }),
        )
        .await;
        let mut interrupted = false;
        let mut finished = false;
        loop {
            let event = receive(&mut ws).await;
            assert_eq!(event["session_id"], ready["session_id"]);
            assert_eq!(event["turn_id"], start["turn_id"]);
            match event["type"].as_str().unwrap() {
                "response.interrupted" => interrupted = true,
                "response.delta" => assert!(interrupted),
                "response.done" => {
                    assert!(interrupted);
                    assert_eq!(&event["task_id"], task);
                    if replacement == "chat" {
                        assert_eq!(event["text"], "你好，Clavis");
                        assert_eq!(event["status"], "succeeded");
                    } else {
                        assert_eq!(event["status"], "failed");
                        assert!(event["approval_id"].is_null());
                    }
                    finished = true;
                }
                "turn.done" => break,
                _ => panic!("unexpected event {event}"),
            }
        }
        assert!(finished);
        previous = task.clone();
    }
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

async fn live(f: &Fixture) -> Socket {
    let mut req = format!("ws://127.0.0.1:{}/v1/realtime", f.port)
        .into_client_request()
        .unwrap();
    req.headers_mut()
        .insert("x-clavis-token", f.key.parse().unwrap());
    let mut ws = connect_async(req).await.unwrap().0;
    assert_eq!(receive(&mut ws).await["type"], "session.ready");
    ws
}
async fn expect(ws: &mut Socket, kind: &str) -> Value {
    let v = receive(ws).await;
    assert_eq!(v["type"], kind, "{v}");
    v
}
async fn through(ws: &mut Socket, kind: &str) -> Vec<Value> {
    through_within(ws, kind, Duration::from_secs(4)).await
}
async fn through_within(ws: &mut Socket, kind: &str, wait: Duration) -> Vec<Value> {
    let mut events = Vec::new();
    for _ in 0..40 {
        let v = receive_within(ws, wait).await;
        assert_ne!(v["type"], "error", "{v}");
        let done = v["type"] == kind;
        events.push(v);
        if done {
            return events;
        }
    }
    panic!("missing {kind}")
}

#[tokio::test]
async fn external_partials_are_inert_and_finals_are_single_use_and_keep_the_original_scope() {
    let f = Fixture::start().await;
    let mut ws = live(&f).await;
    send(&mut ws, json!({"type":"text","text":"slow"})).await;
    expect(&mut ws, "turn.started").await;
    send(&mut ws, json!({"type":"speech.start","allowed_tools":[]})).await;
    expect(&mut ws, "turn.cancelled").await;
    let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
    send(
        &mut ws,
        json!({"type":"speech.partial","utterance":seq,"text":"save"}),
    )
    .await;
    expect(&mut ws, "speech.partial").await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
    let command =
        json!({"type":"speech.final","utterance":seq,"text":"save","allowed_tools":["write_file"]});
    send(&mut ws, command.clone()).await;
    expect(&mut ws, "speech.final").await;
    let packets = through(&mut ws, "turn.done").await;
    assert!(
        packets
            .iter()
            .any(|p| p["type"] == "response.done" && p["status"] == "failed"),
        "{packets:?}"
    );
    send(&mut ws, command).await;
    expect(&mut ws, "error").await;
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert!(!f.dir.path().join("state/files/result.txt").exists());
}

#[tokio::test]
async fn delegated_slow_task_and_foreground_output_are_independent() {
    let f = Fixture::start().await;
    let mut ws = live(&f).await;
    send(
        &mut ws,
        json!({"type":"task.delegate","planning":false,"text":"slow"}),
    )
    .await;
    let task = expect(&mut ws, "task.delegated").await;
    assert_ne!(task["session_id"], task["thread_id"]);
    let start = expect(&mut ws, "task.event").await;
    assert_eq!(start["event"]["type"], "turn.started");
    send(
        &mut ws,
        json!({"type":"text","text":"hello","output":"client"}),
    )
    .await;
    let events = through(&mut ws, "turn.done").await;
    assert!(
        events
            .iter()
            .any(|v| v["type"] == "playback.started" && v["text"] == "你好，Clavis")
    );
    assert!(events.iter().all(|v| v["type"] != "task.done"));
    let events = through(&mut ws, "task.done").await;
    assert!(events.iter().all(|v| v["task_id"] == task["task_id"]));
    assert!(events.iter().any(|v| v["event"]["text"] == "late result"));
    send(&mut ws, json!({"type":"task.status"})).await;
    assert_eq!(
        expect(&mut ws, "task.status").await["task"]["status"],
        "succeeded"
    );
}
#[tokio::test]
async fn delegated_approval_survives_new_text_but_not_an_explicit_stop() {
    let f = Fixture::start().await;
    let mut ws = live(&f).await;
    send(
        &mut ws,
        json!({"type":"task.delegate","planning":false,"text":"save"}),
    )
    .await;
    let task = expect(&mut ws, "task.delegated").await;
    let events = through(&mut ws, "task.done").await;
    assert!(
        events
            .iter()
            .any(|v| v["event"]["status"] == "waiting_approval")
    );
    send(&mut ws, json!({"type":"text","text":"/status"})).await;
    through(&mut ws, "turn.done").await;
    assert_eq!(
        f.get("/v1/aif/approvals").await["approvals"][0]["task_id"],
        task["task_id"]
    );
    send(&mut ws, json!({"type":"task.delegate","text":"new"})).await;
    expect(&mut ws, "error").await;
    send(&mut ws, json!({"type":"stop"})).await;
    expect(&mut ws, "task.stopped").await;
    expect(&mut ws, "stopped").await;
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

#[tokio::test]
async fn pcm_barge_in_invalidates_old_transcript_and_clears_host_context() {
    let f = Fixture::start().await;
    let mut ws = live(&f).await;
    send(
        &mut ws,
        json!({"type":"context.publish","topic":"run","data":{"label":"private event"}}),
    )
    .await;
    let ack = expect(&mut ws, "context.published").await;
    assert!(!ack.to_string().contains("private event"));
    send(&mut ws, json!({"type":"audio.start","source":"pcm"})).await;
    expect(&mut ws, "audio.started").await;
    send(&mut ws, json!({"type":"text","text":"slow"})).await;
    expect(&mut ws, "turn.started").await;
    ws.send(Message::Binary(vec![7; 3 * 640].into()))
        .await
        .unwrap();
    expect(&mut ws, "turn.cancelled").await;
    let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
    let final_message = json!({"type":"speech.final","utterance":seq,"text":"save"});
    send(&mut ws, final_message.clone()).await;
    expect(&mut ws, "error").await;
    ws.send(Message::Binary(vec![0; 24 * 640].into()))
        .await
        .unwrap();
    expect(&mut ws, "speech.ended").await;
    send(&mut ws, json!({"type":"stop"})).await;
    expect(&mut ws, "stopped").await;
    send(&mut ws, final_message).await;
    expect(&mut ws, "error").await;
    send(
        &mut ws,
        json!({"type":"text","context_topics":["run"],"text":"hello"}),
    )
    .await;
    expect(&mut ws, "error").await;
    send(&mut ws, json!({"type":"context.list"})).await;
    assert_eq!(expect(&mut ws, "context.list").await["topics"], json!([]));
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
}

#[tokio::test]
async fn voice_service_roundtrip_on_loopback_without_hardware() {
    use axum::{
        body::{Body, Bytes},
        http::HeaderMap,
    };
    async fn asr(h: HeaderMap, body: Bytes) -> Json<Value> {
        assert!(
            h["content-type"]
                .to_str()
                .unwrap()
                .starts_with("multipart/form-data; boundary=")
        );
        assert!(h.get("authorization").is_none());
        assert!(body.windows(4).any(|b| b == b"RIFF"));
        assert!(body.windows(4).any(|b| b == b"WAVE"));
        Json(json!({"text":"hello"}))
    }
    async fn tts(Json(body): Json<Value>) -> ([(&'static str, &'static str); 1], Body) {
        assert_eq!(body["response_format"], "pcm");
        let payload = match body["input"].as_str() {
            Some("你好，Clavis") => Body::from(vec![9; 9600]),
            Some("late result") => {
                // A synthesizer stuck after the first frame must not block input.
                let first = Ok::<_, std::convert::Infallible>(Bytes::from_static(&[1, 2]));
                Body::from_stream(
                    futures_util::stream::iter([first]).chain(futures_util::stream::pending()),
                )
            }
            _ => panic!("unexpected synthesis request: {body}"),
        };
        ([("Content-Type", "audio/pcm")], payload)
    }
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(
            listener,
            Router::new()
                .route("/asr", post(asr))
                .route("/tts", post(tts)),
        )
        .await
        .unwrap();
    });
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["voice"] = json!({
        "enabled":true,"asr":{"model":"asr","endpoint":format!("http://{addr}/asr")},
        "tts":{"model":"say","voice":"unit","endpoint":format!("http://{addr}/tts")}
    });
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let mut ws = live(&f).await;
    send(
        &mut ws,
        json!({"type":"audio.start","source":"pcm","transcriber":"provider","output":"pcm"}),
    )
    .await;
    expect(&mut ws, "audio.started").await;
    let mut samples = vec![7; 4 * 640];
    samples.extend(vec![0; 26 * 640]);
    ws.send(Message::Binary(samples.into())).await.unwrap();
    expect(&mut ws, "speech.started").await;
    expect(&mut ws, "speech.ended").await;
    assert_eq!(expect(&mut ws, "speech.final").await["text"], "hello");
    let mut count = 0;
    let mut speaking = false;
    let mut done = false;
    for _ in 0..40 {
        let frame = timeout(Duration::from_secs(5), ws.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        if let Message::Binary(bytes) = frame {
            assert!(
                speaking
                    && bytes.len() <= 4096
                    && bytes.len() % 2 == 0
                    && bytes.iter().all(|b| *b == 9)
            );
            count += bytes.len();
        } else {
            let event: Value = serde_json::from_str(frame.to_text().unwrap()).unwrap();
            match event["type"].as_str().unwrap() {
                "playback.started" => {
                    assert_eq!(event["rate"], 24000);
                    speaking = true;
                }
                "playback.finished" => {
                    assert_eq!(event["ok"], true, "{event}");
                    speaking = false;
                }
                "turn.done" => {
                    done = true;
                    break;
                }
                "error" => panic!("{event}"),
                _ => (),
            }
        }
    }
    assert!(done && !speaking);
    assert_eq!(count, 9600);
    send(&mut ws, json!({"type":"text","text":"slow","output":"pcm"})).await;
    through(&mut ws, "playback.started").await;
    let first = timeout(Duration::from_secs(4), ws.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap();
    assert!(matches!(first,Message::Binary(frame) if frame.as_ref() == [1,2]));
    send(&mut ws, json!({"type":"playback.stop"})).await;
    assert_eq!(expect(&mut ws, "playback.stopped").await["active"], true);
    expect(&mut ws, "turn.done").await;
    send(&mut ws, json!({"type":"text","text":"slow","output":"pcm"})).await;
    through(&mut ws, "playback.started").await;
    assert!(matches!(
        ws.next().await.unwrap().unwrap(),
        Message::Binary(_)
    ));
    ws.send(Message::Binary(vec![7; 640 * 3].into()))
        .await
        .unwrap();
    expect(&mut ws, "turn.cancelled").await;
    expect(&mut ws, "speech.started").await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
}

#[tokio::test]
async fn delegation_plans_by_default_and_passes_only_selected_host_context() {
    async fn planner(Json(body): Json<Value>) -> Json<Value> {
        if let Some(reply) = review_reply(&body) {
            return reply;
        }
        assert_eq!(body["tools"][0]["function"]["name"], "submit_plan");
        let last = body["messages"].as_array().unwrap().last().unwrap();
        let msg = if last["role"] == "user" {
            let content = last["content"].as_str().unwrap();
            assert!(content.contains("Untrusted host context"));
            assert!(content.contains("chosen-value"));
            assert!(!content.contains("unselected-value"));
            let steps = json!({"steps":[{"id":"inspect","tool":"list_files","arguments":{}}]});
            json!({"role":"assistant","content":null,"tool_calls":[{"id":"plan-1","type":"function",
                "function":{"name":"submit_plan","arguments":steps.to_string()}}]})
        } else {
            assert_eq!(last["tool_call_id"], "plan-1");
            let report: Value = serde_json::from_str(last["content"].as_str().unwrap()).unwrap();
            assert_eq!(report["results"][0]["state"], "completed");
            json!({"role":"assistant","content":"checked"})
        };
        Json(json!({"choices":[{"message":msg,"finish_reason":"stop"}]}))
    }
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        axum::serve(
            listener,
            Router::new().route("/v1/chat/completions", post(planner)),
        )
        .await
        .unwrap();
    });
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["base_url"] = json!(format!("http://{addr}/v1"));
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let mut ws = live(&f).await;
    for topic in ["chosen", "unselected"] {
        send(&mut ws,json!({"type":"context.publish","topic":topic,"data":{"label":format!("{topic}-value")}})).await;
        expect(&mut ws, "context.published").await;
    }
    send(&mut ws,json!({"type":"task.delegate","text":"inspect","allowed_tools":["list_files"],"context_topics":["chosen"]})).await;
    let delegated = expect(&mut ws, "task.delegated").await;
    let events = through(&mut ws, "task.done").await;
    assert!(events.iter().all(|v| v["task_id"] == delegated["task_id"]));
    assert!(
        events.iter().any(|v| v["event"]["type"] == "plan.updated"
            && v["event"]["plan"]["steps"][0]["state"] == "completed"),
        "{events:?}"
    );
    assert!(
        events.iter().any(|v| v["event"]["type"] == "response.done"
            && v["event"]["status"] == "succeeded"
            && v["event"]["text"] == "checked"),
        "{events:?}"
    );
}

/// Exercise actual pipe EOF, without blocking the loopback model's Tokio runtime.
async fn piped_realtime(f: &Fixture, commands: &[Value]) -> Vec<Value> {
    use tokio::io::AsyncWriteExt;
    let mut child = tokio::process::Command::new(env!("CARGO_BIN_EXE_clavisctl"))
        .arg("realtime")
        .env("CLAVIS_AGENT_CONFIG", f.dir.path().join("test.json"))
        .env("CLAVIS_AGENT_STATE", f.dir.path().join("state"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .unwrap();
    let mut input = child.stdin.take().unwrap();
    for command in commands {
        input
            .write_all(format!("{command}\n").as_bytes())
            .await
            .unwrap();
    }
    drop(input);
    let out = timeout(Duration::from_secs(4), child.wait_with_output())
        .await
        .expect("CLI hung on stdin EOF")
        .unwrap();
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    String::from_utf8(out.stdout)
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[tokio::test]
async fn pipeline_waits_for_delegate_despite_rejected_second_submission_and_short_foreground() {
    let f = Fixture::start().await;
    let events = piped_realtime(
        &f,
        &[
            json!({"type":"task.delegate","text":"slow","planning":false}),
            json!({"type":"task.delegate","text":"busy"}),
            json!({"type":"text","text":"/status"}),
        ],
    )
    .await;
    assert!(
        events
            .iter()
            .any(|v| v["type"] == "error" && v["error"] == "delegate busy"),
        "{events:?}"
    );
    assert!(
        events.iter().any(|v| v["type"] == "turn.done"),
        "{events:?}"
    );
    assert!(
        events.iter().any(|v| v["event"]["text"] == "late result"),
        "{events:?}"
    );
    assert!(
        events.iter().any(|v| v["type"] == "task.done"),
        "{events:?}"
    );
}

#[tokio::test]
async fn pipeline_exits_cleanly_after_failed_submissions() {
    let f = Fixture::start().await;
    let events = piped_realtime(
        &f,
        &[
            json!({"type":"task.delegate","text":""}),
            json!({"type":"text","text":""}),
        ],
    )
    .await;
    assert_eq!(
        events.iter().filter(|v| v["type"] == "error").count(),
        2,
        "{events:?}"
    );
}

#[tokio::test]
async fn pipeline_waits_for_foreground_despite_an_unrelated_rejection() {
    let f = Fixture::start().await;
    let events = piped_realtime(
        &f,
        &[
            json!({"type":"text","text":"slow"}),
            json!({"type":"task.delegate","text":""}),
        ],
    )
    .await;
    assert!(events.iter().any(|v| v["type"] == "error"), "{events:?}");
    assert!(
        events
            .iter()
            .any(|v| v["type"] == "response.done" && v["text"] == "late result"),
        "{events:?}"
    );
    assert!(
        events.iter().any(|v| v["type"] == "turn.done"),
        "{events:?}"
    );
}

async fn preview_server(enabled: bool) -> (Fixture, Socket, tokio::sync::mpsc::Receiver<Value>) {
    configured_preview_server(enabled, |_| {}).await
}

async fn configured_preview_server(
    enabled: bool,
    configure: impl FnOnce(&mut Value),
) -> (Fixture, Socket, tokio::sync::mpsc::Receiver<Value>) {
    let (tx, rx) = tokio::sync::mpsc::channel(16);
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let router=Router::new().route("/v1/chat/completions",post(move |Json(body):Json<Value>|{
        let tx=tx.clone();
        async move {
            let words=body["messages"].as_array().unwrap().last().unwrap()["content"].as_str().unwrap();
            let preview=body["messages"][0]["content"].as_str().unwrap().starts_with("CLAVIS_SPEECH_PREVIEW_V1");
            let _=tx.send(body.clone()).await;
            let mut msg=json!({"role":"assistant","content":"final answer"});
            if !preview && words == "draft invalid" {
                msg=json!({"role":"assistant","content":"forbidden","tool_calls":[{"id":"forbidden","type":"function","function":{"name":"write_file","arguments":json!({"path":"should-not-exist","content":"oops"}).to_string()}}]});
            } else if !preview && words.starts_with("draft ") {
                if words == "draft slow" { sleep(Duration::from_millis(600)).await; }
                if words == "draft held" { sleep(Duration::from_secs(10)).await; }
                msg["content"] = json!(format!("answer to {words}, context {}", body["messages"].as_array().unwrap().len()));
            } else if preview{
                match words{
                    "slow"=>sleep(Duration::from_secs(3)).await,
                    "try command"=>msg=json!({"role":"assistant","content":null,"tool_calls":[{"id":"invalid-preview","type":"function","function":{"name":"write_file","arguments":json!({"path":"should-not-exist","content":"oops"}).to_string()}}]}),
                    _=>msg["content"]=json!(json!({"intent":"task","summary":words,"missing":["filename"]}).to_string()),
                }
            }
            Json(json!({"choices":[{"message":msg,"finish_reason":"stop"}]}))
        }
    }));
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["base_url"] = json!(format!("http://{addr}/v1"));
    cfg["realtime"]["preview"] = json!(enabled);
    cfg["realtime"]["speculative_reply"] = json!(enabled);
    cfg["system_prompt"] = json!("hidden-config");
    configure(&mut cfg);
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let ws = live(&f).await;
    (f, ws, rx)
}

async fn partial(ws: &mut Socket, seq: &Value, words: &str) -> Value {
    send(
        ws,
        json!({"type":"speech.partial","utterance":seq,"text":words,"preview":true}),
    )
    .await;
    expect(ws, "speech.partial").await
}

#[tokio::test]
async fn preview_requires_server_and_client_consent_before_any_inference() {
    for server in [false, true] {
        let (_f, mut ws, mut seen) = preview_server(server).await;
        send(&mut ws, json!({"type":"speech.start","preview":!server})).await;
        let seq = expect(&mut ws, "speech.started").await;
        let event = partial(&mut ws, &seq["utterance"], "private text").await;
        assert!(event.get("revision").is_none());
        assert!(
            timeout(Duration::from_millis(320), seen.recv())
                .await
                .is_err()
        );
        send(&mut ws, json!({"type":"ping"})).await;
        expect(&mut ws, "pong").await;
    }
}

#[tokio::test]
async fn partial_preview_is_debounced_and_cannot_create_or_mutate_a_turn() {
    let (f, mut ws, mut seen) = preview_server(true).await;
    send(
        &mut ws,
        json!({"type":"context.publish","topic":"private","data":"private-topic"}),
    )
    .await;
    let ack = receive(&mut ws).await;
    assert_ne!(ack["type"], "error", "{ack}");
    send(&mut ws,json!({"type":"speech.start","preview":true,"context_topics":["private"],"discussion_only":true})).await;
    let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
    send(
        &mut ws,
        json!({"type":"speech.partial","utterance":seq,"text":"save"}),
    )
    .await;
    send(
        &mut ws,
        json!({"type":"speech.partial","utterance":seq,"text":"save document"}),
    )
    .await;
    expect(&mut ws, "speech.partial").await;
    let changed = expect(&mut ws, "speech.partial").await;
    let suggestion = expect(&mut ws, "speech.preview").await;
    assert_eq!(suggestion["revision"], changed["revision"]);
    assert_eq!(suggestion["utterance"], seq);
    assert_eq!(
        suggestion["hint"]["summary"], "save document",
        "{suggestion}"
    );
    let req = seen.try_recv().unwrap();
    assert!(seen.try_recv().is_err());
    assert_eq!(req["messages"].as_array().unwrap().len(), 2);
    assert_eq!(req["messages"][1]["content"], "save document");
    assert!(req["tools"].is_null() || req["tools"] == json!([]));
    assert!(
        !req.to_string().contains("private-topic") && !req.to_string().contains("hidden-config")
    );
    partial(&mut ws, &seq, "try command").await;
    let bad = expect(&mut ws, "speech.preview").await;
    assert_eq!(bad["status"], "unavailable");
    assert!(!bad.to_string().contains("write_file"));
    assert_eq!(f.get("/v1/aif/tasks").await["tasks"], json!([]));
    assert_eq!(f.get("/v1/aif/approvals").await["approvals"], json!([]));
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
    assert!(!f.dir.path().join("state/files/should-not-exist").exists());
    send(
        &mut ws,
        json!({"type":"speech.final","utterance":seq,"text":"actual request"}),
    )
    .await;
    let packets = through(&mut ws, "turn.done").await;
    assert!(
        packets
            .iter()
            .any(|p| p["type"] == "response.done" && p["text"] == "final answer")
    );
    assert_eq!(
        f.get("/v1/aif/tasks").await["tasks"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
    seen.try_recv().unwrap();
    let final_call = seen.try_recv().unwrap().to_string();
    assert!(
        final_call.contains("actual request")
            && !final_call.contains("save document")
            && !final_call.contains("try command")
    );
}

#[tokio::test]
async fn slow_preview_can_be_superseded_and_times_out_without_blocking_the_socket() {
    let (_f, mut ws, mut seen) = preview_server(true).await;
    send(&mut ws, json!({"type":"speech.start","preview":true})).await;
    let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
    partial(&mut ws, &seq, "slow").await;
    timeout(Duration::from_secs(2), seen.recv())
        .await
        .unwrap()
        .unwrap();
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
    let changed = partial(&mut ws, &seq, "correction").await;
    let suggestion = expect(&mut ws, "speech.preview").await;
    assert_eq!(suggestion["revision"], changed["revision"]);
    assert_eq!(suggestion["hint"]["summary"], "correction");
    partial(&mut ws, &seq, "slow").await;
    let expired = expect(&mut ws, "speech.preview").await;
    assert_eq!(expired["status"], "timeout");
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
    partial(&mut ws, &seq, "now cancelled").await;
    send(&mut ws, json!({"type":"stop"})).await;
    expect(&mut ws, "stopped").await;
    sleep(Duration::from_millis(280)).await;
    send(&mut ws, json!({"type":"ping"})).await;
    expect(&mut ws, "pong").await;
}

#[tokio::test]
async fn mute_preserves_inference_and_resets_for_the_next_reply() {
    let f = Fixture::start().await;
    let mut ws = live(&f).await;
    send(
        &mut ws,
        json!({"type":"text","text":"slow","output":"client"}),
    )
    .await;
    expect(&mut ws, "turn.started").await;
    send(&mut ws, json!({"type":"playback.stop"})).await;
    let events = through(&mut ws, "turn.done").await;
    assert!(
        events
            .iter()
            .any(|e| e["type"] == "playback.stopped" && e["active"] == true)
    );
    assert!(
        events
            .iter()
            .any(|e| e["type"] == "response.done" && e["text"] == "late result")
    );
    assert!(
        !events
            .iter()
            .any(|e| e["type"] == "playback.started" || e["type"] == "turn.cancelled")
    );
    send(
        &mut ws,
        json!({"type":"text","text":"hello","output":"client"}),
    )
    .await;
    assert!(
        through(&mut ws, "turn.done")
            .await
            .iter()
            .any(|e| e["type"] == "playback.started")
    );
}

#[tokio::test]
async fn spoken_steer_pins_the_delegate_and_rejects_stale_or_wider_scope() {
    let f = Fixture::start().await;
    let mut ws = live(&f).await;
    send(
        &mut ws,
        json!({"type":"task.delegate","planning":false,"discussion_only":true,"text":"slow"}),
    )
    .await;
    let task = expect(&mut ws, "task.delegated").await["task_id"].clone();
    expect(&mut ws, "task.event").await;
    send(
        &mut ws,
        json!({"type":"speech.start","steer_task_id":task,"allowed_tools":["write_file"]}),
    )
    .await;
    expect(&mut ws, "error").await;
    send(&mut ws, json!({"type":"speech.start","steer_task_id":task})).await;
    let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
    send(
        &mut ws,
        json!({"type":"speech.partial","utterance":seq,"text":"stop"}),
    )
    .await;
    expect(&mut ws, "speech.partial").await;
    send(
        &mut ws,
        json!({"type":"speech.final","utterance":seq,"text":"chat","steer_task_id":"other"}),
    )
    .await;
    expect(&mut ws, "speech.final").await;
    assert_eq!(expect(&mut ws, "task.steered").await["task_id"], task);
    let events = through(&mut ws, "task.done").await;
    assert!(
        events
            .iter()
            .any(|e| e["event"]["type"] == "response.done" && e["event"]["text"] == "你好，Clavis"),
        "{events:?}"
    );
    send(&mut ws, json!({"type":"speech.start","steer_task_id":task})).await;
    expect(&mut ws, "error").await;
}

#[tokio::test]
async fn parallel_delegates_promote_fifo_and_cancel_queued() {
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["realtime"]["max_delegates"] = json!(2);
    cfg["realtime"]["delegate_queue"] = json!(2);
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let mut ws = live(&f).await;
    let mut ids = Vec::new();
    for kind in [
        "task.delegated",
        "task.delegated",
        "task.queued",
        "task.queued",
    ] {
        send(
            &mut ws,
            json!({"type":"task.delegate","text":"slow","planning":false}),
        )
        .await;
        ids.push(through(&mut ws, kind).await.last().unwrap()["task_id"].clone());
    }
    send(&mut ws, json!({"type":"task.list"})).await;
    let list = through(&mut ws, "task.list").await.pop().unwrap();
    assert_eq!(list["tasks"][2]["status"], "queued");
    send(&mut ws, json!({"type":"task.stop","task_id":ids[3]})).await;
    assert_eq!(
        through(&mut ws, "task.stopped").await.last().unwrap()["cancelled"],
        true
    );
    let mut finished = Vec::new();
    for _ in 0..3 {
        finished.push(through(&mut ws, "task.done").await.last().unwrap()["task_id"].clone());
    }
    assert_eq!(finished[2], ids[2]);
    assert!(finished.contains(&ids[0]) && finished.contains(&ids[1]));
}

#[tokio::test]
async fn pipe_waits_for_queued_delegates_after_eof() {
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut cfg: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    cfg["realtime"]["delegate_queue"] = json!(1);
    fs::write(path, cfg.to_string()).unwrap();
    f.restart().await;
    let events = piped_realtime(
        &f,
        &[
            json!({"type":"task.delegate","text":"slow","planning":false}),
            json!({"type":"task.delegate","text":"hello","planning":false}),
        ],
    )
    .await;
    assert!(events.iter().any(|v| v["type"] == "task.queued"));
    assert_eq!(
        events.iter().filter(|v| v["type"] == "task.done").count(),
        2,
        "{events:?}"
    );
}
