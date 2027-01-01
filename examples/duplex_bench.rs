//! Loopback latency and cancellation probe for the production daemon.
//! See docs/benchmark.md for measurement boundaries.
#![forbid(unsafe_code)]
use anyhow::{Context, Result, bail, ensure};
use axum::{Json, Router, body::Body, extract::State, routing::post};
use futures_util::{SinkExt, StreamExt};
use serde_json::{Value, json};
use std::{
    convert::Infallible,
    env, fs,
    path::PathBuf,
    process::{Child, Command, Stdio},
    time::{Duration, Instant},
};
use tokio::{
    net::{TcpListener, TcpStream},
    sync::{mpsc, oneshot},
    time::{sleep, timeout},
};
use tokio_tungstenite::{
    WebSocketStream, accept_async, client_async,
    tungstenite::{Message, client::IntoClientRequest},
};

const LIMIT: Duration = Duration::from_secs(10);
const LOOPBACK: &str = "127.0.0.1:0";
const VOICED: [u8; 5120] = [9; 5120]; // 160 ms at 16 kHz, mono, s16le
const SILENCE: [u8; 3200] = [0; 3200]; // one VAD hangover
type Socket = WebSocketStream<TcpStream>;

struct Daemon(Child);
impl Drop for Daemon {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

async fn daemon(
    dir: &std::path::Path,
    asr: &TcpListener,
    http: &TcpListener,
) -> Result<(Daemon, Socket)> {
    let executable = env::var_os("CLAVIS_DAEMON")
        .map(PathBuf::from)
        .unwrap_or(env::current_exe()?.with_file_name("clavis-agentd"));
    let addr = http.local_addr()?;
    let port = TcpListener::bind(LOOPBACK).await?.local_addr()?.port();
    let config = dir.join("config.json");
    let state = dir.join("state");
    fs::write(&config, json!({
        "port":port,"unix_socket":false,
        "models":{"providers":[{"base_url":format!("http://{addr}/v1"),"model":"bench","stream":true}]},
        "realtime":{"enabled":true,"port":port,"streaming_asr":true,"streaming_tts":true},
        "voice":{"enabled":true,"vad_silence_ms":100,
            "vosk":{"endpoint":format!("ws://{}",asr.local_addr()?)},
            "tts":{"endpoint":format!("http://{addr}/tts"),"model":"bench","voice":"bench"}}
    }).to_string())?;
    let mut child = Daemon(
        Command::new(
            executable
                .canonicalize()
                .context("set CLAVIS_DAEMON to clavis-agentd")?,
        )
        .current_dir(dir)
        .env_clear()
        .env("HOME", dir)
        .env("CLAVIS_AGENT_CONFIG", config)
        .env("CLAVIS_AGENT_STATE", &state)
        .env("TOKIO_WORKER_THREADS", "2")
        .stdout(Stdio::null())
        .stdin(Stdio::null())
        .spawn()?,
    );
    let stream = loop {
        ensure!(
            child.0.try_wait()?.is_none(),
            "daemon exited during startup"
        );
        if let Ok(tcp) = TcpStream::connect(("127.0.0.1", port)).await {
            break tcp;
        }
        sleep(Duration::from_millis(15)).await;
    };
    stream.set_nodelay(true)?;
    let mut req = format!("ws://127.0.0.1:{port}/v1/realtime").into_client_request()?;
    req.headers_mut().insert(
        "x-clavis-token",
        fs::read_to_string(state.join("api-token"))?
            .trim()
            .parse()?,
    );
    let (mut ws, _) = client_async(req, stream).await?;
    expect(&mut ws, "session.ready").await?;
    send(
        &mut ws,
        json!({"type":"audio.start","source":"pcm","transcriber":"vosk",
        "discussion_only":true,"output":"pcm","streaming_tts":true}),
    )
    .await?;
    ensure!(expect(&mut ws, "audio.started").await?["streaming_asr"] == true);
    Ok((child, ws))
}

// Observe response-body disposal on the provider side, independently of the
// client's "stopped" event. No stream can finish naturally during a trial.
struct Call {
    mime: &'static str,
    request: Value,
    reply: oneshot::Sender<Vec<u8>>,
    alive: oneshot::Sender<()>,
}
async fn endpoint(
    tx: mpsc::Sender<Call>,
    request: Value,
    mime: &'static str,
) -> impl axum::response::IntoResponse {
    let (reply, data) = oneshot::channel();
    let (alive, hold) = oneshot::channel();
    let _ = tx
        .send(Call {
            mime,
            request,
            reply,
            alive,
        })
        .await;
    let stream = async_stream::stream! {
        if let Ok(bytes)=data.await {
            yield Ok::<_,Infallible>(bytes);
            let _ = hold.await;
        }
    };
    ([("content-type", mime)], Body::from_stream(stream))
}

fn providers(http: TcpListener) -> mpsc::Receiver<Call> {
    let (tx, rx) = mpsc::channel(4);
    let app = Router::new()
        .route(
            "/v1/chat/completions",
            post(|State(tx), Json(v)| endpoint(tx, v, "text/event-stream")),
        )
        .route(
            "/tts",
            post(|State(tx), Json(v)| endpoint(tx, v, "audio/pcm")),
        )
        .with_state(tx);
    tokio::spawn(async move { axum::serve(http, app).await });
    rx
}

async fn send(ws: &mut Socket, v: Value) -> Result<()> {
    ws.send(Message::Text(v.to_string().into())).await?;
    Ok(())
}
async fn frame(ws: &mut Socket) -> Result<Message> {
    Ok(ws.next().await.context("socket closed")??)
}
async fn event(ws: &mut Socket) -> Result<Value> {
    let packet = frame(ws).await?;
    ensure!(
        packet.is_text(),
        "unexpected binary or control frame (early or stale PCM)"
    );
    Ok(serde_json::from_str(packet.to_text()?)?)
}
async fn expect(ws: &mut Socket, kind: &str) -> Result<Value> {
    let v = event(ws).await?;
    ensure!(v["type"] == kind, "expected {kind}, received {v}");
    Ok(v)
}

struct Sample {
    final_text: Duration,
    first_pcm: Duration,
    stopped: Duration,
}

async fn recognize(
    ws: &mut Socket,
    asr: &TcpListener,
    calls: &mut mpsc::Receiver<Call>,
    n: u32,
) -> Result<(Instant, Duration, String)> {
    ws.send(Message::Binary(VOICED.as_slice().into())).await?;
    let started = expect(ws, "speech.started").await?;
    ensure!(started["utterance"] == n);
    let (tcp, _) = asr.accept().await?;
    tcp.set_nodelay(true)?;
    let mut peer = accept_async(tcp).await?;
    ensure!(
        event(&mut peer).await?
            == json!({"config":{"sample_rate":16000,"words":false,"max_alternatives":0}})
    );
    ensure!(
        frame(&mut peer).await? == Message::Binary(VOICED.as_slice().into()),
        "unexpected voiced prefix"
    );
    send(&mut peer, json!({"partial":"测试"})).await?;
    let partial = expect(ws, "speech.partial").await?;
    ensure!(partial["source"] == "vosk" && partial["samples"] == 2560 && partial["text"] == "测试");
    ensure!(calls.is_empty(), "provider invoked on partial speech");

    let silence = Message::Binary(SILENCE.as_slice().into());
    let prompt = format!("测试语音服务{n}");
    let input = Instant::now();
    ws.send(silence).await?;
    ensure!(expect(ws, "speech.ended").await?["samples"] == 4160);
    ensure!(
        frame(&mut peer).await? == Message::Binary(SILENCE.as_slice().into()),
        "unexpected VAD suffix"
    );
    ensure!(event(&mut peer).await? == json!({"eof":1}));
    ensure!(calls.is_empty(), "provider invoked before final transcript");
    send(&mut peer, json!({"partial":"测试"})).await?;
    send(&mut peer, json!({"text":prompt})).await?;
    let transcript = expect(ws, "speech.final").await?;
    let final_text = input.elapsed();
    ensure!(transcript["utterance"] == n && transcript["text"] == prompt);
    Ok((input, final_text, prompt))
}

async fn trial(
    ws: &mut Socket,
    asr: &TcpListener,
    calls: &mut mpsc::Receiver<Call>,
    n: u32,
) -> Result<Sample> {
    let (input, final_text, prompt) = recognize(ws, asr, calls, n).await?;
    let model = calls.recv().await.context("missing model")?;
    ensure!(model.mime == "text/event-stream", "expected model request");
    let req = &model.request;
    ensure!(req["stream"] == true && req["tools"].as_array().is_none_or(Vec::is_empty));
    ensure!(
        req["messages"]
            .as_array()
            .and_then(|m| m.last())
            .context("no input")?["content"]
            == prompt
    );
    let first = format!("开始播放第{n}段。");
    let next = format!("准备预取第{n}段。");
    let sse = json!({"choices":[{"delta":{"content":format!("{first}{next}")}}]});
    model
        .reply
        .send(format!("data: {sse}\n\n").into_bytes())
        .ok()
        .context("model response closed")?;
    let tts = calls.recv().await.context("missing TTS")?;
    ensure!(
        tts.mime == "audio/pcm"
            && tts.request["input"] == first
            && tts.request["response_format"] == "pcm"
    );
    let pcm = n.to_le_bytes().repeat(240); // distinct 20 ms frame per turn
    tts.reply
        .send(pcm.clone())
        .ok()
        .context("TTS response closed")?;

    let mut began = false;
    let mut delta = false;
    loop {
        let v = event(ws).await?;
        ensure!(v["turn_id"] == n, "stale turn: {v}");
        match v["type"].as_str() {
            Some("turn.started") if !began => began = true,
            Some("response.delta") if began => delta = true,
            Some("playback.started") if delta => {
                ensure!(v["format"] == "pcm16le" && v["rate"] == 24000 && v["channels"] == 1);
                break;
            }
            _ => bail!("unexpected event before first audio: {v}"),
        }
    }
    let packet = frame(ws).await?;
    let first_pcm = input.elapsed();
    ensure!(
        packet == Message::Binary(pcm.into()),
        "invalid or stale first audio frame"
    );
    let prefetch = calls.recv().await.context("missing TTS prefetch")?;
    ensure!(
        prefetch.mime == "audio/pcm"
            && prefetch.request["input"] == next
            && prefetch.request["response_format"] == "pcm"
    );
    prefetch
        .reply
        .send(vec![0xff; 960])
        .ok()
        .context("prefetch response closed")?;
    let mut active = [model.alive, tts.alive, prefetch.alive];
    ensure!(
        active.iter().all(|tx| !tx.is_closed()),
        "stream closed before stop"
    );
    let stop = Instant::now();
    send(ws, json!({"type":"stop"})).await?;
    ensure!(expect(ws, "turn.cancelled").await?["turn_id"] == n);
    ensure!(expect(ws, "stopped").await?["turn_id"] == n);
    let stopped = stop.elapsed();

    // An acknowledgement alone cannot prove the outstanding requests died.
    for stream in &mut active {
        stream.closed().await;
    }
    send(ws, json!({"type":"ping"})).await?;
    expect(ws, "pong").await?;
    ensure!(calls.is_empty(), "stale provider request");
    Ok(Sample {
        final_text,
        first_pcm,
        stopped,
    })
}

fn stats(times: impl Iterator<Item = Duration>) -> Value {
    let mut v: Vec<_> = times.map(|d| d.as_nanos()).collect();
    v.sort_unstable();
    let n = v.len();
    json!({
        "median": (v[(n - 1) / 2] + v[n / 2]) as f64 / 2_000_000.0,
        "p95": v[(n * 95).div_ceil(100) - 1] as f64 / 1_000_000.0,
        "max": v[n - 1] as f64 / 1_000_000.0,
    })
}

#[tokio::main(worker_threads = 2)]
async fn main() -> Result<()> {
    let mut iterations = 30u32;
    let mut warmup = 3u32;
    let mut args = env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--iterations" => {
                iterations = args.next().context("missing iteration count")?.parse()?
            }
            "--warmup" => warmup = args.next().context("missing warmup count")?.parse()?,
            "--help" | "-h" => {
                println!("clavis-duplex-bench [--iterations 30] [--warmup 3]");
                return Ok(());
            }
            _ => bail!("unrecognized flag: {arg}"),
        }
    }
    ensure!(
        iterations > 0 && iterations <= 10000 && warmup <= 10000,
        "iterations: 1..=10000, warmup: 0..=10000"
    );
    let dir = tempfile::tempdir()?;
    let asr = TcpListener::bind(LOOPBACK).await?;
    let http = TcpListener::bind(LOOPBACK).await?;
    let (_daemon, mut ws) = timeout(LIMIT, daemon(dir.path(), &asr, &http))
        .await
        .context("daemon startup timed out")??;
    let mut calls = providers(http);
    let mut samples = Vec::new();
    for n in 1..=warmup + iterations {
        let sample = timeout(LIMIT, trial(&mut ws, &asr, &mut calls, n))
            .await
            .with_context(|| format!("trial {n} timed out"))?
            .with_context(|| format!("trial {n} failed"))?;
        if n > warmup {
            samples.push(sample);
        }
    }
    ws.close(None).await?;
    println!(
        "{}",
        serde_json::to_string_pretty(&json!({
            "scenario":"loopback_vosk_sse_pcm_stop","iterations":iterations,"warmup":warmup,
            "latency_ms":{
                "input_to_final":stats(samples.iter().map(|s|s.final_text)),
                "input_to_first_pcm":stats(samples.iter().map(|s|s.first_pcm)),
                "stop_to_stopped":stats(samples.iter().map(|s|s.stopped))
            }
        }))?
    );
    Ok(())
}

#[test]
fn median_and_nearest_rank_p95_in_milliseconds() {
    let even = stats((1..=20).rev().map(Duration::from_millis));
    assert_eq!(even, json!({"median":10.5,"p95":19.0,"max":20.0}));
    let one = stats([Duration::from_micros(1500)].into_iter());
    assert_eq!(one, json!({"median":1.5,"p95":1.5,"max":1.5}));
}
