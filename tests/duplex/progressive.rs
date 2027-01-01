//! Exercise real PCM over WebSocket and inspect each multipart WAV. The
//! recognition service waits for explicit release so cancellation is testable.
use super::*;
use axum::body::Bytes;
use tokio::{
    sync::{mpsc, oneshot},
    time::Instant,
};

struct Asr {
    pcm: Vec<u8>,
    response: oneshot::Sender<Value>,
}

struct Capture {
    fixture: Fixture,
    ws: Socket,
    model: mpsc::Receiver<Value>,
    requests: mpsc::Receiver<Asr>,
}

impl Capture {
    async fn open(enabled: bool) -> Self {
        let (tx, requests) = mpsc::channel(16);
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let router = Router::new().route(
            "/asr",
            post(move |body: Bytes| {
                let tx = tx.clone();
                async move {
                    let start = body.windows(4).position(|w| w == b"RIFF").unwrap();
                    let wav = &body[start..];
                    assert_eq!(&wav[8..12], b"WAVE");
                    let len = u32::from_le_bytes(wav[40..44].try_into().unwrap()) as usize;
                    let (response, rx) = oneshot::channel();
                    let _ = tx
                        .send(Asr {
                            pcm: wav[44..44 + len].to_vec(),
                            response,
                        })
                        .await;
                    Json(rx.await.unwrap_or_default())
                }
            }),
        );
        tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        let (fixture, ws, model) = configured_preview_server(true, |cfg| {
            cfg["realtime"]["progressive_asr"] = json!(enabled);
            cfg["voice"] = json!({"enabled":true, "vad_silence_ms":100,
                "asr":{"model":"asr","endpoint":format!("http://{addr}/asr")}});
        })
        .await;
        Self {
            fixture,
            ws,
            model,
            requests,
        }
    }

    async fn start(&mut self, mut options: Value) -> Value {
        options["type"] = json!("audio.start");
        options["source"] = json!("pcm");
        options["transcriber"] = json!("provider");
        options["discussion_only"] = json!(true);
        options["output"] = json!("client");
        send(&mut self.ws, options).await;
        expect(&mut self.ws, "audio.started").await
    }

    async fn frames(&mut self, sample: u8, count: usize) {
        self.ws
            .send(Message::Binary(vec![sample; 640 * count].into()))
            .await
            .unwrap();
    }

    async fn request(&mut self, frames: usize) -> oneshot::Sender<Value> {
        let asr = timeout(Duration::from_secs(3), self.requests.recv())
            .await
            .unwrap()
            .unwrap();
        assert_eq!(asr.pcm.len(), frames * 640);
        assert!(asr.pcm[..40 * 640].iter().all(|b| *b == 9));
        asr.response
    }

    async fn end(&mut self, frames: usize) -> oneshot::Sender<Value> {
        self.frames(0, 5).await;
        let packet = expect(&mut self.ws, "speech.ended").await;
        assert_eq!(packet["samples"], (frames + 5) * 320);
        self.request(frames + 5).await
    }

    async fn inert(&mut self) {
        assert!(self.model.try_recv().is_err());
        assert_eq!(self.fixture.get("/v1/aif/tasks").await["tasks"], json!([]));
        assert_eq!(
            self.fixture.get("/v1/aif/operations").await["operations"],
            json!([])
        );
        send(&mut self.ws, json!({"type":"ping"})).await;
        expect(&mut self.ws, "pong").await;
    }
}

#[tokio::test]
async fn provider_revisions_are_private_until_the_complete_wav_confirms_them() {
    let mut s = Capture::open(true).await;
    assert_eq!(
        s.start(json!({"progressive_asr":true,"speculative_reply":true}))
            .await["progressive_asr"],
        true
    );
    let start = Instant::now();
    // Split a sample window across messages and revise the transcript once.
    s.frames(9, 39).await;
    let seq = expect(&mut s.ws, "speech.started").await["utterance"].clone();
    s.frames(9, 1).await;
    for (frames, words) in [(40, "draft first"), (80, "draft second")] {
        if frames > 40 {
            s.frames(7, 40).await;
        }
        s.request(frames).await.send(json!({"text":words})).unwrap();
        let part = expect(&mut s.ws, "speech.partial").await;
        assert_eq!(part["source"], "provider");
        assert_eq!(part["text"], words);
        assert_eq!(part["utterance"], seq);
        assert_eq!(part["samples"], frames * 320);
        let draft = expect(&mut s.ws, "speech.draft").await;
        assert_eq!(draft["status"], "ready");
        assert_eq!(draft["revision"], part["revision"]);
        assert!(!draft.to_string().contains("answer"));
        let inference = s.model.try_recv().unwrap();
        assert_eq!(inference["messages"][1]["content"], words);
        assert!(inference["tools"].is_null() || inference["tools"] == json!([]));
        s.inert().await;
    }
    let ready = start.elapsed();
    let full = s.end(80).await;
    s.inert().await;
    let released = Instant::now();
    full.send(json!({"text":"draft second"})).unwrap();
    assert_eq!(
        expect(&mut s.ws, "speech.final").await["text"],
        "draft second"
    );
    let packets = through(&mut s.ws, "turn.done").await;
    eprintln!(
        "loopback PCM to two drafts {ready:?}, from full ASR release to turn.done {:?}",
        released.elapsed()
    );
    assert!(packets.iter().any(
        |v| v["type"] == "playback.started" && v["text"] == "answer to draft second, context 2"
    ));
    assert!(s.model.try_recv().is_err());
    assert_eq!(
        s.fixture.get("/v1/aif/tasks").await["tasks"]
            .as_array()
            .unwrap()
            .len(),
        1
    );
}

#[tokio::test]
async fn stop_end_and_barge_in_invalidate_pending_recognition() {
    let mut s = Capture::open(true).await;
    s.start(json!({"progressive_asr":true,"preview":true}))
        .await;
    s.frames(9, 40).await;
    expect(&mut s.ws, "speech.started").await;
    let held = s.request(40).await;
    s.frames(8, 40).await;
    s.inert().await;
    assert!(s.requests.try_recv().is_err());
    let stop = Instant::now();
    send(&mut s.ws, json!({"type":"stop"})).await;
    timeout(Duration::from_millis(1000), expect(&mut s.ws, "stopped"))
        .await
        .unwrap();
    eprintln!("stop during blocked ASR {:?}", stop.elapsed());
    let _ = held.send(json!({"text":"late result"}));
    s.frames(9, 40).await;
    let old = expect(&mut s.ws, "speech.started").await["utterance"].clone();
    let held = s.request(40).await;
    let full = timeout(Duration::from_millis(1000), s.end(40))
        .await
        .unwrap();
    let _ = held.send(json!({"text":"stale partial"}));
    s.frames(9, 40).await;
    let next = expect(&mut s.ws, "speech.started").await["utterance"].clone();
    assert_ne!(next, old);
    let _ = full.send(json!({"text":"stale final"}));
    s.request(40)
        .await
        .send(json!({"text":"new voice"}))
        .unwrap();
    let part = expect(&mut s.ws, "speech.partial").await;
    assert_eq!(part["utterance"], next);
    assert_eq!(
        expect(&mut s.ws, "speech.preview").await["hint"]["summary"],
        "new voice"
    );
    assert_eq!(
        s.model.try_recv().unwrap()["messages"][1]["content"],
        "new voice"
    );
    send(&mut s.ws, json!({"type":"audio.stop"})).await;
    expect(&mut s.ws, "audio.stopped").await;
    s.inert().await;
}

#[tokio::test]
async fn partial_audio_requires_both_opt_ins_and_cannot_be_spoofed() {
    for enabled in [false, true] {
        let mut s = Capture::open(enabled).await;
        for invalid in [
            json!({"type":"speech.start","progressive_asr":true}),
            json!({"type":"audio.start","source":"pcm","progressive_asr":true}),
            json!({"type":"audio.start","source":"pcm","transcriber":"provider","progressive_asr":"true"}),
        ] {
            send(&mut s.ws, invalid).await;
            expect(&mut s.ws, "error").await;
        }
        let ack = s
            .start(json!({"progressive_asr":!enabled, "preview":true}))
            .await;
        assert_ne!(ack["progressive_asr"], true);
        s.frames(9, 40).await;
        let seq = expect(&mut s.ws, "speech.started").await["utterance"].clone();
        send(
            &mut s.ws,
            json!({"type":"speech.partial","utterance":seq,"text":"fake"}),
        )
        .await;
        expect(&mut s.ws, "error").await;
        assert!(
            timeout(Duration::from_millis(100), s.requests.recv())
                .await
                .is_err()
        );
        s.end(40).await.send(json!({"text":"only final"})).unwrap();
        expect(&mut s.ws, "speech.final").await;
        through(&mut s.ws, "turn.done").await;
        assert_eq!(
            s.model.try_recv().unwrap()["messages"][1]["content"],
            "only final"
        );
        assert!(s.model.try_recv().is_err());
    }
}

#[tokio::test]
async fn duplicate_or_exhausted_snapshots_never_replace_the_final() {
    let mut s = Capture::open(true).await;
    s.start(json!({"progressive_asr":true})).await;
    for i in 1..=4 {
        s.frames(9, 40).await;
        if i == 1 {
            expect(&mut s.ws, "speech.started").await;
        }
        let response = s.request(i * 40).await;
        // Leave one snapshot stuck beyond its own deadline. Losing it must
        // release the only in-flight slot, without waiting for speech.ended.
        if i == 2 {
            sleep(Duration::from_millis(1650)).await;
            let _ = response.send(json!({"text":"too late"}));
        } else if i == 3 {
            response.send(json!({"malformed":true})).unwrap();
            sleep(Duration::from_millis(100)).await;
        } else {
            response.send(json!({"text":"repeat"})).unwrap();
            if i == 1 {
                let first = expect(&mut s.ws, "speech.partial").await;
                assert!(first["revision"].is_null());
                assert_eq!(first["text"], "repeat");
            } else {
                sleep(Duration::from_millis(100)).await;
            }
        }
        s.inert().await;
    }
    s.frames(9, 40).await;
    assert!(
        timeout(Duration::from_millis(150), s.requests.recv())
            .await
            .is_err()
    );
    s.end(200)
        .await
        .send(json!({"text":"corrected transcript"}))
        .unwrap();
    assert_eq!(
        expect(&mut s.ws, "speech.final").await["text"],
        "corrected transcript"
    );
    through(&mut s.ws, "turn.done").await;
    assert_eq!(
        s.model.try_recv().unwrap()["messages"][1]["content"],
        "corrected transcript"
    );
    assert!(s.model.try_recv().is_err());
}
