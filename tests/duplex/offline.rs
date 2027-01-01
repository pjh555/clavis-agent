//! Real speech engines and daemon, controlled model. No microphone needed.
use super::*;
use tokio::io::AsyncWriteExt;

#[tokio::test]
#[ignore = "requires CLAVIS_TEST_POCKETSPHINX_DIR and FFmpeg with Flite + ASR"]
async fn local_recognition_model_and_pcm_playback() {
    let speech = Command::new("ffmpeg")
        .args([
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "flite=text=one two three four five:voice=slt",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "s16le",
            "pipe:1",
        ])
        .output()
        .unwrap();
    assert!(speech.status.success());
    let mut f = Fixture::start().await;
    let path = f.dir.path().join("test.json");
    let mut c: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    c["voice"] = json!({"enabled":true,"transcriber":"pocketsphinx","vad_threshold":180,
        "vad_silence_ms":480,"pocketsphinx_dir":std::env::var("CLAVIS_TEST_POCKETSPHINX_DIR").unwrap(),
        "tts":{"engine":"flite","voice":"slt"}});
    c["realtime"]["streaming_tts"] = json!(true);
    fs::write(&path, c.to_string()).unwrap();
    f.restart().await;
    let mut cli = super::voice_pipe::pipe(&f);
    cli.stdin
        .take()
        .unwrap()
        .write_all(&speech.stdout)
        .await
        .unwrap();
    let output = timeout(Duration::from_secs(20), cli.wait_with_output())
        .await
        .unwrap()
        .unwrap();
    let events = String::from_utf8(output.stderr).unwrap();
    assert!(output.status.success(), "{events}");
    let data = events
        .lines()
        .filter_map(|raw| serde_json::from_str::<Value>(raw).ok())
        .collect::<Vec<_>>();
    assert!(
        data.iter()
            .any(|v| v["type"] == "speech.final" && v["text"] == "one two three four five"),
        "{events}"
    );
    assert!(
        data.iter()
            .any(|v| v["type"] == "playback.finished" && v["ok"] == true),
        "{events}"
    );
    assert!(
        output.stdout.len() > 8000
            && output.stdout.len() % 2 == 0
            && output.stdout.iter().any(|x| *x != 0)
    );
}
