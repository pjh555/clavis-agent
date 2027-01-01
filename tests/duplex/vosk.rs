//! Use a real binary protocol peer and a real authenticated daemon. The
//! peer is driven by the test, so no live microphone or model is required.
use super::*;
use tokio::{net::TcpStream, sync::mpsc};
use tokio_tungstenite::{WebSocketStream, accept_async};

type Peer = WebSocketStream<TcpStream>;
async fn frame(ws: &mut Peer) -> Message {
    timeout(Duration::from_secs(3), ws.next())
        .await
        .unwrap()
        .unwrap()
        .unwrap()
}
async fn answer(ws: &mut Peer, value: Value) {
    ws.send(Message::Text(value.to_string().into()))
        .await
        .unwrap();
}
async fn connect(listener: &TcpListener) -> Peer {
    let (tcp, _) = timeout(Duration::from_secs(3), listener.accept())
        .await
        .unwrap()
        .unwrap();
    let mut peer = accept_async(tcp).await.unwrap();
    let cfg: Value = serde_json::from_str(frame(&mut peer).await.to_text().unwrap()).unwrap();
    assert_eq!(
        cfg,
        json!({"config":{"sample_rate":16000,"words":false,"max_alternatives":0}})
    );
    peer
}
struct Lab {
    fixture: Fixture,
    socket: Socket,
    server: TcpListener,
    model: mpsc::Receiver<Value>,
}
impl Lab {
    async fn new(enabled: bool) -> Self {
        Self::configured(enabled, false).await
    }
    async fn configured(enabled: bool, mandarin: bool) -> Self {
        let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = server.local_addr().unwrap();
        let (fixture,socket,model)=configured_preview_server(true,|c|{
            c["realtime"]["streaming_asr"]=json!(enabled);
            c["realtime"]["mandarin"]=json!(mandarin);
            c["voice"]=json!({"enabled":true,"vad_silence_ms":100,"vosk":{"endpoint":format!("ws://{addr}/asr")}});
        }).await;
        Self {
            fixture,
            socket,
            server,
            model,
        }
    }
    async fn start(&mut self) {
        send(&mut self.socket,json!({"type":"audio.start","source":"pcm","transcriber":"vosk","discussion_only":true})).await;
        let ready = expect(&mut self.socket, "audio.started").await;
        assert_eq!(ready["streaming_asr"], true);
    }
    async fn audio(&mut self, data: &[u8]) {
        self.socket
            .send(Message::Binary(data.to_vec().into()))
            .await
            .unwrap();
    }
    async fn open(&mut self) -> Peer {
        self.audio(&[9; 5120]).await;
        expect(&mut self.socket, "speech.started").await;
        let mut peer = connect(&self.server).await;
        assert_eq!(frame(&mut peer).await.into_data().len(), 5120);
        peer
    }
    async fn empty(&mut self) {
        send(&mut self.socket, json!({"type":"ping"})).await;
        expect(&mut self.socket, "pong").await;
        assert!(self.model.try_recv().is_err());
        assert_eq!(self.fixture.get("/v1/aif/tasks").await["tasks"], json!([]));
    }
}

#[tokio::test]
async fn sends_each_sample_once_handles_word_revisions_and_requires_eof() {
    let mut lab = Lab::new(true).await;
    lab.start().await;
    let mut samples = Vec::new();
    for n in [
        8, 9, 10, 11, 8, 9, 10, 11, 0, 0, 8, 9, 10, 11, 8, 9, 10, 11, 0, 0, 0, 0, 0,
    ] {
        samples.extend([n; 640]);
    }
    // Deliberately split 16-bit samples and VAD boundaries across messages.
    for chunk in samples[..5120].chunks(521) {
        lab.audio(chunk).await;
    }
    expect(&mut lab.socket, "speech.started").await;
    let mut peer = connect(&lab.server).await;
    let mut sent = frame(&mut peer).await.into_data().to_vec();
    assert_eq!(sent, &samples[..5120]);
    answer(&mut peer, json!({"partial":"uncertain"})).await;
    let part = expect(&mut lab.socket, "speech.partial").await;
    assert_eq!(part["samples"], 2560);
    assert_eq!(part["source"], "vosk");
    lab.audio(&samples[5120..10240]).await;
    sent.extend(frame(&mut peer).await.into_data());
    answer(&mut peer, json!({"text":"look"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.partial").await["text"],
        "look"
    );
    lab.empty().await;
    lab.audio(&samples[10240..]).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.ended").await["samples"],
        samples.len() / 2
    );
    sent.extend(frame(&mut peer).await.into_data());
    assert_eq!(samples, sent);
    assert_eq!(frame(&mut peer).await.to_text().unwrap(), r#"{"eof" : 1}"#);
    answer(&mut peer, json!({"partial":"incorrect suffix"})).await;
    lab.empty().await;
    answer(&mut peer, json!({"text":"around"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.final").await["text"],
        "look around"
    );
    through(&mut lab.socket, "turn.done").await;
    let request = lab.model.try_recv().unwrap();
    assert_eq!(
        request["messages"].as_array().unwrap().last().unwrap()["content"],
        "look around"
    );
    assert!(lab.model.try_recv().is_err());
}

#[tokio::test]
async fn streaming_stop_and_barge_in_discard_incomplete_turns() {
    let mut lab = Lab::new(true).await;
    lab.start().await;
    let mut old = lab.open().await;
    send(
        &mut lab.socket,
        json!({"type":"speech.final","utterance":1,"text":"forged"}),
    )
    .await;
    expect(&mut lab.socket, "error").await;
    send(&mut lab.socket, json!({"type":"stop"})).await;
    expect(&mut lab.socket, "stopped").await;
    assert!(
        timeout(Duration::from_secs(1), old.next())
            .await
            .unwrap()
            .is_none_or(|r| r.is_err() || r.unwrap().is_close())
    );
    let mut current = lab.open().await;
    answer(&mut current, json!({"partial":"old command"})).await;
    expect(&mut lab.socket, "speech.partial").await;
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    assert!(frame(&mut current).await.is_binary());
    assert!(frame(&mut current).await.is_text());
    answer(&mut current, json!({"partial":"old command"})).await;
    let mut latest = lab.open().await;
    let _ = current
        .send(Message::Text(r#"{"text":"old command"}"#.into()))
        .await;
    lab.empty().await;
    answer(&mut latest, json!({"partial":"fresh"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.partial").await["utterance"],
        3
    );
    send(&mut lab.socket, json!({"type":"audio.stop"})).await;
    expect(&mut lab.socket, "audio.stopped").await;
    lab.empty().await;
}

#[tokio::test]
async fn malformed_final_is_discarded_and_next_utterance_works() {
    let mut lab = Lab::new(true).await;
    lab.start().await;
    for bad in [true, false] {
        lab.audio(&[vec![9; 3 * 640], vec![0; 5 * 640]].concat())
            .await;
        expect(&mut lab.socket, "speech.started").await;
        expect(&mut lab.socket, "speech.ended").await;
        let mut peer = connect(&lab.server).await;
        assert_eq!(frame(&mut peer).await.into_data().len(), 5120);
        answer(&mut peer, json!({"partial":"please write"})).await;
        assert_eq!(frame(&mut peer).await.to_text().unwrap(), r#"{"eof" : 1}"#);
        if bad {
            answer(&mut peer, json!({"partial":"not a final"})).await;
            expect(&mut lab.socket, "error").await;
            lab.empty().await;
        } else {
            answer(&mut peer, json!({"text":"hello again"})).await;
            assert_eq!(
                expect(&mut lab.socket, "speech.final").await["text"],
                "hello again"
            );
            through(&mut lab.socket, "turn.done").await;
        }
    }
}

#[tokio::test]
async fn stream_requires_explicit_server_consent_and_never_uses_a_client_url() {
    let mut lab = Lab::new(false).await;
    send(
        &mut lab.socket,
        json!({"type":"audio.start","source":"pcm","transcriber":"vosk",
        "endpoint":format!("ws://{}",lab.server.local_addr().unwrap())}),
    )
    .await;
    let error = expect(&mut lab.socket, "error").await;
    assert!(error["error"].as_str().unwrap().contains("disabled"));
    lab.empty().await;
    let mut lab = Lab::new(true).await;
    for malformed in [
        json!({"type":"speech.start","transcriber":"vosk"}),
        json!({"type":"audio.start","transcriber":"vosk"}),
        json!({"type":"audio.start","source":"pcm","transcriber":{}}),
    ] {
        send(&mut lab.socket, malformed).await;
        expect(&mut lab.socket, "error").await;
    }
    send(
        &mut lab.socket,
        json!({"type":"audio.start","source":"pcm","transcriber":"vosk","progressive_asr":true}),
    )
    .await;
    expect(&mut lab.socket, "error").await;
    send(&mut lab.socket,json!({"type":"audio.start","source":"pcm","transcriber":"vosk","endpoint":"ws://127.0.0.1:1"})).await;
    expect(&mut lab.socket, "audio.started").await;
    let _peer = lab.open().await;
    lab.empty().await;
}

#[tokio::test]
async fn mandarin_segment_boundaries_and_revisions_reach_the_model_once() {
    let mut lab = Lab::configured(true, true).await;
    lab.start().await;
    let mut peer = lab.open().await;
    answer(&mut peer, json!({"partial":"查 一 下"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.partial").await["text"],
        "查一下"
    );
    lab.audio(&[9; 5120]).await;
    assert!(frame(&mut peer).await.is_binary());
    answer(&mut peer, json!({"text":"查 一 下 今 天"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.partial").await["text"],
        "查一下今天"
    );
    lab.audio(&[9; 5120]).await;
    assert!(frame(&mut peer).await.is_binary());
    answer(&mut peer, json!({"partial":"温 度"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.partial").await["text"],
        "查一下今天温度"
    );
    lab.empty().await;
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    assert!(frame(&mut peer).await.is_binary());
    assert!(frame(&mut peer).await.is_text());
    answer(&mut peer, json!({"partial":"错 误"})).await;
    answer(&mut peer, json!({"text":"天 气"})).await;
    assert_eq!(
        expect(&mut lab.socket, "speech.final").await["text"],
        "查一下今天天气"
    );
    through(&mut lab.socket, "turn.done").await;
    let call = lab.model.try_recv().unwrap();
    assert_eq!(
        call["messages"].as_array().unwrap().last().unwrap()["content"],
        "查一下今天天气"
    );
    assert!(lab.model.try_recv().is_err());
}

async fn gated_stream(
    server_opt_in: bool,
    client_opt_in: bool,
    prior_discussion: bool,
) -> (Lab, Peer) {
    let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = server.local_addr().unwrap();
    let (fixture, socket, model) = configured_preview_server(true, |c| {
        c["realtime"]["streaming_asr"] = json!(true);
        c["realtime"]["mandarin"] = json!(true);
        c["realtime"]["require_wake_word"] = json!(true);
        c["realtime"]["early_wake"] = json!(server_opt_in);
        c["voice"] = json!({"enabled":true,"vad_silence_ms":100,"wake_word_enabled":true,
            "wake_word":"小羽","vosk":{"endpoint":format!("ws://{addr}/asr")}});
    })
    .await;
    let mut lab = Lab {
        fixture,
        socket,
        server,
        model,
    };
    send(
        &mut lab.socket,
        json!({"type":"text","text":"draft held","discussion_only":prior_discussion}),
    )
    .await;
    expect(&mut lab.socket, "turn.started").await;
    let previous = timeout(Duration::from_secs(3), lab.model.recv())
        .await
        .unwrap()
        .unwrap();
    assert_eq!(previous["messages"][1]["content"], "draft held");
    send(&mut lab.socket,json!({"type":"audio.start","source":"pcm","transcriber":"vosk","discussion_only":true,"early_wake":client_opt_in,"speculative_reply":true})).await;
    let started = expect(&mut lab.socket, "audio.started").await;
    assert_eq!(
        started["early_wake"] == true,
        server_opt_in && client_opt_in
    );
    lab.audio(&[9; 5120]).await;
    expect(&mut lab.socket, "speech.detected").await;
    let mut peer = connect(&lab.server).await;
    assert!(frame(&mut peer).await.is_binary());
    answer(&mut peer, json!({"partial":"小 羽，停 止"})).await;
    send(&mut lab.socket, json!({"type":"ping"})).await;
    expect(&mut lab.socket, "pong").await;
    lab.audio(&[9; 5120]).await;
    assert!(frame(&mut peer).await.is_binary());
    answer(&mut peer, json!({"partial":"小 羽，停 止"})).await;
    (lab, peer)
}

#[tokio::test]
async fn stable_wake_can_cancel_discussion_but_a_retracted_stop_never_commits() {
    let (mut lab, mut peer) = gated_stream(true, true, true).await;
    let cancelled = expect(&mut lab.socket, "turn.cancelled").await;
    assert_eq!(cancelled["reason"], "early_wake");
    assert_eq!(cancelled["samples"], 5120);
    assert!(cancelled.get("text").is_none());
    assert!(lab.model.try_recv().is_err());
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    assert!(frame(&mut peer).await.is_binary());
    assert!(frame(&mut peer).await.is_text());
    answer(&mut peer, json!({"partial":"小羽，停止播放"})).await;
    answer(&mut peer, json!({"text":"同事，停止播放"})).await;
    expect(&mut lab.socket, "speech.ignored").await;
    // The next utterance must still be independently confirmed.
    lab.audio(&[9; 5120]).await;
    expect(&mut lab.socket, "speech.detected").await;
    let mut next = connect(&lab.server).await;
    assert!(frame(&mut next).await.is_binary());
    answer(&mut next, json!({"partial":"小羽，请继续"})).await;
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    assert!(frame(&mut next).await.is_binary());
    assert!(frame(&mut next).await.is_text());
    answer(&mut next, json!({"partial":"小羽，请继续"})).await;
    answer(&mut next, json!({"text":"小羽，请 继续"})).await;
    expect(&mut lab.socket, "speech.started").await;
    assert_eq!(
        expect(&mut lab.socket, "speech.final").await["text"],
        "请继续"
    );
    through(&mut lab.socket, "turn.done").await;
    let request = lab.model.try_recv().unwrap();
    assert_eq!(
        request["messages"].as_array().unwrap().last().unwrap()["content"],
        "请继续"
    );
    assert!(!request.to_string().contains("停止"));
    assert!(lab.model.try_recv().is_err());
    assert_eq!(
        lab.fixture.get("/v1/aif/operations").await["operations"],
        json!([])
    );
}

#[tokio::test]
async fn provisional_wake_requires_both_opt_ins_and_never_cancels_a_tool_capable_turn() {
    for (server, client, prior) in [
        (true, false, true),
        (false, true, true),
        (true, true, false),
    ] {
        let (mut lab, mut peer) = gated_stream(server, client, prior).await;
        // Hold the VAD open past the normal speculative debounce.
        assert!(
            timeout(Duration::from_millis(275), lab.socket.next())
                .await
                .is_err()
        );
        lab.audio(&[0; 3200]).await;
        expect(&mut lab.socket, "speech.ended").await;
        assert!(frame(&mut peer).await.is_binary());
        assert!(frame(&mut peer).await.is_text());
        answer(&mut peer, json!({"partial":"小羽 停止"})).await;
        answer(&mut peer, json!({"text":"普通谈话"})).await;
        expect(&mut lab.socket, "speech.ignored").await;
        assert!(lab.model.try_recv().is_err());
        send(&mut lab.socket, json!({"type":"stop"})).await;
        assert!(
            expect(&mut lab.socket, "turn.cancelled")
                .await
                .get("reason")
                .is_none()
        );
        expect(&mut lab.socket, "stopped").await;
    }
}

async fn hybrid(dir: &std::path::Path) -> Lab {
    configured_hybrid(dir, false).await
}
async fn configured_hybrid(dir: &std::path::Path, confirm_dates: bool) -> Lab {
    let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = server.local_addr().unwrap();
    let (fixture, socket, model) = configured_preview_server(true, |cfg| {
        cfg["realtime"]["streaming_asr"] = json!(true);
        cfg["realtime"]["mandarin"] = json!(true);
        cfg["realtime"]["confirm_dates"] = json!(confirm_dates);
        cfg["voice"] = json!({"enabled":true,"vad_silence_ms":100,
            "transcriber":"hybrid","vosk":{"endpoint":format!("ws://{addr}/asr")},
            "paraformer":{"program":dir.join("sherpa-onnx-offline"),"model_dir":dir}});
    })
    .await;
    let mut lab = Lab {
        fixture,
        socket,
        server,
        model,
    };
    send(
        &mut lab.socket,
        json!({"type":"audio.start","source":"pcm","transcriber":"hybrid",
        "discussion_only":true,"speculative_reply":true}),
    )
    .await;
    let ack = expect(&mut lab.socket, "audio.started").await;
    assert_eq!(ack["partial_source"], "vosk");
    assert_eq!(ack["final_source"], "paraformer");
    lab
}

#[tokio::test]
async fn hybrid_never_commits_streaming_segments_and_uses_one_local_final() {
    let model = super::paraformer::model();
    let mut lab = hybrid(model.path()).await;
    for (remote, reuse) in [("明 天 天 气", false), ("今 天 天 气", true)] {
        let mut peer = lab.open().await;
        // Even a segment that Vosk considers final is only an advisory token.
        answer(&mut peer, json!({"text":remote})).await;
        let part = expect(&mut lab.socket, "speech.partial").await;
        assert_eq!(part["source"], "vosk");
        assert_eq!(part["text"], remote.replace(' ', ""));
        assert_eq!(
            expect(&mut lab.socket, "speech.draft").await["status"],
            "ready"
        );
        let draft = lab.model.try_recv().unwrap();
        assert_eq!(
            draft["messages"].as_array().unwrap().last().unwrap()["content"],
            part["text"]
        );
        lab.audio(&[9; 4 * 5120]).await;
        // Leave the peer stalled without answering any further PCM or EOF.
        lab.audio(&[0; 3200]).await;
        assert_eq!(
            expect(&mut lab.socket, "speech.ended").await["samples"],
            14400
        );
        let verdict = expect(&mut lab.socket, "speech.final").await;
        assert_eq!(verdict["source"], "paraformer");
        assert_eq!(verdict["text"], "今天天气");
        let rest = through(&mut lab.socket, "turn.done").await;
        assert_eq!(
            rest.iter().filter(|v| v["type"] == "turn.started").count(),
            1
        );
        assert!(!rest.iter().any(|v| v["type"] == "speech.final"));
        if !reuse {
            let committed = lab.model.try_recv().unwrap();
            assert_eq!(
                committed["messages"].as_array().unwrap().last().unwrap()["content"],
                "今天天气"
            );
        }
        assert!(lab.model.try_recv().is_err());
    }
    assert_eq!(
        fs::read_to_string(model.path().join("sizes")).unwrap(),
        "28844\n28844\n"
    );
}

#[tokio::test]
async fn hybrid_recovers_from_stream_loss_but_local_failure_cannot_fall_back_to_vosk() {
    let model = super::paraformer::model();
    let mut lab = hybrid(model.path()).await;
    let mut peer = lab.open().await;
    answer(&mut peer, json!({"error":"private provider diagnostics"})).await;
    let unavailable = expect(&mut lab.socket, "speech.partial_unavailable").await;
    assert_eq!(unavailable["final_source"], "paraformer");
    assert!(!unavailable.to_string().contains("private"));
    lab.audio(&[9; 4 * 5120]).await;
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    assert_eq!(
        expect(&mut lab.socket, "speech.final").await["text"],
        "今天天气"
    );
    through(&mut lab.socket, "turn.done").await;
    lab.model.try_recv().unwrap();
    let mut peer = lab.open().await;
    answer(&mut peer, json!({"partial":"停止"})).await;
    expect(&mut lab.socket, "speech.partial").await;
    // The 8-frame input is rejected by the local test recognizer.
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    expect(&mut lab.socket, "error").await;
    send(&mut lab.socket, json!({"type":"ping"})).await;
    expect(&mut lab.socket, "pong").await;
    assert!(lab.model.try_recv().is_err());
    assert_eq!(
        lab.fixture.get("/v1/aif/tasks").await["tasks"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
}

#[tokio::test]
async fn date_guard_compares_streaming_vosk_with_local_final_and_resets_on_audio_stop() {
    let model = super::paraformer::model();
    let mut lab = configured_hybrid(model.path(), true).await;
    let mut peer = lab.open().await;
    answer(&mut peer, json!({"partial":"明 天 天 气"})).await;
    let p = expect(&mut lab.socket, "speech.partial").await;
    assert_eq!(p["text"], "明天天气");
    assert!(p.get("revision").is_none());
    lab.audio(&[9; 4 * 5120]).await;
    lab.audio(&[0; 3200]).await;
    expect(&mut lab.socket, "speech.ended").await;
    let ask = expect(&mut lab.socket, "speech.date_required").await;
    assert_eq!(ask["choices"], json!(["今天", "明天"]));
    assert_eq!(ask["reason"], "partial_mismatch");
    assert_eq!(ask["text"], "今天天气");
    lab.empty().await;
    send(&mut lab.socket, json!({"type":"audio.stop"})).await;
    expect(&mut lab.socket, "audio.stopped").await;
    send(
        &mut lab.socket,
        json!({"type":"speech.start","discussion_only":true}),
    )
    .await;
    let id = expect(&mut lab.socket, "speech.started").await;
    send(
        &mut lab.socket,
        json!({"type":"speech.final","utterance":id["utterance"],"text":"改成明天"}),
    )
    .await;
    expect(&mut lab.socket, "speech.ignored").await;
    lab.empty().await;
}
