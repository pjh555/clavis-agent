//! Duplex voice. Raw pipe mode reserves stdout for PCM. Events go to stderr.
//! Capture and playback have separate bounded queues. A microphone read
//! cannot delay playback or prevent the main process from terminating.
#[path = "voice/device.rs"]
mod device;
#[path = "voice/echo.rs"]
mod echo;
pub(super) use device::{devices, live};

use super::*;
use std::io::{Read, Write};
use tokio::sync::oneshot;
use tokio_util::sync::CancellationToken;

fn capture() -> mpsc::Receiver<io::Result<Vec<u8>>> {
    let (tx, rx) = mpsc::channel(8);
    std::thread::spawn(move || {
        let mut source = io::stdin().lock();
        let mut buf = [0; 3200];
        loop {
            match source.read(&mut buf) {
                Ok(0) => break,
                Ok(n) => {
                    if tx.blocking_send(Ok(buf[..n].to_vec())).is_err() {
                        break;
                    }
                }
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    let _ = tx.blocking_send(Err(e));
                    break;
                }
            }
        }
    });
    rx
}
type Audio = (CancellationToken, Vec<u8>);
fn playback() -> (mpsc::Sender<Audio>, oneshot::Receiver<io::Result<()>>) {
    let (tx, mut rx) = mpsc::channel::<Audio>(16);
    let (finish, done) = oneshot::channel();
    std::thread::spawn(move || {
        let mut play = || -> io::Result<()> {
            let mut sink = io::stdout().lock();
            while let Some((stop, bytes)) = rx.blocking_recv() {
                for part in bytes.chunks(1920) {
                    if stop.is_cancelled() {
                        break;
                    }
                    sink.write_all(part)?;
                    sink.flush()?;
                }
            }
            Ok(())
        };
        let _ = finish.send(play());
    });
    (tx, done)
}

pub(super) async fn run(cfg: ClientConfig) -> Result<()> {
    ensure!(
        !io::stdin().is_terminal() && !io::stdout().is_terminal(),
        "pipe 16 kHz mono PCM16LE to stdin and redirect 24 kHz mono PCM16LE from stdout"
    );
    let mut socket = open(cfg, false).await?;
    let mut input = capture();
    let (output, drained) = playback();
    let mut generation = CancellationToken::new();
    let mut offset = 0;
    let mut busy = false;
    let mut pending_wake = false;
    let mut drained_input = false;
    let mut deadline = None;
    loop {
        tokio::select! {
            _=tokio::signal::ctrl_c()=>{
                generation.cancel();
                break
            }
            _=sleep_until(deadline.unwrap_or_else(Instant::now)),if deadline.is_some()=>bail!("voice stream drain timed out"),
            data=input.recv(),if deadline.is_none()=>{
                if let Some(data)=data{
                    let chunk=data?;
                    offset=(offset+chunk.len())%640;
                    socket.send(Message::Binary(chunk.into())).await?;
                }else{
                    ensure!(offset%2==0,"incomplete PCM16 input sample");
                    // Align to the final VAD frame, then cover even the longest
                    // configured silence threshold. Pong is an input fence.
                    if offset!=0{socket.send(Message::Binary(vec![0;640-offset].into())).await?;}
                    for _ in 0..2 {socket.send(Message::Binary(vec![0;32000].into())).await?;}
                    socket.send(Message::Text(r#"{"type":"ping"}"#.into())).await?;
                    deadline=Some(Instant::now()+Duration::from_secs(300));
                }
            }
            frame=socket.next()=>match frame.context("voice stream closed early")??{
                Message::Text(raw)=>{
                    let event=decode_event(&raw)?;
                    match text_type(&event){
                        "speech.detected"=>pending_wake=true,
                        "speech.started"=>{
                            pending_wake=false;
                            generation.cancel();
                            generation=CancellationToken::new();
                            busy=true;
                        }
                        "turn.cancelled"|"response.interrupted"|"stopped"=>{
                            generation.cancel();
                            generation=CancellationToken::new();
                            busy=false;
                        }
                        "turn.started"=>busy=true,
                        "speech.ignored" if pending_wake=>pending_wake=false,
                        "turn.done"|"speech.ignored"|"speech.date_required"|"speech.time_required"=>busy=false,
                        "pong"=>drained_input=true,
                        _=>()
                    }
                    if drained_input && !busy && !pending_wake{break}
                }
                Message::Binary(bytes)=>{
                    timeout(Duration::from_secs(3), output.send((generation.clone(),bytes.to_vec()))).await
                        .context("audio consumer stalled")?.map_err(|_|anyhow!("audio output closed"))?;
                }
                Message::Close(_)=>bail!("voice connection closed"),
                _=>()
            }
        }
    }
    drop(output);
    let _ = timeout(Duration::from_secs(1), socket.close(None)).await;
    timeout(Duration::from_secs(8), drained)
        .await
        .context("audio output stalled")???;
    Ok(())
}

fn text_type(event: &Value) -> &str {
    event["type"].as_str().unwrap_or_default()
}

fn decode_event(raw: &str) -> Result<Value> {
    let event: Value = serde_json::from_str(raw)?;
    eprintln!("{event}");
    match text_type(&event) {
        "error" => bail!("voice service returned an error"),
        "playback.finished" if event["ok"] == false => bail!("voice playback failed"),
        "response.done" if event["status"] != "succeeded" => bail!("spoken turn failed"),
        _ => Ok(event),
    }
}

// A physical input may open only after the authenticated daemon accepts
// the requested PCM format and discussion-only session.
async fn open(cfg: ClientConfig, schedule: bool) -> Result<LiveSocket> {
    let (mut socket, ready) = connect_live(cfg).await?;
    let transcriber = ready["voice_transcriber"].as_str().unwrap_or("vosk");
    ensure!(
        matches!(
            transcriber,
            "pocketsphinx" | "paraformer" | "hybrid" | "local" | "provider" | "vosk"
        ),
        "unexpected transcriber"
    );
    let streaming = matches!(transcriber, "vosk" | "hybrid");
    ensure!(
        !streaming || ready["streaming_asr_available"] == true,
        "enable realtime.streaming_asr and configure voice.vosk"
    );
    let mut start = json!({"type":"audio.start","source":"pcm","transcriber":transcriber,
        "output":"pcm","streaming_tts":true,"discussion_only":true});
    // Only automatic local snapshots. Additional requests to an external
    // recognition or language service always require separate consent.
    let local_prefixes = transcriber == "paraformer" && ready["progressive_asr_available"] == true;
    if local_prefixes {
        start["progressive_asr"] = json!(true);
    }
    if streaming || local_prefixes {
        if ready["early_wake_available"] == true {
            start["early_wake"] = json!(true);
        }
        if ready["speculative_reply_available"] == true
            && std::env::var("CLAVIS_VOICE_SPECULATE").as_deref() == Ok("1")
        {
            start["speculative_reply"] = json!(true);
        }
    }
    if schedule {
        ensure!(
            transcriber == "paraformer",
            "--schedule needs local Paraformer"
        );
        start = json!({"type":"audio.start","source":"pcm","transcriber":transcriber,"output":"pcm","streaming_tts":true,"schedule_voice":true});
    }
    timeout(
        Duration::from_secs(5),
        socket.send(Message::Text(start.to_string().into())),
    )
    .await??;
    let Some(Ok(Message::Text(raw))) = timeout(Duration::from_secs(5), socket.next()).await? else {
        bail!("voice stream did not start");
    };
    let event = decode_event(&raw)?;
    ensure!(
        text_type(&event) == "audio.started"
            && event["source"] == "pcm"
            && event["format"] == "pcm16le"
            && event["rate"] == 16000
            && event["channels"] == 1
            && event["transcriber"] == transcriber
            && (transcriber != "hybrid"
                || (event["partial_source"] == "vosk" && event["final_source"] == "paraformer")),
        "unexpected voice input format"
    );
    Ok(socket)
}
