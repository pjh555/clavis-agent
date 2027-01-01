//! The real audio test uses two independent private null sinks. No hardware
//! modules, default daemon, model provider, device names or tokens are needed.
use super::*;
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::{Child as Process, Command as Run},
};
const CLI: &str = env!("CARGO_BIN_EXE_clavisctl");

struct Local {
    dir: tempfile::TempDir,
    server: String,
}

impl Local {
    async fn new(ws: u16) -> Self {
        let dir = tempfile::tempdir().unwrap();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let token = dir.path().join("api-token");
        fs::write(&token, "isolated-test-only-token-00001").unwrap();
        fs::set_permissions(token, fs::Permissions::from_mode(0o600)).unwrap();
        fs::write(
            dir.path().join("test.json"),
            json!({"realtime":{"port":ws}}).to_string(),
        )
        .unwrap();
        let addr = TcpListener::bind("127.0.0.1:0")
            .await
            .unwrap()
            .local_addr()
            .unwrap();
        Self {
            dir,
            server: format!("tcp:{addr}"),
        }
    }
    fn command(&self, program: &str) -> Run {
        let home = self.dir.path();
        let mut cmd = Run::new(program);
        cmd.env_clear()
            .env("HOME", home)
            .env("XDG_RUNTIME_DIR", home)
            .env("PULSE_RUNTIME_PATH", home)
            .env("PULSE_SERVER", &self.server)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .kill_on_drop(true);
        cmd
    }
    fn live(&self) -> Run {
        let mut cmd = self.command(CLI);
        cmd.env("CLAVIS_AGENT_CONFIG", self.dir.path().join("test.json"))
            .env("CLAVIS_AGENT_STATE", self.dir.path())
            .arg("voice-live");
        cmd
    }
    async fn pulse(&self) -> Process {
        let port = self.server.rsplit(':').next().unwrap();
        let mut pulse = self
            .command("/usr/bin/pulseaudio")
            .env_remove("PULSE_SERVER")
            .args([
                "-n",
                "--daemonize=no",
                "--exit-idle-time=-1",
                "--use-pid-file=no",
                "--disallow-exit=yes",
                "--disallow-module-loading=yes",
                "--log-target=stderr",
                "--load=module-null-sink sink_name=test_in rate=16000 channels=1",
                "--load=module-null-sink sink_name=test_out rate=24000 channels=1",
            ])
            .arg(format!(
                "--load=module-native-protocol-tcp listen=127.0.0.1 port={port}"
            ))
            .spawn()
            .unwrap();
        for _ in 0..60 {
            assert!(
                pulse.try_wait().unwrap().is_none(),
                "private PulseAudio startup failed"
            );
            let listing = self
                .command(CLI)
                .arg("voice-devices")
                .output()
                .await
                .unwrap();
            if listing.status.success() {
                let data: Value = serde_json::from_slice(&listing.stdout).unwrap();
                assert_eq!(
                    data["sources"],
                    json!(["test_in.monitor", "test_out.monitor"])
                );
                assert_eq!(data["sinks"], json!(["test_in", "test_out"]));
                assert_eq!(data["pacat_available"], true);
                return pulse;
            }
            sleep(Duration::from_millis(30)).await;
        }
        panic!("private PulseAudio failed to initialize")
    }
    async fn streams(&self, kind: &str) -> String {
        let result = self
            .command("/usr/bin/pactl")
            .args(["list", "short", kind])
            .output()
            .await
            .unwrap();
        assert!(result.status.success());
        String::from_utf8(result.stdout).unwrap()
    }
    async fn inject(&self) -> Process {
        let mut injector = self.audio(&["--playback", "--rate=16000", "--device=test_in"]);
        let mut signal = injector.stdin.take().unwrap();
        signal
            .write_all(&3200i16.to_le_bytes().repeat(4800))
            .await
            .unwrap();
        drop(signal);
        injector
    }

    async fn monitor(&self) -> (Process, tokio::process::ChildStdout) {
        let mut monitor = self.audio(&["--record", "--rate=24000", "--device=test_out.monitor"]);
        let mut speaker = monitor.stdout.take().unwrap();
        speaker.read_i16_le().await.unwrap();
        (monitor, speaker)
    }

    fn audio(&self, args: &[&str]) -> Process {
        self.command("/usr/bin/pacat")
            .args([
                "--raw",
                "--channels=1",
                "--format=s16le",
                "--latency-msec=40",
                "--process-time-msec=10",
            ])
            .args(args)
            .stdin(Stdio::piped())
            .spawn()
            .unwrap()
    }
}

#[tokio::test]
async fn reject_untrusted_device_arguments_before_discovery() {
    let env = Local::new(12345).await;
    for (args, reason) in [
        (&["one"][..], "usage"),
        (&["--aec", "one"], "usage"),
        (&["--aec", "--aec", "sink"], "invalid audio device"),
        (&["--help", "sink"], "invalid audio device"),
        (&["source", "sink;false"], "invalid audio device"),
    ] {
        let result = env.live().args(args).output().await.unwrap();
        assert!(!result.status.success());
        assert!(String::from_utf8_lossy(&result.stderr).contains(reason));
    }
}

type Peer = tokio_tungstenite::WebSocketStream<tokio::net::TcpStream>;

async fn event(peer: &mut Peer, value: Value) {
    peer.send(Message::Text(value.to_string().into()))
        .await
        .unwrap();
}

async fn tone(peer: &mut Peer, sample: i16, frames: usize) {
    event(
        peer,
        json!({"type":"playback.started","format":"pcm16le","rate":24000,"channels":1}),
    )
    .await;
    for _ in 0..frames {
        peer.send(Message::Binary(sample.to_le_bytes().repeat(1920).into()))
            .await
            .unwrap();
    }
    event(peer, json!({"type":"playback.finished","ok":true})).await;
}

#[tokio::test]
#[ignore = "requires /usr/bin/pulseaudio, /usr/bin/pacat and /usr/bin/pactl"]
async fn private_pulse_duplex_and_barge_in() {
    timeout(Duration::from_secs(18), exercise()).await.unwrap();
}

async fn accept_voice(server: &TcpListener, env: &Local) -> Peer {
    let (stream, _) = server.accept().await.unwrap();
    let mut peer = tokio_tungstenite::accept_async(stream).await.unwrap();
    event(
        &mut peer,
        json!({"type":"session.ready","streaming_asr_available":true}),
    )
    .await;
    let start = peer.next().await.unwrap().unwrap();
    let start: Value = serde_json::from_str(start.to_text().unwrap()).unwrap();
    assert_eq!(start["discussion_only"], true);
    assert_eq!(start["type"], "audio.start");
    assert!(env.streams("source-outputs").await.is_empty());
    assert!(env.streams("sink-inputs").await.is_empty());
    event(
        &mut peer,
        json!({"type":"audio.started","format":"pcm16le","rate":16000,
        "source":"pcm","channels":1,"transcriber":"vosk"}),
    )
    .await;

    // Confirm capture runs before injecting the first samples.
    assert!(peer.next().await.unwrap().unwrap().is_binary());
    peer
}

async fn exercise() {
    let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let env = Local::new(server.local_addr().unwrap().port()).await;
    let pulse = env.pulse().await;

    // No implicit monitor capture. An explicit pair must exist and match directions.
    for args in [&[][..], &["test_in.monitor", "unknown"]] {
        let result = env.live().args(args).output().await.unwrap();
        assert!(!result.status.success());
        assert!(
            String::from_utf8_lossy(&result.stderr).contains(if args.is_empty() {
                "monitor"
            } else {
                "unknown audio sink"
            })
        );
    }
    let cli = env
        .live()
        .args(["test_in.monitor", "test_out"])
        .spawn()
        .unwrap();
    let mut peer = accept_voice(&server, &env).await;
    let mut injector = env.inject().await;
    loop {
        let bytes = peer.next().await.unwrap().unwrap().into_data();
        if bytes.as_chunks::<2>().0.contains(&3200i16.to_le_bytes()) {
            break;
        }
    }
    assert!(injector.wait().await.unwrap().success());

    let (monitor, mut speaker) = env.monitor().await;
    // Inject 6.4 s, far beyond the pipe capacity.
    tone(&mut peer, -4000, 80).await;
    while speaker.read_i16_le().await.unwrap() != -4000 {}
    event(&mut peer, json!({"type":"speech.started","utterance":2})).await;
    tone(&mut peer, 4000, 10).await;
    timeout(Duration::from_secs(3), async {
        while speaker.read_i16_le().await.unwrap() != 4000 {}
    })
    .await
    .expect("old playback was not discarded");

    finish(&env, pulse, cli, monitor).await;
}

async fn finish(env: &Local, mut pulse: Process, cli: Process, mut monitor: Process) -> String {
    monitor.kill().await.unwrap();
    assert!(
        Command::new("/usr/bin/kill")
            .arg("-INT")
            .arg(cli.id().unwrap().to_string())
            .status()
            .unwrap()
            .success()
    );
    let result = timeout(Duration::from_secs(3), cli.wait_with_output())
        .await
        .unwrap()
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert!(result.stdout.is_empty());
    for _ in 0..30 {
        if env.streams("source-outputs").await.is_empty()
            && env.streams("sink-inputs").await.is_empty()
        {
            pulse.kill().await.unwrap();
            return String::from_utf8(result.stderr).unwrap();
        }
        sleep(Duration::from_millis(20)).await;
    }
    panic!("pacat streams leaked after SIGINT")
}

#[tokio::test]
#[ignore = "requires /usr/bin/pulseaudio, /usr/bin/pacat and /usr/bin/pactl"]
async fn private_pulse_real_daemon_utterance() {
    timeout(Duration::from_secs(20), async {
        let mut rig = voice_pipe::voice_rig(7200).await;
        let f = &rig.daemon;
        let env = Local::new(f.port).await;
        let pulse = env.pulse().await;
        let cli = env
            .command(CLI)
            .env("CLAVIS_AGENT_CONFIG", f.dir.path().join("test.json"))
            .env("CLAVIS_AGENT_STATE", f.dir.path().join("state"))
            .args(["voice-live", "test_in.monitor", "test_out"])
            .spawn()
            .unwrap();

        // Wait for the authenticated client's capture stream before
        // opening our own monitor so it cannot satisfy the readiness check.
        while env.streams("source-outputs").await.is_empty() {
            sleep(Duration::from_millis(20)).await;
        }
        let (monitor, mut speaker) = env.monitor().await;
        assert!(env.inject().await.wait().await.unwrap().success());
        let input = rig.peer.await.unwrap();
        assert!(input.as_chunks::<2>().0.contains(&3200i16.to_le_bytes()));
        assert_eq!(rig.calls.recv().await.as_deref(), Some("已经收到。"));
        while speaker.read_i16_le().await.unwrap() != i16::from_le_bytes([1, 2]) {}
        // First phrase has reached the output sink while the model is paused.
        rig.release.notify_one();
        assert_eq!(rig.calls.recv().await.as_deref(), Some("再见。"));
        while speaker.read_i16_le().await.unwrap() != i16::from_le_bytes([3, 4]) {}
        let log = finish(&env, pulse, cli, monitor).await;
        assert!(
            log.contains("speech.partial")
                && log.contains("speech.final")
                && log.contains("turn.done"),
            "{log}"
        );
        assert_eq!(f.get("/v1/aif/operations").await["operations"], json!([]));
    })
    .await
    .expect("full voice device loop did not finish");
}

#[tokio::test]
#[ignore = "requires /usr/bin/pulseaudio, /usr/bin/pacat and /usr/bin/pactl"]
async fn private_pulse_aec_preserves_barge_in() {
    timeout(Duration::from_secs(18), async {
        let server = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let env = Local::new(server.local_addr().unwrap().port()).await;
        let pulse = env.pulse().await;
        // This explicit monitor connects the speaker directly back to the
        // microphone. PulseAudio performs the actual 24 -> 16 kHz conversion.
        let cli = env
            .live()
            .args(["--aec", "test_out.monitor", "test_out"])
            .spawn()
            .unwrap();
        let mut peer = accept_voice(&server, &env).await;
        let (monitor, mut speaker) = env.monitor().await;
        event(
            &mut peer,
            json!({"type":"playback.started","format":"pcm16le","rate":24000,"channels":1}),
        )
        .await;
        for j in 0..80 {
            let chunk: Vec<u8> = (0..1920)
                .flat_map(|i| {
                    let t = (j * 1920 + i) as f64 / 24000.;
                    let wave = |hz: f64| (std::f64::consts::TAU * hz * t).sin();
                    let v = 3400. * wave(400. + 90. * t)
                        + 1800. * wave(937. + 19. * t)
                        + 1400. * wave(2410. - 53. * t);
                    (v as i16).to_le_bytes()
                })
                .collect();
            peer.send(Message::Binary(chunk.into())).await.unwrap();
        }
        event(&mut peer, json!({"type":"playback.finished","ok":true})).await;
        // Verify the output is actually audible to an independent observer.
        while speaker.read_i16_le().await.unwrap().unsigned_abs() < 3000 {}
        let mut quiet = 0;
        let mut hot = 0;
        let mut peak = 0.;
        for _ in 0..50 {
            let data = peer.next().await.unwrap().unwrap().into_data();
            assert_eq!(data.len(), 640);
            let rms = frame_rms(&data);
            peak = f32::max(peak, rms);
            hot = if rms > 500. { hot + 1 } else { 0 };
            assert!(hot < 3, "direct playback crossed VAD threshold, RMS {rms}");
            quiet += usize::from(rms < 500.);
        }
        eprintln!("virtual direct-loop AEC quiet frames {quiet}/50, peak RMS {peak}");
        assert!(quiet >= 45);
        // An independent source mixed into the virtual microphone must
        // still trigger VAD while the original speaker is playing.
        let mut human = env.audio(&["--playback", "--rate=24000", "--device=test_out"]);
        let near: Vec<u8> = (0..12000)
            .flat_map(|i| {
                let t = i as f32 / 24000.;
                ((4000. * (std::f32::consts::TAU * 1300. * t).sin()) as i16).to_le_bytes()
            })
            .collect();
        let mut input = human.stdin.take().unwrap();
        let inject = tokio::spawn(async move { input.write_all(&near).await.unwrap() });
        hot = 0;
        for _ in 0..80 {
            let data = peer.next().await.unwrap().unwrap().into_data();
            hot = if frame_rms(&data) > 1000. { hot + 1 } else { 0 };
            if hot >= 3 {
                break;
            }
        }
        assert_eq!(hot, 3, "AEC muted the interruption");
        event(&mut peer, json!({"type":"speech.started","utterance":2})).await;
        tone(&mut peer, -12000, 10).await;
        inject.await.unwrap();
        assert!(human.wait().await.unwrap().success());
        timeout(Duration::from_secs(3), async {
            while speaker.read_i16_le().await.unwrap() != -12000 {}
        })
        .await
        .expect("AEC did not switch to the new playback");
        finish(&env, pulse, cli, monitor).await;
    })
    .await
    .unwrap();
}

fn frame_rms(bytes: &[u8]) -> f32 {
    let energy = bytes
        .as_chunks::<2>()
        .0
        .iter()
        .map(|s| f32::from(i16::from_le_bytes(*s)).powi(2))
        .sum::<f32>();
    (energy / 320.).sqrt()
}

#[tokio::test]
#[ignore = "requires /usr/bin/pulseaudio, /usr/bin/pacat and /usr/bin/pactl"]
async fn private_pulse_native_duplex_reports_playback_and_flushes_old_audio() {
    timeout(Duration::from_secs(20),async{
        let server=TcpListener::bind("127.0.0.1:0").await.unwrap();
        let env=Local::new(server.local_addr().unwrap().port()).await;
        let pulse=env.pulse().await;
        let cli=env.live().args(["--native","--auto-route","test_in.monitor","test_out"]).spawn().unwrap();
        let (stream,_)=server.accept().await.unwrap();
        let mut peer=tokio_tungstenite::accept_async(stream).await.unwrap();
        event(&mut peer,json!({"type":"session.ready","native_available":true})).await;
        let raw=peer.next().await.unwrap().unwrap();
        let start:Value=serde_json::from_str(raw.to_text().unwrap()).unwrap();
        assert_eq!(start,json!({"type":"native.start","auto_route":true}));
        assert!(env.streams("source-outputs").await.is_empty());
        event(&mut peer,json!({"type":"native.started","format":"pcm16le","channels":1,"rate":24000,"routing":"rules"})).await;
        let first=peer.next().await.unwrap().unwrap();
        assert!(first.is_binary() && first.len()==960);
        let (monitor,mut speaker)=env.monitor().await;
        event(&mut peer,json!({"type":"playback.started","item_id":"old","format":"pcm16le","rate":24000,"channels":1})).await;
        peer.send(Message::Binary((-4000i16).to_le_bytes().repeat(48000).into())).await.unwrap();
        let mut injector=env.inject().await;
        let mut heard=false;
        let mut reported=false;
        while !heard || !reported{
            match peer.next().await.unwrap().unwrap(){
                Message::Binary(bytes)=>{
                    assert_eq!(bytes.len(),960);
                    heard|=bytes.as_chunks::<2>().0.iter().any(|b|i16::from_le_bytes(*b)>2000);
                }
                Message::Text(raw)=>{
                    let ack:Value=serde_json::from_str(&raw).unwrap();
                    assert_eq!(ack["type"],"native.played");
                    assert_eq!(ack["item_id"],"old");
                    assert!(ack["samples"].as_u64().is_some_and(|x|x>0 && x<=48000));
                    reported=true;
                }
                _=>panic!("unexpected client message")
            }
        }
        assert!(injector.wait().await.unwrap().success());
        while speaker.read_i16_le().await.unwrap()!=-4000 {}
        event(&mut peer,json!({"type":"playback.stopped","flush":true})).await;
        event(&mut peer,json!({"type":"playback.started","item_id":"new","format":"pcm16le","rate":24000,"channels":1})).await;
        peer.send(Message::Binary(4000i16.to_le_bytes().repeat(12000).into())).await.unwrap();
        timeout(Duration::from_secs(2),async{
            while speaker.read_i16_le().await.unwrap()!=4000{}
        }).await.expect("new speech blocked behind old audio");
        finish(&env,pulse,cli,monitor).await;
    }).await.unwrap();
}
