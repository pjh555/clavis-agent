//! Real daemon and TCP loopback. Hold both the model's final token and the
//! synthesizer's tail until the client observes the first PCM frame.
use super::*;
use axum::body::Body;
use std::{convert::Infallible, sync::Arc};
use tokio::sync::{Notify, mpsc};

const FIRST: &str = "已经看到前面八个字，";
const SECOND: &str = "第二句。";
const END: &str = "这里结束";
const SLOW: &str = "这一段需要计时器来触发播报";

struct Lab {
    _fixture: Fixture,
    ws: Socket,
    synth: mpsc::Receiver<String>,
    finish: Arc<Notify>,
    tail: Arc<Notify>,
}

impl Lab {
    async fn open(server: bool) -> Self {
        Self::configured(server, false).await
    }
    async fn configured(server: bool, mandarin: bool) -> Self {
        let (send_audio, synth) = mpsc::channel(16);
        let finish = Arc::new(Notify::new());
        let tail = Arc::new(Notify::new());
        let release = finish.clone();
        let restore = tail.clone();
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let model = post(move |Json(b): Json<Value>| {
            let release = release.clone();
            async move {
                assert_eq!(b["stream"], true);
                let last = b["messages"].as_array().unwrap().last().unwrap();
                let prompt = last["content"].as_str().unwrap().to_owned();
                let first = match prompt.as_str() {
                    "mandarin" => "预计09:05升至25°C，湿度12.5%。".into(),
                    "lookahead" => format!("{FIRST}{SECOND}"),
                    "timer" => SLOW.into(),
                    "failure" => "坏结果。".into(),
                    "tool" => "这份草稿不能播报。".into(),
                    "change" => "新回答。".into(),
                    _ => FIRST.into(),
                };
                let body = Body::from_stream(async_stream::stream! {
                    let content=json!({"choices":[{"delta":{"content":first}}]});
                    yield Ok::<_,Infallible>(format!("data: {content}\n\n"));
                    release.notified().await;
                    let answer=if prompt=="abort"{json!({"error":{"message":"failed"}})}else if prompt=="tool"{
                        json!({"choices":[{"delta":{"tool_calls":[{"index":0,"id":"file","type":"function","function":{"name":"write_file","arguments":"{\"path\":\"guard.txt\",\"content\":\"blocked\"}"}}]},"finish_reason":"tool_calls"}]})
                    }else{
                        json!({"choices":[{"delta":{"content":END},"finish_reason":"stop"}]})
                    };
                    yield Ok::<_,Infallible>(format!("data: {answer}\n\n"));
                });
                ([("content-type", "text/event-stream")], body)
            }
        });
        let tts = post(move |Json(body): Json<Value>| {
            let send = send_audio.clone();
            let tail = restore.clone();
            async move {
                assert_eq!(body["response_format"], "pcm");
                let phrase = body["input"].as_str().unwrap();
                let _ = send.send(phrase.to_owned()).await;
                let payload = match phrase {
                    FIRST => Body::from_stream(async_stream::stream! {
                        // Deliberately split a 16-bit PCM sample.
                        yield Ok::<_,Infallible>(vec![1u8,2,3]);
                        tail.notified().await;
                        yield Ok::<_,Infallible>(vec![4u8]);
                    }),
                    SECOND => Body::from(vec![5, 6]),
                    END => Body::from(vec![7, 8]),
                    SLOW => Body::from(vec![9, 10]),
                    "坏结果。" => Body::from(vec![11]),
                    "新回答。" => Body::from(vec![12, 13]),
                    _ => Body::from(vec![14, 15]),
                };
                ([("content-type", "audio/pcm")], payload)
            }
        });
        tokio::spawn(async move {
            axum::serve(
                listener,
                Router::new()
                    .route("/v1/chat/completions", model)
                    .route("/tts", tts),
            )
            .await
            .unwrap()
        });
        let mut f = Fixture::start().await;
        let config = f.dir.path().join("test.json");
        let mut cfg: Value = serde_json::from_slice(&fs::read(&config).unwrap()).unwrap();
        cfg["models"] = json!({"providers":[{"base_url":format!("http://{addr}/v1"),"model":"test","stream":true}]});
        cfg["voice"] = json!({"enabled":true,"tts":{"endpoint":format!("http://{addr}/tts"),"model":"say","voice":"unit"}});
        cfg["realtime"]["streaming_tts"] = json!(server);
        cfg["realtime"]["mandarin"] = json!(mandarin);
        fs::write(config, cfg.to_string()).unwrap();
        f.restart().await;
        let ws = live(&f).await;
        Self {
            _fixture: f,
            ws,
            synth,
            finish,
            tail,
        }
    }
    async fn ask(&mut self, msg: &str) {
        send(
            &mut self.ws,
            json!({"type":"text","text":msg,"discussion_only":true,
            "output":"pcm","streaming_tts":true}),
        )
        .await;
    }
    async fn phrase(&mut self, expected: &str) {
        let text = timeout(Duration::from_secs(3), self.synth.recv())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(text, expected);
    }
    async fn until(&mut self, end: &str) -> (Vec<Value>, Vec<u8>) {
        let mut events = vec![];
        let mut samples = vec![];
        for _ in 0..60 {
            let packet = timeout(Duration::from_secs(4), self.ws.next())
                .await
                .unwrap()
                .unwrap()
                .unwrap();
            if let Message::Binary(bytes) = packet {
                assert_eq!(bytes.len() % 2, 0);
                assert!(bytes.len() <= 4096);
                samples.extend_from_slice(&bytes);
                if end == "pcm" {
                    return (events, samples);
                }
            } else {
                let value: Value = serde_json::from_str(packet.to_text().unwrap()).unwrap();
                assert_ne!(value["type"], "error", "{value}");
                let done = value["type"] == end;
                events.push(value);
                if done {
                    return (events, samples);
                }
            }
        }
        panic!("missing {end}")
    }
}

#[tokio::test]
async fn first_pcm_and_one_lookahead_precede_model_finish_in_order() {
    let mut t = Lab::open(true).await;
    t.ask("lookahead").await;
    let (events, first) = t.until("pcm").await;
    assert!(events.iter().any(|v| v["type"] == "playback.started"));
    assert!(events.iter().all(|v| v["type"] != "response.done"));
    assert_eq!(first, [1, 2]);
    t.phrase(FIRST).await;
    t.phrase(SECOND).await;
    // A pending response must not prevent finishing inference or reorder audio.
    t.finish.notify_one();
    let (events, bytes) = t.until("response.done").await;
    assert_eq!(
        events.last().unwrap()["text"],
        format!("{FIRST}{SECOND}{END}")
    );
    assert!(bytes.is_empty());
    assert!(
        t.synth.try_recv().is_err(),
        "more than one phrase prefetched"
    );
    t.tail.notify_one();
    let (events, bytes) = t.until("turn.done").await;
    t.phrase(END).await;
    assert_eq!(bytes, [3, 4, 5, 6, 7, 8]);
    assert_eq!(
        events
            .iter()
            .filter(|v| v["type"] == "playback.finished" && v["ok"] == true)
            .count(),
        3
    );
    assert!(t.synth.try_recv().is_err());
}

#[tokio::test]
async fn stalled_delta_flushes_once_and_stop_discards_current_and_prefetched_audio() {
    let mut t = Lab::open(true).await;
    t.ask("timer").await;
    let (_, bytes) = t.until("pcm").await;
    assert_eq!(bytes, [9, 10]);
    t.phrase(SLOW).await;
    t.finish.notify_one();
    let (_, bytes) = t.until("turn.done").await;
    t.phrase(END).await;
    assert_eq!(bytes, [7, 8]);
    t.ask("lookahead").await;
    assert_eq!(t.until("pcm").await.1, [1, 2]);
    t.phrase(FIRST).await;
    t.phrase(SECOND).await;
    send(&mut t.ws, json!({"type":"stop"})).await;
    let (events, bytes) = t.until("stopped").await;
    assert!(events.iter().any(|e| e["type"] == "turn.cancelled"));
    assert!(bytes.is_empty());
    t.tail.notify_one();
    t.finish.notify_one();
    send(&mut t.ws, json!({"type":"ping"})).await;
    expect(&mut t.ws, "pong").await;
    assert!(t.synth.try_recv().is_err());
}

#[tokio::test]
async fn both_opt_ins_and_empty_tool_scope_are_required_for_early_audio() {
    for (server, client, discussion) in [
        (false, true, true),
        (true, false, true),
        (true, true, false),
    ] {
        let mut t = Lab::open(server).await;
        send(&mut t.ws,json!({"type":"text","text":"fallback","output":"pcm","streaming_tts":client,"discussion_only":discussion})).await;
        through(&mut t.ws, "response.delta").await;
        assert!(
            timeout(Duration::from_millis(270), t.synth.recv())
                .await
                .is_err()
        );
        t.finish.notify_one();
        let (events, bytes) = t.until("turn.done").await;
        assert_eq!(
            events
                .iter()
                .find(|v| v["type"] == "response.done")
                .unwrap()["status"],
            "succeeded"
        );
        t.phrase(&format!("{FIRST}{END}")).await;
        assert_eq!(bytes, [14, 15]);
        assert!(t.synth.try_recv().is_err());
    }
}

#[tokio::test]
async fn failed_pcm_body_stops_playback_without_duplicating_text_or_hanging() {
    let mut t = Lab::open(true).await;
    t.ask("failure").await;
    t.phrase("坏结果。").await;
    let (events, bytes) = t.until("playback.finished").await;
    assert!(bytes.is_empty());
    assert_eq!(events.last().unwrap()["ok"], false);
    t.finish.notify_one();
    let (events, bytes) = t.until("turn.done").await;
    assert!(bytes.is_empty());
    assert_eq!(
        events
            .iter()
            .find(|v| v["type"] == "response.done")
            .unwrap()["text"],
        format!("坏结果。{END}")
    );
    assert!(t.synth.try_recv().is_err());
}

#[tokio::test]
async fn partial_transcript_and_tool_preamble_are_never_synthesized() {
    let mut t = Lab::open(true).await;
    send(&mut t.ws,json!({"type":"speech.start","output":"pcm","streaming_tts":true,"allowed_tools":["write_file"]})).await;
    let seq = expect(&mut t.ws, "speech.started").await["utterance"].clone();
    send(
        &mut t.ws,
        json!({"type":"speech.partial","utterance":seq,"text":"tool"}),
    )
    .await;
    expect(&mut t.ws, "speech.partial").await;
    assert!(t.synth.try_recv().is_err());
    send(
        &mut t.ws,
        json!({"type":"speech.final","utterance":seq,"text":"tool"}),
    )
    .await;
    through(&mut t.ws, "response.delta").await;
    t.finish.notify_one();
    let (events, bytes) = t.until("turn.done").await;
    assert!(bytes.is_empty());
    assert_eq!(
        events
            .iter()
            .find(|v| v["type"] == "response.done")
            .unwrap()["status"],
        "waiting_approval"
    );
    assert!(t.synth.try_recv().is_err());
    assert!(!t._fixture.dir.path().join("state/files/guard.txt").exists());
}

#[tokio::test]
async fn inference_error_after_partial_speech_signals_client_to_flush() {
    let mut t = Lab::open(true).await;
    t.ask("abort").await;
    assert_eq!(t.until("pcm").await.1, [1, 2]);
    t.finish.notify_one();
    let (events, bytes) = t.until("turn.done").await;
    assert!(bytes.is_empty());
    let interrupted = events
        .iter()
        .position(|e| e["type"] == "response.interrupted")
        .unwrap();
    let failed = events
        .iter()
        .position(|e| e["type"] == "response.done" && e["status"] == "failed")
        .unwrap();
    assert!(interrupted < failed);
}

#[tokio::test]
async fn steer_stops_prefetch_and_keeps_only_the_replacement() {
    let mut t = Lab::open(true).await;
    t.ask("lookahead").await;
    let (events, bytes) = t.until("pcm").await;
    assert_eq!(bytes, [1, 2]);
    let id = &events.iter().find(|v| v["type"] == "turn.started").unwrap()["task_id"];
    t.phrase(FIRST).await;
    t.phrase(SECOND).await;
    send(
        &mut t.ws,
        json!({"type":"steer","task_id":id,"text":"change"}),
    )
    .await;
    let (events, bytes) = t.until("pcm").await;
    assert_eq!(bytes, [12, 13]);
    assert!(events.iter().any(|v| v["type"] == "response.interrupted"));
    t.phrase("新回答。").await;
    t.tail.notify_one();
    t.finish.notify_one();
    let (_, bytes) = t.until("turn.done").await;
    assert_eq!(bytes, [7, 8]);
    t.phrase(END).await;
    assert!(t.synth.try_recv().is_err());
}

#[tokio::test]
async fn streaming_requires_explicit_pcm_and_boolean_option() {
    let mut t = Lab::open(true).await;
    for invalid in [
        json!({"type":"speech.start","output":"pcm","streaming_tts":"yes"}),
        json!({"type":"audio.start","source":"pcm","streaming_tts":true}),
        json!({"type":"text","text":"invalid","output":"client","streaming_tts":true}),
    ] {
        send(&mut t.ws, invalid).await;
        let err = expect(&mut t.ws, "error").await;
        assert!(err["error"].as_str().unwrap().contains("streaming_tts"));
    }
    assert!(t.synth.try_recv().is_err());
}

#[tokio::test]
async fn mandarin_pronunciation_only_changes_provider_input() {
    let mut t = Lab::configured(true, true).await;
    t.ask("mandarin").await;
    t.phrase("预计九点零五分升至二十五摄氏度，").await;
    t.phrase("湿度百分之十二点五。").await;
    t.finish.notify_one();
    let (events, bytes) = t.until("turn.done").await;
    t.phrase(END).await;
    assert_eq!(bytes, [14, 15, 14, 15, 7, 8]);
    assert!(events.iter().any(|e| e["type"] == "response.done"
        && e["text"] == format!("预计09:05升至25°C，湿度12.5%。{END}")));
}
