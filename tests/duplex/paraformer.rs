//! Drive the real CLI recognizer boundary with a deterministic local stand-in.
//! The separate ignored library test exercises actual Sherpa-ONNX inference.
use super::*;

pub(super) fn model() -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    for file in ["model.int8.onnx", "tokens.txt"] {
        fs::write(dir.path().join(file), "").unwrap();
    }
    let program = dir.path().join("sherpa-onnx-offline");
    fs::write(
        &program,
        r#"#!/bin/sh
size=$(/usr/bin/wc -c </proc/self/fd/0) || exit 1
echo "$size" >> sizes
case "$size" in
25644) echo '{"text":"今 天 天 气"}';;
28844) echo '{"text":"今 天 天 气"}';;
54444) echo '{"text":"明 天 天 气"}';;
*) exit 1;;
esac
"#,
    )
    .unwrap();
    fs::set_permissions(program, fs::Permissions::from_mode(0o700)).unwrap();
    dir
}

async fn frames(ws: &mut Socket, sample: u8, n: usize) {
    ws.send(Message::Binary(vec![sample; n * 640].into()))
        .await
        .unwrap();
}

#[tokio::test]
async fn local_snapshot_drafts_require_identical_final_audio_transcription() {
    let model = model();
    let (f,mut ws,mut seen)=configured_preview_server(true,|cfg|{
        cfg["realtime"]["progressive_asr"]=json!(true);
        cfg["realtime"]["mandarin"]=json!(true);
        cfg["voice"]=json!({"enabled":true,"vad_silence_ms":100,"transcriber":"paraformer","paraformer":{
            "program":model.path().join("sherpa-onnx-offline"), "model_dir":model.path()
        }});
    }).await;
    for invalid in [
        json!({"type":"speech.start","early_wake":true}),
        json!({"type":"audio.start","source":"pcm","transcriber":"paraformer","early_wake":true,"discussion_only":true}),
        json!({"type":"audio.start","source":"pcm","transcriber":"paraformer","progressive_asr":true,"early_wake":true}),
        json!({"type":"audio.start","source":"pcm","transcriber":"paraformer","early_wake":"true"}),
    ] {
        send(&mut ws, invalid).await;
        expect(&mut ws, "error").await;
    }
    send(&mut ws,json!({"type":"audio.start","source":"pcm","transcriber":"paraformer","progressive_asr":true,"discussion_only":true,"speculative_reply":true})).await;
    assert_eq!(
        expect(&mut ws, "audio.started").await["progressive_asr"],
        true
    );
    for exact in [true, false] {
        for _ in 0..8 {
            frames(&mut ws, 9, 5).await;
        }
        let seq = expect(&mut ws, "speech.started").await["utterance"].clone();
        let partial = expect(&mut ws, "speech.partial").await;
        assert_eq!(partial["source"], "paraformer");
        assert_eq!(partial["samples"], 12800);
        assert_eq!(partial["utterance"], seq);
        assert_eq!(partial["text"], "今天天气");
        assert_eq!(expect(&mut ws, "speech.draft").await["status"], "ready");
        let req = seen.try_recv().unwrap();
        assert_eq!(
            req["messages"].as_array().unwrap().last().unwrap()["content"],
            "今天天气"
        );
        assert!(req["tools"].is_null() || req["tools"] == json!([]));
        if !exact {
            // The second prefix fails. The full recognition still runs.
            frames(&mut ws, 9, 40).await;
            for _ in 0..100 {
                if fs::read_to_string(model.path().join("sizes"))
                    .unwrap()
                    .ends_with("51244\n")
                {
                    break;
                }
                sleep(Duration::from_millis(10)).await;
            }
        }
        frames(&mut ws, 0, 5).await;
        expect(&mut ws, "speech.ended").await;
        let final_text = if exact {
            "今天天气"
        } else {
            "明天天气"
        };
        assert_eq!(expect(&mut ws, "speech.final").await["text"], final_text);
        through(&mut ws, "turn.done").await;
        if !exact {
            let retry = seen.try_recv().unwrap();
            assert_eq!(
                retry["messages"].as_array().unwrap().last().unwrap()["content"],
                final_text
            );
        }
        assert!(seen.try_recv().is_err());
    }
    assert_eq!(
        fs::read_to_string(model.path().join("sizes")).unwrap(),
        "25644\n28844\n25644\n51244\n54444\n"
    );
    assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
}

// Inspect the actual subprocess, not a timing proxy for model reuse.
fn resident_pid(f: &Fixture) -> u32 {
    let parent = format!("PPid:\t{}", f.daemon.id());
    let mut found = Vec::new();
    for entry in fs::read_dir("/proc").unwrap().flatten() {
        let Ok(pid) = entry.file_name().to_string_lossy().parse::<u32>() else {
            continue;
        };
        if fs::read_to_string(entry.path().join("status"))
            .is_ok_and(|s| s.lines().any(|line| line == parent))
            && fs::read_link(entry.path().join("exe"))
                .is_ok_and(|path| path.ends_with("clavis-asr"))
        {
            found.push(pid);
        }
    }
    assert_eq!(found.len(), 1, "expected a single resident child");
    found[0]
}

#[tokio::test]
#[ignore = "requires local Sherpa-ONNX 2.0.4 library, Paraformer model and 16kHz mono s16le audio"]
async fn resident_mandarin_reuses_worker_across_paraformer_and_hybrid() {
    let var = |name: &str| std::env::var(name).unwrap();
    let mut pcm = fs::read(var("CLAVIS_TEST_PARAFORMER_PCM")).unwrap();
    pcm.extend([0; 16_000]);
    let expected = var("CLAVIS_TEST_PARAFORMER_EXPECT");
    // Leave the streaming peer stalled. A hybrid final must still be produced
    // by the same local recognizer, with a fresh stream for each utterance.
    let peer = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = peer.local_addr().unwrap();
    let (fixture, mut ws, _seen) = configured_preview_server(false, |cfg| {
        cfg["realtime"]["streaming_asr"] = json!(true);
        cfg["voice"] = json!({"enabled":true,"vad_threshold":50,"vad_silence_ms":450,
        "transcriber":"paraformer","vosk":{"endpoint":format!("ws://{address}/asr")},
        "paraformer":{
            "program":env!("CARGO_BIN_EXE_clavis-asr"),"resident":true,
            "model_dir":var("CLAVIS_TEST_PARAFORMER_DIR"),
            "library":var("CLAVIS_TEST_PARAFORMER_LIB")
        }});
    })
    .await;
    let mut first = None;
    for mode in ["paraformer", "hybrid", "paraformer"] {
        send(
            &mut ws,
            json!({"type":"audio.start","source":"pcm",
            "transcriber":mode,"discussion_only":true}),
        )
        .await;
        let ack = expect(&mut ws, "audio.started").await;
        assert_eq!(ack["resident_asr"], true);
        for frame in pcm.chunks(6400) {
            ws.send(Message::Binary(frame.to_vec().into()))
                .await
                .unwrap();
        }
        // A cold native model is allowed the daemon's full startup deadline.
        let events = through_within(&mut ws, "turn.done", Duration::from_secs(46)).await;
        let finals: Vec<_> = events
            .iter()
            .filter(|e| e["type"] == "speech.final")
            .collect();
        assert_eq!(finals.len(), 1, "{events:?}");
        assert_eq!(finals[0]["text"], expected);
        if mode == "hybrid" {
            assert_eq!(finals[0]["source"], "paraformer");
        }
        let pid = resident_pid(&fixture);
        assert_eq!(*first.get_or_insert(pid), pid);
        send(&mut ws, json!({"type":"audio.stop"})).await;
        expect(&mut ws, "audio.stopped").await;
    }
}
