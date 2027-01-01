//! Exercise the actual two-process pipe, binary Vosk framing, streamed
//! model response, PCM provider and half-sample input boundary at once.
use super::*;
use std::{convert::Infallible, sync::Arc};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::{Notify, mpsc};

pub(super) fn pipe(f: &Fixture) -> tokio::process::Child {
    tokio::process::Command::new(env!("CARGO_BIN_EXE_clavisctl"))
        .arg("voice-stream")
        .env("CLAVIS_AGENT_CONFIG", f.dir.path().join("test.json"))
        .env("CLAVIS_AGENT_STATE", f.dir.path().join("state"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
        .unwrap()
}

pub(super) struct VoiceRig {
    pub(super) daemon: Fixture,
    pub(super) peer: tokio::task::JoinHandle<Vec<u8>>,
    pub(super) release: Arc<Notify>,
    pub(super) calls: mpsc::Receiver<String>,
}

// One sample is sufficient for a byte-exact pipe test. A device needs
// enough samples to fill its playback buffer and reach the monitor.
pub(super) async fn voice_rig(samples: usize) -> VoiceRig {
    configured_rig(samples, false).await
}
async fn configured_rig(samples: usize, wake: bool) -> VoiceRig {
    rig(samples, wake, None).await
}
async fn rig(samples: usize, wake: bool, conflict: Option<&'static str>) -> VoiceRig {
    let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let asr = server.local_addr().unwrap();
    let peer = tokio::spawn(async move {
        let (stream, _) = server.accept().await.unwrap();
        let mut service = tokio_tungstenite::accept_async(stream).await.unwrap();
        assert!(service.next().await.unwrap().unwrap().is_text());
        let mut input = Vec::new();
        loop {
            let message = service.next().await.unwrap().unwrap();
            if message.is_text() {
                assert_eq!(message.to_text().unwrap(), r#"{"eof" : 1}"#);
                let words = if wake {
                    // Let the end-of-input ping arrive while ASR is still pending.
                    sleep(Duration::from_millis(150)).await;
                    conflict.unwrap_or("小 羽， 你 好 语 音 助 手")
                } else {
                    "你好语音助手"
                };
                service
                    .send(Message::Text(json!({"text":words}).to_string().into()))
                    .await
                    .unwrap();
                return input;
            }
            input.extend(message.into_data());
            service
                .send(Message::Text(r#"{"partial":"你好"}"#.into()))
                .await
                .unwrap();
        }
    });
    let http = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = http.local_addr().unwrap();
    let release = Arc::new(Notify::new());
    let done = release.clone();
    let (tx, calls) = mpsc::channel(4);
    let model = post(move |Json(body): Json<Value>| {
        let done = done.clone();
        async move {
            assert!(body["tools"].as_array().is_none_or(Vec::is_empty));
            assert_eq!(
                body["messages"].as_array().unwrap().last().unwrap()["content"],
                "你好语音助手"
            );
            let stream = async_stream::stream! {
                let first=json!({"choices":[{"delta":{"content":"已经收到。"}}]});
                yield Ok::<_,Infallible>(format!("data: {first}\n\n"));
                done.notified().await;
                let last=json!({"choices":[{"delta":{"content":"再见。"},"finish_reason":"stop"}]});
                yield Ok::<_,Infallible>(format!("data: {last}\n\n"));
            };
            (
                [("content-type", "text/event-stream")],
                axum::body::Body::from_stream(stream),
            )
        }
    });
    let tts = post(move |Json(body): Json<Value>| {
        let tx = tx.clone();
        async move {
            let phrase = body["input"].as_str().unwrap();
            let _ = tx.send(phrase.to_owned()).await;
            (
                [("content-type", "audio/pcm")],
                if phrase == "已经收到。" {
                    [1u8, 2].repeat(samples)
                } else {
                    [3u8, 4].repeat(samples)
                },
            )
        }
    });
    tokio::spawn(async move {
        axum::serve(
            http,
            Router::new()
                .route("/v1/chat/completions", model)
                .route("/tts", tts),
        )
        .await
        .unwrap()
    });
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut c: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    c["models"] = json!({"providers":[{"base_url":format!("http://{addr}/v1"),"model":"unit","stream":true}]});
    c["voice"] = json!({"enabled":true,"vad_silence_ms":100,"vosk":{"endpoint":format!("ws://{asr}")},
        "tts":{"endpoint":format!("http://{addr}/tts"),"model":"voice","voice":"unit"}});
    c["realtime"]["streaming_asr"] = json!(true);
    if wake {
        c["realtime"]["mandarin"] = json!(true);
        c["realtime"]["require_wake_word"] = json!(true);
        c["realtime"]["confirm_dates"] = json!(conflict.is_some());
        c["realtime"]["confirm_times"] = json!(conflict.is_some());
        c["voice"]["wake_word_enabled"] = json!(true);
        c["voice"]["wake_word"] = json!("小羽");
    }
    c["realtime"]["streaming_tts"] = json!(true);
    fs::write(path, c.to_string()).unwrap();
    f.restart().await;
    VoiceRig {
        daemon: f,
        peer,
        release,
        calls,
    }
}

#[tokio::test]
async fn pcm_to_partial_speech_to_audio_before_model_finishes() {
    pipe_roundtrip(false).await
}

#[tokio::test]
async fn mandarin_pipe_eof_waits_for_the_gated_final_before_draining() {
    pipe_roundtrip(true).await
}

async fn pipe_roundtrip(wake: bool) {
    let VoiceRig {
        daemon: f,
        peer,
        release,
        mut calls,
    } = configured_rig(1, wake).await;
    let mut child = pipe(&f);
    let mut input = child.stdin.take().unwrap();
    let mut output = child.stdout.take().unwrap();
    input.write_all(&[9; 5119]).await.unwrap();
    input.write_all(&[9; 641]).await.unwrap();
    // EOF must flush the final buffered samples and then wait for playback.
    drop(input);
    let mut first = [0; 2];
    timeout(Duration::from_secs(5), output.read_exact(&mut first))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(first, [1, 2]);
    assert_eq!(calls.try_recv().unwrap(), "已经收到。");
    assert!(child.try_wait().unwrap().is_none());
    release.notify_one();
    let mut rest = Vec::new();
    timeout(Duration::from_secs(4), output.read_to_end(&mut rest))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(rest, [3, 4]);
    let result = timeout(Duration::from_secs(4), child.wait_with_output())
        .await
        .unwrap()
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let log = String::from_utf8(result.stderr).unwrap();
    assert!(log.contains("speech.final") && log.contains("turn.done"));
    assert_eq!(log.contains("speech.detected"), wake);
    if wake {
        assert!(!log.contains("speech.partial"));
        assert!(log.find("pong").unwrap() < log.find("speech.final").unwrap());
    }
    assert_eq!(
        peer.await.unwrap(),
        [vec![9; 9 * 640], vec![0; 5 * 640]].concat()
    );
    assert_eq!(calls.try_recv().unwrap(), "再见。");
    assert!(calls.try_recv().is_err());
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));

    let mut odd = pipe(&f);
    odd.stdin.take().unwrap().write_all(&[1]).await.unwrap();
    let result = timeout(Duration::from_secs(4), odd.wait_with_output())
        .await
        .unwrap()
        .unwrap();
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr).contains("incomplete PCM16"));
}

#[tokio::test]
async fn date_required_at_eof_finishes_without_audio_or_a_model_turn() {
    held_at_eof("小羽今天还是明天开会", "speech.date_required").await;
}

#[tokio::test]
async fn time_required_at_eof_finishes_without_audio_or_a_model_turn() {
    held_at_eof("小羽明天上午九点还是上午十点开会", "speech.time_required").await;
}

async fn held_at_eof(words: &'static str, event: &str) {
    let VoiceRig {
        daemon,
        peer,
        mut calls,
        ..
    } = rig(1, true, Some(words)).await;
    let mut child = pipe(&daemon);
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&[9; 5760])
        .await
        .unwrap();
    let out = timeout(Duration::from_secs(5), child.wait_with_output())
        .await
        .unwrap()
        .unwrap();
    let log = String::from_utf8(out.stderr).unwrap();
    assert!(out.status.success(), "{log}");
    assert!(
        log.contains(event) && !log.contains("speech.final"),
        "{log}"
    );
    assert!(out.stdout.is_empty() && calls.try_recv().is_err());
    assert_eq!(daemon.get("/v1/aif/tasks").await["tasks"], json!([]));
    peer.await.unwrap();
}
